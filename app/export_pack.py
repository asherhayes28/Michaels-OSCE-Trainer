"""
Generates a printable export pack for practicing a saved case with peers, mirroring the real
peer-group assessment sheet format (see app/peer_feedback.py's extraction of those same forms).
All files are editable Word documents (.docx):
- door_stem.docx        — what the candidate reads, with tasks + time suggestions
- marksheet.docx        — one blank sheet (candidate name field left blank, photocopy as needed)
                           with every checklist item as a tickbox, grouped by domain, plus the
                           same Domain Ratings / Global Rating / free-text format as the real forms
- patient_brief.docx     — for whoever is playing the patient/actor: how to behave, what to say,
                           and what to reveal only if asked, in the order the encounter normally unfolds
- overview_for_debrief.docx — host-only debrief reference: full hidden_brief, checklist with
                           detection strings, and an LLM-written talking-points summary
"""
import io
import logging
import zipfile

from anthropic import Anthropic
from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Pt, RGBColor

from app.config import ANTHROPIC_API_KEY, GRADING_MODEL

logger = logging.getLogger("osce.export_pack")

RATING_OPTIONS = ["Clear Fail", "Borderline Fail", "Borderline Pass", "Clear Pass"]

GREY = RGBColor(0x66, 0x66, 0x66)
HEADER_BG = "26262E"


def _titlecase(slug: str) -> str:
    return " ".join(w.capitalize() for w in (slug or "").split("_"))


def _new_doc() -> Document:
    doc = Document()
    for section in doc.sections:
        section.top_margin = Pt(36)
        section.bottom_margin = Pt(32)
        section.left_margin = Pt(36)
        section.right_margin = Pt(36)
    style = doc.styles["Normal"]
    style.font.name = "Calibri"
    style.font.size = Pt(10.5)
    return doc


def _title(doc: Document, text: str):
    p = doc.add_paragraph()
    run = p.add_run(text)
    run.bold = True
    run.font.size = Pt(18)
    p.paragraph_format.space_after = Pt(2)
    return p


def _subtitle(doc: Document, text: str):
    p = doc.add_paragraph()
    run = p.add_run(text)
    run.font.size = Pt(9.5)
    run.font.color.rgb = GREY
    p.paragraph_format.space_after = Pt(14)
    return p


def _h2(doc: Document, text: str):
    p = doc.add_heading(level=2)
    run = p.add_run(text)
    run.font.size = Pt(13)
    p.paragraph_format.space_before = Pt(14)
    p.paragraph_format.space_after = Pt(6)
    return p


def _h3(doc: Document, text: str):
    p = doc.add_heading(level=3)
    run = p.add_run(text)
    run.font.size = Pt(11)
    p.paragraph_format.space_before = Pt(8)
    p.paragraph_format.space_after = Pt(3)
    return p


def _body(doc: Document, text: str):
    p = doc.add_paragraph(text)
    p.paragraph_format.space_after = Pt(6)
    return p


def _bullet(doc: Document, text: str, style: str = "List Bullet"):
    p = doc.add_paragraph(text, style=style)
    p.paragraph_format.space_after = Pt(3)
    return p


def _style_header_row(table):
    for cell in table.rows[0].cells:
        cell_shading(cell, HEADER_BG)
        for p in cell.paragraphs:
            for run in p.runs:
                run.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
                run.bold = True


def cell_shading(cell, hex_color: str):
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement
    shd = OxmlElement("w:shd")
    shd.set(qn("w:fill"), hex_color)
    cell._tc.get_or_add_tcPr().append(shd)


def _bytes(doc: Document) -> bytes:
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# ---- Door stem sheet ----

def build_door_stem_docx(case: dict) -> bytes:
    doc = _new_doc()
    _title(doc, f"OSCE Station — {_titlecase(case.get('domain', ''))}")
    _subtitle(
        doc,
        f"{_titlecase(case.get('discipline', ''))} · "
        f"{', '.join(_titlecase(d) for d in case.get('exam_domains', []))} · "
        f"Reading: {case.get('reading_time_sec', 0) // 60} min · "
        f"Station: {case.get('station_time_sec', 0) // 60} min",
    )
    for line in case["door_stem"].split("\n"):
        _body(doc, line)

    tasks = case.get("tasks", [])
    if tasks:
        _h2(doc, "Tasks")
        for t in tasks:
            _bullet(doc, f"{t['label']}  (~{t['recommended_minutes']} min)", style="List Number")

    return _bytes(doc)


# ---- Mark sheet ----

def build_marksheet_docx(case: dict) -> bytes:
    doc = _new_doc()
    _title(doc, "OSCE Assessment Sheet")
    _subtitle(doc, f"{case['id']} — {_titlecase(case.get('domain', ''))}")

    header_table = doc.add_table(rows=3, cols=4)
    header_table.style = "Table Grid"
    header_table.alignment = WD_TABLE_ALIGNMENT.LEFT
    rows_data = [
        ["Candidate Name:", "", "Room:", ""],
        ["Discipline:", _titlecase(case.get("discipline", "")), "Date:", ""],
        ["Assessor:", "", "", ""],
    ]
    for r, row_vals in enumerate(rows_data):
        for c, val in enumerate(row_vals):
            cell = header_table.cell(r, c)
            cell.text = val
            if c % 2 == 0:
                for p in cell.paragraphs:
                    for run in p.runs:
                        run.bold = True
    doc.add_paragraph()

    _h2(doc, "Checklist")
    for section in case.get("checklist", []):
        _h3(doc, f"{section.get('task', '')} — {section.get('section', '')}")
        for item in section.get("items", []):
            marker = "  (CRITICAL)" if item.get("critical") else ""
            p = doc.add_paragraph(style="List Bullet")
            p.paragraph_format.space_after = Pt(3)
            run = p.add_run(f"☐  {item['item']}")
            if marker:
                crit_run = p.add_run(marker)
                crit_run.bold = True

    doc.add_paragraph()
    _h2(doc, "Domain Ratings")
    domains = case.get("exam_domains", [])
    domain_table = doc.add_table(rows=1 + len(domains), cols=3)
    domain_table.style = "Table Grid"
    hdr = domain_table.rows[0].cells
    hdr[0].text, hdr[1].text, hdr[2].text = "Domain", "Rating", "Comments"
    _style_header_row(domain_table)
    for i, domain in enumerate(domains, 1):
        row = domain_table.rows[i].cells
        row[0].text = _titlecase(domain)
        row[1].text = "   /   ".join(RATING_OPTIONS)
        row[2].text = ""

    doc.add_paragraph()
    p = doc.add_paragraph()
    run = p.add_run("Global Rating:  ")
    run.bold = True
    p.add_run("   |   ".join(RATING_OPTIONS))

    _h2(doc, "Free-text Feedback")
    for _ in range(6):
        line = doc.add_paragraph("_" * 90)
        line.paragraph_format.space_after = Pt(10)

    return _bytes(doc)


# ---- Patient / actor brief ----

def _client() -> Anthropic:
    return Anthropic(api_key=ANTHROPIC_API_KEY)


def _generate_patient_brief_text(case: dict) -> str:
    hidden = case.get("hidden_brief", {})
    prompt = (
        f"Station type: {case.get('station_type', '')}\n"
        f"Door stem (candidate's instructions): {case['door_stem']}\n\n"
        f"Patient/persona description: "
        f"{case.get('persona') or '(no persona given — this may be an examination station on a model/manikin, or a generic patient)'}\n\n"
        f"Hidden facts the patient/examiner knows (reveal only under the conditions implied, "
        f"otherwise only if asked directly): {hidden.get('patient_facts', [])}\n\n"
        f"Examiner/scripting notes: {hidden.get('examiner_notes', '(none)')}\n\n"
        "Write a briefing sheet for the PERSON PLAYING THE PATIENT in this OSCE station (a peer, "
        "not the candidate). It must NOT be a verbatim script of lines to read aloud. Instead, "
        "structure it as behavioural guidance, in the order things naturally come up during the "
        "encounter (e.g. opening/greeting, presenting concern, questions likely asked early, "
        "questions likely asked later, examination/procedure reactions if relevant, any question "
        "the patient should raise unprompted and roughly when, how to react to good/poor "
        "communication). Include a short section on overall demeanour/tone. Be explicit about "
        "which facts should only be revealed if asked directly, versus volunteered.\n\n"
        "Format as plain text with section headers on their own line starting with '## ', and "
        "bullet points starting with '- ' under each heading. No preamble, no markdown bold, no "
        "closing remarks."
    )
    try:
        resp = _client().messages.create(
            model=GRADING_MODEL,
            # Generous: a detailed station's brief easily runs past 1k tokens, and hitting the cap
            # cuts the sheet off mid-sentence.
            max_tokens=8000,
            messages=[{"role": "user", "content": prompt}],
        )
        if resp.stop_reason == "max_tokens":
            logger.warning("Patient brief for %s hit the token limit — output is truncated", case.get("id"))
        text = "".join(b.text for b in resp.content if b.type == "text").strip()
        if text:
            return text
    except Exception:
        logger.exception("Patient brief generation failed; falling back to raw case facts")

    lines = ["## Who you are", f"- {case.get('persona') or 'Play a patient consistent with the scenario below.'}"]
    lines += ["", "## Presenting situation", f"- {case['door_stem']}"]
    facts = hidden.get("patient_facts", [])
    if facts:
        lines += ["", "## Facts to reveal only if asked directly"]
        lines += [f"- {f}" for f in facts]
    if hidden.get("examiner_notes"):
        lines += ["", "## Notes", f"- {hidden['examiner_notes']}"]
    return "\n".join(lines)


def build_patient_brief_docx(case: dict) -> bytes:
    doc = _new_doc()
    _title(doc, "Patient / Actor Brief")
    _subtitle(
        doc,
        f"{case['id']} — for whoever is playing the patient. Not visible to the candidate. "
        "Read this before the station starts; respond naturally rather than reciting it.",
    )

    for raw_line in _generate_patient_brief_text(case).split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("## "):
            _h2(doc, line[3:].strip())
        elif line.startswith("- "):
            _bullet(doc, line[2:].strip())
        else:
            _body(doc, line)

    return _bytes(doc)


# ---- Handover / high-yield reference (examiner_qa stations) ----

_AE_LETTERS = ["Airway", "Breathing", "Circulation", "Disability", "Exposure"]


def _split_ae_facts(facts: list[str]) -> tuple[list[tuple[str, str]], list[str]]:
    """Facts are often written "Airway: patent, ..." for A-E style stations. Split those into
    (letter, detail) pairs in A-E order for quick lookup during the station, and keep everything
    else (bloods, ECG, other findings) as a separate flat list."""
    ae_facts: list[tuple[str, str]] = []
    other_facts: list[str] = []
    for fact in facts:
        label, sep, detail = fact.partition(":")
        matched = next((letter for letter in _AE_LETTERS if label.strip().lower() == letter.lower()), None)
        if sep and matched:
            ae_facts.append((matched, detail.strip()))
        else:
            other_facts.append(fact)
    ae_facts.sort(key=lambda pair: _AE_LETTERS.index(pair[0]))
    return ae_facts, other_facts


def build_handover_docx(case: dict) -> bytes:
    doc = _new_doc()
    _title(doc, "Handover & High-Yield Reference (assessor only)")
    _subtitle(
        doc,
        f"{case['id']} — not for candidates. Use this to answer questions/reveal findings as "
        "the candidate asks for them, and as your answer key for the Q&A sections.",
    )

    hidden = case.get("hidden_brief", {})
    facts = hidden.get("patient_facts", [])
    ae_facts, other_facts = _split_ae_facts(facts)

    if ae_facts:
        _h2(doc, "Findings to Reveal, by A-E")
        for letter, detail in ae_facts:
            p = doc.add_paragraph(style="List Bullet")
            run = p.add_run(f"{letter}: ")
            run.bold = True
            p.add_run(detail)

    if other_facts:
        _h2(doc, "Investigations / Other Findings")
        for f in other_facts:
            _bullet(doc, f)

    if hidden.get("examiner_notes"):
        _h2(doc, "Examiner Notes & Prompts")
        _body(doc, hidden["examiner_notes"])

    management_sections = [s for s in case.get("checklist", []) if s.get("domain") == "management"] \
        or [s for s in case.get("checklist", []) if "management" in s.get("task", "").lower()]
    if management_sections:
        _h2(doc, "Management Crib Sheet (answer key)")
        for section in management_sections:
            _h3(doc, section.get("section", ""))
            for item in section.get("items", []):
                p = doc.add_paragraph(style="List Bullet")
                run = p.add_run(item["item"])
                if item.get("critical"):
                    run.bold = True
                    p.add_run("  (CRITICAL)")

    _h2(doc, "Talking Points for Debrief")
    for line in _generate_talking_points(case).split("\n"):
        line = line.strip().lstrip("-•").strip()
        if line:
            _bullet(doc, line)

    return _bytes(doc)


# ---- Overview / debrief sheet ----

def _generate_talking_points(case: dict) -> str:
    checklist_summary = "\n".join(
        f"- [{sec.get('section')}] {item['item']}" + (" (CRITICAL)" if item.get("critical") else "")
        for sec in case.get("checklist", [])
        for item in sec.get("items", [])
    )
    prompt = (
        f"Case: {case['door_stem']}\n\n"
        f"Hidden patient facts: {case.get('hidden_brief', {}).get('patient_facts', [])}\n\n"
        f"Checklist:\n{checklist_summary}\n\n"
        "Write 4-6 short bullet points a facilitator could talk through when debriefing a small "
        "group after this station — the key teaching points, common pitfalls, and the most "
        "important critical/safety items to emphasise. Plain text bullets, no preamble."
    )
    try:
        resp = _client().messages.create(
            model=GRADING_MODEL,
            max_tokens=3000,
            messages=[{"role": "user", "content": prompt}],
        )
        if resp.stop_reason == "max_tokens":
            logger.warning("Talking points for %s hit the token limit — output is truncated", case.get("id"))
        return "".join(b.text for b in resp.content if b.type == "text").strip()
    except Exception:
        logger.exception("Talking-points generation failed; falling back to critical items only")
        criticals = [
            item["item"]
            for sec in case.get("checklist", [])
            for item in sec.get("items", [])
            if item.get("critical")
        ]
        return "\n".join(f"- {c}" for c in criticals) or "- (no critical items flagged)"


def build_overview_docx(case: dict) -> bytes:
    doc = _new_doc()
    _title(doc, "Debrief Overview (host only — not for candidates)")
    _subtitle(doc, f"{case['id']} — {_titlecase(case.get('domain', ''))}")

    _h2(doc, "Door Stem")
    for line in case["door_stem"].split("\n"):
        _body(doc, line)

    hidden = case.get("hidden_brief", {})
    _h2(doc, "Hidden Patient Facts")
    for f in hidden.get("patient_facts", []):
        _bullet(doc, f)
    if hidden.get("examiner_notes"):
        p = doc.add_paragraph()
        run = p.add_run("Examiner notes: ")
        run.bold = True
        p.add_run(hidden["examiner_notes"])

    _h2(doc, "Talking Points for Debrief")
    for line in _generate_talking_points(case).split("\n"):
        line = line.strip().lstrip("-•").strip()
        if line:
            _bullet(doc, line)

    _h2(doc, "Full Checklist (with detection criteria)")
    for section in case.get("checklist", []):
        _h3(doc, f"{section.get('task', '')} — {section.get('section', '')}")
        rows = section.get("items", [])
        table = doc.add_table(rows=1 + len(rows), cols=4)
        table.style = "Table Grid"
        hdr = table.rows[0].cells
        hdr[0].text, hdr[1].text, hdr[2].text, hdr[3].text = "Item", "Detection", "Wt", "Crit."
        _style_header_row(table)
        for i, item in enumerate(rows, 1):
            cells = table.rows[i].cells
            cells[0].text = item["item"]
            cells[1].text = item["detection"]
            cells[2].text = str(item.get("weight", 1))
            cells[3].text = "YES" if item.get("critical") else ""
            for cell in cells:
                for p in cell.paragraphs:
                    for run in p.runs:
                        run.font.size = Pt(8.5)
        doc.add_paragraph()

    return _bytes(doc)


# ---- Bundle ----

def build_export_zip(case: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("door_stem.docx", build_door_stem_docx(case))
        zf.writestr("marksheet.docx", build_marksheet_docx(case))
        if case.get("station_type") == "examiner_qa":
            # Examiner-led stations (A-E assessments, case presentations, etc.) don't have a
            # separate patient-actor persona to brief in the same way a history station does —
            # the assessor IS the "patient" (revealing findings as asked) and the examiner, so a
            # single high-yield handover/answer-key sheet replaces patient_brief + overview.
            zf.writestr("handover_high_yield.docx", build_handover_docx(case))
        else:
            zf.writestr("patient_brief.docx", build_patient_brief_docx(case))
            zf.writestr("overview_for_debrief.docx", build_overview_docx(case))
    return buf.getvalue()
