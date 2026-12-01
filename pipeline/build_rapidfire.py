"""
Builds the Rx rapid-fire bank (rapidfire/*.json): one-line management drills. Each card is a
condition in a fixed clinical context and the one to three things that are its first-line
treatment ("Stable SVT, vagal manoeuvres failed: first-line drug?" -> "Adenosine"). It's served
by app/grilling.py as the 💊 Rx rapid-fire drill source, in the same card shape as the grilling
bank, so marking, flags, search and stats all work unchanged.

Same two-pass build as pipeline/build_grilling.py, on Claude Opus 5.5. One call writes a
group's cards, grounded in the real past-exam station list and that group's grilling topics. A
second, independent call audits every card against current Australian practice (eTG, AMH) and
fixes or drops it. Its notes go to rapidfire/_build_log.txt.

  python -m pipeline.build_rapidfire                   # every group without a bank yet
  python -m pipeline.build_rapidfire --group Psychiatry --rebuild
  python -m pipeline.build_rapidfire --group Cardiorespiratory --count 10   # add 10 more

A card with "reviewed": true is never overwritten by a rebuild.
"""
import argparse
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlparse

from pipeline.build_grilling import (CARD_SCHEMA, CARDS_OUTPUT, EFFORT, MAX_TOKENS, MODEL, TOPIC_PLAN,
                                     WORKERS, _call, _finalise, _slug, _verify, client, flag_lessons)
from pipeline.pipeline_config import REPO_ROOT

logger = logging.getLogger("osce.build_rapidfire")

RAPID_DIR = REPO_ROOT / "rapidfire"
DEFAULT_COUNT = 25
GROUPS = [g for g in TOPIC_PLAN if g != "Communication & counselling"]  # no drug management to drill

RAPID_RULES = """Each card is one rapid-fire management prompt an OSCE examiner might fire at a
final-year Australian medical student, answered out loud in a few words: the first-line
treatment for a condition in a stated context.

Card rules:
- Current Australian practice: Therapeutic Guidelines (eTG), AMH, Australian Immunisation
  Handbook, RACGP, Heart Foundation, ASCIA. Australian generic drug names and spelling
  (aciclovir, adrenaline, furosemide, paracetamol, glyceryl trinitrate).
- The question names the condition AND fixes every piece of context that changes the answer, so
  exactly one answer is right: acute vs long-term/prophylaxis, stable vs unstable, first-line vs
  after failure of something, adult vs child, pregnancy, severity. E.g. "Stable narrow-complex
  SVT, vagal manoeuvres failed: first-line drug?", not "Treatment for SVT?" (vagal manoeuvres,
  adenosine, verapamil, cardioversion and ablation all answer that). Keep it short and
  examiner-like; end with what's wanted ("first-line drug?", "first-line antibiotic?",
  "first-line management?"). Never ask for the dose in the question: only the drug or
  intervention is marked. The dose goes in `detail`, which the student reads back afterwards.
- 1-3 answer points, usually exactly 1. Each `short` is what the student would say: 1-4 words,
  the drug or intervention ("Adenosine", "Benzathine benzylpenicillin", "Urgent DC
  cardioversion"). Only make it 2-3 points when the first-line answer genuinely IS a combination
  given together (e.g. H. pylori triple therapy: three drugs).
- Where guidelines give equally first-line alternatives ("valaciclovir or famciclovir"), that's
  ONE point: `short` names the usual one, `accept` lists the alternatives.
- `detail`: the classic dose/route/one-line how, if examiners expect it (adrenaline 0.5 mg IM
  anterolateral thigh; adenosine 6 mg rapid IV push, then 12 mg), else the key caveat. At most
  ~20 words. Never a different answer inside `detail`.
- `accept`: 1-5 other ways to SAY the same point (brand-free synonyms, abbreviations, drug class
  only where the class itself is the accepted answer). Never broader or a different treatment.
- The question must not give the answer away.
- `explanation`: one sentence: what comes next if it fails, or the classic trap.
- `cluster`: the condition, short ("SVT", "Anaphylaxis", "Acute gout"). `kind`: "medication"
  when the answer is a drug, else "condition". `yield`: "high" for classic, frequently asked;
  "core" otherwise. `sources`: [].
- High-yield, OSCE-relevant only: the management a junior doctor is expected to know cold. No
  trivia, no specialist-only regimens, nothing that would be unsafe if said in an exam."""

GENERATE_SYSTEM = f"""You write a rapid-fire management drill bank for a final-year Australian
medical student a few weeks from their OSCE.

{RAPID_RULES}

You are given one drill group (a topic area), the real past OSCE station list (prioritise the
conditions those stations involve), and the conditions the student's longer grilling bank
covers for this group. Write the requested number of cards for THIS group only. Cover breadth:
different conditions, or genuinely different contexts of one condition (acute vs prophylaxis),
never the same question twice. Favour what is most likely to be asked."""

VERIFY_SYSTEM = f"""You are a senior Australian clinician and OSCE examiner auditing a rapid-fire
management drill bank that another author wrote. You did not write these cards. Be strict: a
wrong first-line answer drilled by rote is worse than no card.

{RAPID_RULES}

Check every card, and return each one:
- "ok": accurate for current Australian practice, the question's context makes the answer the
  single right one, nothing given away. Return the card unchanged.
- "fixed": salvageable: return the corrected card (wrong or outdated first-line choice, context
  missing so another answer would also be right, wrong dose, overlong short/detail). Say what you
  changed in `reason`.
- "drop": wrong at its core, trivia, duplicate of another card here, or impossible to mark
  fairly. Return it unchanged; say why.
Keep the card's id, cluster and sources."""


# ---- Source check: every card confirmed against a public Australian guideline on the web ----
#
# The writer and the model-only audit both work from memory. This pass gives a third call web
# search restricted to public Australian guideline sites and makes it cite, per card, the page
# and the words that support the answer. The citation is checked in code: its URL must be one the
# search actually returned this call, on an allowed domain, so a made-up source can't pass. A card
# with no valid citation is dropped. eTG and AMH are paywalled, so a card only they cover is lost
# unless a public source agrees.

SOURCE_DOMAINS = [
    "tg.org.au", "australianprescriber.tg.org.au", "tga.gov.au", "nps.org.au",
    "health.gov.au", "immunisationhandbook.health.gov.au", "safetyandquality.gov.au",
    "asthmahandbook.org.au", "nationalasthma.org.au", "allergy.org.au", "heartfoundation.org.au",
    "csanz.edu.au", "resus.org.au", "acem.org.au", "racgp.org.au", "ranzcog.edu.au", "ranzcp.org",
    "rch.org.au", "diabetessociety.com.au", "kidney.org.au", "strokefoundation.org.au",
    "informme.org.au", "thoracic.org.au", "gesa.org.au", "lungfoundation.com.au",
    "health.nsw.gov.au", "health.qld.gov.au", "health.vic.gov.au", "safercare.vic.gov.au",
    "sahealth.sa.gov.au", "health.wa.gov.au", "health.tas.gov.au", "health.act.gov.au",
    "austroads.com.au", "austroads.gov.au", "magicapp.org", "nhmrc.gov.au", "beyondblue.org.au", "blackdoginstitute.org.au", "phoenixaustralia.org", "kidsafe.com.au",
    "sti.guidelines.org.au", "ashm.org.au", "healthdirect.gov.au", "cancer.org.au", "osteoporosis.org.au",
    "arthritisaustralia.com.au", "rheumatology.org.au", "endocrinesociety.org.au",
    "thyroidfoundation.org.au", "pcos.org.au", "menopause.org.au", "rcpa.edu.au",
]
SOURCE_BATCH = 4           # cards per call; each needs a few searches
SEARCHES_PER_CARD = 4
MAX_CONTINUATIONS = 5      # pause_turn resumes before giving up on a batch

SOURCE_OUTPUT = {
    "type": "object",
    "properties": {
        "checks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer"},
                    "verdict": {"type": "string", "enum": ["ok", "fixed", "drop"]},
                    "reason": {"type": "string"},
                    "card": CARD_SCHEMA,
                    "citations": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "url": {"type": "string"},
                                "title": {"type": "string"},
                                "quote": {"type": "string", "description": "the source's own words supporting the answer (and dose, if the card gives one)"},
                            },
                            "required": ["url", "title", "quote"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["index", "verdict", "reason", "card", "citations"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["checks"],
    "additionalProperties": False,
}

SOURCE_SYSTEM = f"""You fact-check a rapid-fire OSCE management drill bank against published
Australian guidance, using web search. Search only finds public Australian guideline sites
(eTG and AMH themselves are paywalled; public summaries of them, state health guidelines, RCH,
ASCIA, the Asthma Handbook, Heart Foundation, ANZCOR and similar are what you can check).

{RAPID_RULES}

For EVERY card, search for current Australian guidance on that exact clinical context, then:
- "ok": a source you found states this first-line answer for this context (and the dose in
  `detail`, if one is given, matches). Return the card unchanged.
- "fixed": a source shows the answer, context, dose or accepted alternatives need correcting.
  Return the corrected card, following the card rules, and say what changed in `reason`.
- "drop": the sources contradict it and it can't be fixed by small edits, or you could not find
  any source that supports it.
For "ok" and "fixed", `citations` must list 1-3 pages you actually retrieved in your searches,
each with the exact URL from the search result and a short verbatim quote from that page that
supports the answer. Never cite a page you did not retrieve; if nothing you found supports a
card, it is a "drop" with empty citations. Keep each card's id and cluster."""


def _host_allowed(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in SOURCE_DOMAINS)


def _norm_url(url: str) -> str:
    u = urlparse(url)
    return f"{(u.hostname or '').lower()}{u.path.rstrip('/')}"


def _source_call(user: str, system: str | None = None, schema: dict | None = None,
                 max_uses: int | None = None, domains: list[str] | None = None) -> tuple[dict, set[str], int]:
    """One web-searching, structured-output call, resumed through pause_turn. Returns (parsed
    output, every URL the searches returned, number of searches run)."""
    messages = [{"role": "user", "content": user}]
    seen_urls: set[str] = set()
    searches = 0
    for _ in range(MAX_CONTINUATIONS + 1):
        raw = client().messages.with_raw_response.create(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            system=system or SOURCE_SYSTEM,
            messages=messages,
            tools=[{"type": "web_search_20260209", "name": "web_search",
                    "allowed_domains": list(dict.fromkeys(domains or SOURCE_DOMAINS)),  # API rejects duplicates
                    "max_uses": max_uses or SEARCHES_PER_CARD * SOURCE_BATCH}],
            extra_body={
                "output_config": {"effort": EFFORT, "format": {"type": "json_schema", "schema": schema or SOURCE_OUTPUT}},
                "fallbacks": "default",
            },
            extra_headers={"anthropic-beta": "server-side-fallback-2026-07-01"},
        )
        data = json.loads(raw.http_response.text)
        for block in data["content"]:
            if block["type"] == "server_tool_use" and block.get("name") == "web_search":
                searches += 1
            if block["type"] == "web_search_tool_result" and isinstance(block.get("content"), list):
                seen_urls.update(_norm_url(r["url"]) for r in block["content"] if r.get("url"))
        if data.get("stop_reason") == "pause_turn":
            # Resume: send the paused turn back as-is; the server picks up where it stopped.
            messages = [messages[0], {"role": "assistant", "content": data["content"]}]
            continue
        if data.get("stop_reason") in ("refusal", "max_tokens"):
            raise RuntimeError(f"model stopped: {data.get('stop_reason')} {data.get('stop_details')}")
        text = [b["text"] for b in data["content"] if b["type"] == "text"]
        return json.loads(text[-1]), seen_urls, searches
    raise RuntimeError("source check still paused after max continuations")


def source_check(cards: list[dict], system: str | None = None, max_items: int = 8) -> tuple[list[dict], list[str]]:
    """Web-grounded check of finished cards (bank shape). Returns (kept cards, with `sources` set
    to their verified citations, and log lines)."""
    kept, log = [], []
    for start in range(0, len(cards), SOURCE_BATCH):
        batch = cards[start:start + SOURCE_BATCH]
        listing = "\n\n".join(
            f"CARD {i}:\n" + json.dumps({k: c[k] for k in ("id", "cluster", "kind", "yield", "question",
                                                           "items", "explanation")} | {"sources": []},
                                        ensure_ascii=False, indent=1)
            for i, c in enumerate(batch))
        out, seen_urls, searches = _source_call(f"Check these {len(batch)} cards.\n\n{listing}", system)
        done = set()
        for chk in out.get("checks", []):
            i = chk.get("index")
            if not isinstance(i, int) or not 0 <= i < len(batch) or i in done:
                continue
            done.add(i)
            orig = batch[i]
            label = f"{orig['cluster']}: {orig['question']}"
            if chk["verdict"] == "drop":
                log.append(f"DROP {label} — {chk['reason']}")
                continue
            # A citation counts only if it's an allowed domain AND a page the searches returned.
            cites = [c for c in chk.get("citations", [])
                     if _host_allowed(c["url"]) and _norm_url(c["url"]) in seen_urls and c["quote"].strip()]
            if not cites:
                bad = [c["url"] for c in chk.get("citations", [])]
                log.append(f"DROP {label} — no verifiable citation (cited: {bad or 'none'})")
                continue
            card = orig
            if chk["verdict"] == "fixed":
                fixed = _finalise([chk["card"]], orig["group"], orig.get("provenance", "generated"), max_items)
                if not fixed:
                    log.append(f"DROP {label} — fix came back empty")
                    continue
                card = {**fixed[0], "id": orig["id"],
                        **{k: orig[k] for k in ("format", "letter", "drug") if k in orig}}
                log.append(f"FIX  {label} — {chk['reason']}")
            kept.append({**card, "sources": [{"url": c["url"], "title": c["title"], "quote": c["quote"]}
                                             for c in cites[:3]],
                         "source_checked": True})
        for i, c in enumerate(batch):
            if i not in done:
                log.append(f"DROP {c['cluster']}: {c['question']} — not checked")
        logger.info("source check: %d cards, %d searches, %d kept so far", len(batch), searches, len(kept))
    return kept, log


# ---- Dose column: a second, marked answer for drug cards ----
#
# Once the drug is named, the drill asks for its dose. The dose target is EXTRACTED from the item's
# source-checked `detail`, never written fresh: the model returns a short spoken form plus the
# verbatim words of `detail` it came from. In code, the quote must be in `detail` and every number
# in the dose must be in the quote, so no dose the source check didn't see can get in.
# Procedures and surgery get no dose (the column stays blank).

DOSE_BATCH = 30

DOSE_OUTPUT = {
    "type": "object",
    "properties": {
        "doses": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "n": {"type": "integer"},
                    "has_dose": {"type": "boolean"},
                    "dose": {"type": "string"},
                    "quote": {"type": "string"},
                    "accept": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["n", "has_dose", "dose", "quote", "accept"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["doses"],
    "additionalProperties": False,
}

DOSE_SYSTEM = """You prepare the dose half of rapid-fire OSCE drug drills. Each numbered item is a
first-line treatment (`answer`) with its checked `detail` line. The student names the drug, then
is asked "dose?", answers out loud, and is marked against your `dose`.

For each item:
- `has_dose`: true only if the answer is a drug (or drug combination) AND `detail` states its
  dose, route or regimen. False for procedures, surgery, manoeuvres, referrals, non-drug
  management, or a drug whose detail gives no dose. When false, leave the other fields empty.
- `dose`: what a student should say for full marks, in short spoken form: amount + route +
  frequency/duration as the detail gives them ("6 mg rapid IV push, then 12 mg";
  "500 mg orally, single dose"; "40 mg subcut once daily"). Only the core regimen, not caveats
  (renal adjustments, monitoring, what to add if it fails). Use ONLY facts in `detail`; never add
  or change a number.
- `quote`: the exact words copied from `detail` that the dose comes from (verbatim substring).
- `accept`: 0-4 other ways to say the same regimen ("6 then 12 mg IV", "0.5 mg IM" for
  "500 micrograms IM"). Same numbers, same meaning."""


_NUM_RE = re.compile(r"\d+(?:\.\d+)?")


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", text.lower()).strip()


def _dose_ok(dose: str, quote: str, detail: str) -> bool:
    if not dose.strip() or not quote.strip() or _squash(quote) not in _squash(detail):
        return False
    return set(_NUM_RE.findall(dose)) <= set(_NUM_RE.findall(quote))


def extract_doses(cards: list[dict]) -> tuple[int, list[str]]:
    """Sets item["dose"] = {"text", "quote", "accept"} (or None) on every item, in place.
    Returns (items given a dose, log lines)."""
    flat = [(c, it) for c in cards for it in c["items"]]
    given, log = 0, []
    for start in range(0, len(flat), DOSE_BATCH):
        chunk = flat[start:start + DOSE_BATCH]
        listing = "\n".join(f"{n}. answer: {it['short']} | question: {c['question']} | detail: {it['detail']}"
                             for n, (c, it) in enumerate(chunk, 1))
        out = _call(DOSE_SYSTEM, "ITEMS:\n" + listing, DOSE_OUTPUT)
        rows = {r["n"]: r for r in out.get("doses", []) if isinstance(r.get("n"), int)}
        for n, (c, it) in enumerate(chunk, 1):
            r = rows.get(n)
            it["dose"] = None
            if not r or not r["has_dose"]:
                continue
            if not _dose_ok(r["dose"], r["quote"], it["detail"]):
                log.append(f"NO DOSE {c['cluster']} / {it['short']}: {r['dose']!r} not traceable to the detail")
                continue
            accept = [a.strip() for a in r["accept"] if a.strip()
                      and set(_NUM_RE.findall(a)) <= set(_NUM_RE.findall(r["quote"]))][:4]
            it["dose"] = {"text": r["dose"].strip(), "quote": r["quote"].strip(), "accept": accept}
            given += 1
    return given, log


# ---- Alternatives: equally first-line options, each with its own name and dose ----
#
# The card rules let "valaciclovir or famciclovir" be ONE point, the alternatives sitting in
# `accept`. That credited the right thing but showed (and dose-checked) the usual drug, not the one
# you named: say azithromycin on the CAP card and the board ticked "Doxycycline", then asked for
# doxycycline's dose. This pass splits `accept` into true synonyms and alternative drugs, and gives
# each alternative a dose extracted, with the same traceability checks as extract_doses, from the
# card's checked evidence: the detail line and the source check's quotes.

ALT_OUTPUT = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "n": {"type": "integer"},
                    "synonyms": {"type": "array", "items": {"type": "string"}},
                    "alternatives": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "accept": {"type": "array", "items": {"type": "string"}},
                                "has_dose": {"type": "boolean"},
                                "dose": {"type": "string"},
                                "quote": {"type": "string"},
                            },
                            "required": ["name", "accept", "has_dose", "dose", "quote"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["n", "synonyms", "alternatives"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["items"],
    "additionalProperties": False,
}

ALT_SYSTEM = """You tidy the answer phrasings of rapid-fire OSCE drug drills. Each numbered item is
an answer (`answer`) with its `accept` list: other things the student may say that earn the
point. Some are SYNONYMS of the answer (same drug or intervention, said differently: "IV
benzylpenicillin", "Penicillin G", "SABA" for salbutamol). Others are ALTERNATIVES: a different
drug or regimen that is equally acceptable here (azithromycin instead of doxycycline).

For each item, return:
- `synonyms`: the accept entries that are the same thing as the answer, unchanged.
- `alternatives`: one entry per different drug or regimen. `name`: its usual name ("Azithromycin").
  `accept`: other ways to say that alternative (may include the original entry if it's phrased
  differently from `name`). Drug-class answers that cover the alternative are synonyms, not
  alternatives.
- For each alternative, its dose ONLY if the EVIDENCE for that item states it: `has_dose` true,
  `dose` in short spoken form (amount + route + frequency, as the evidence gives them; never add
  or change a number), `quote` copied verbatim from the evidence. Otherwise `has_dose` false and
  empty `dose`/`quote`. Don't guess doses from memory.
Every accept entry must end up in exactly one of the two lists."""


def _alt_evidence(card: dict, item: dict) -> str:
    return " || ".join([item["detail"], *(s.get("quote", "") for s in card.get("sources", []))])


def extract_alternatives(cards: list[dict]) -> tuple[int, list[str]]:
    """Splits each item's `accept` into synonyms (kept in `accept`) and `alternatives`, in place.
    Returns (alternatives found, log lines)."""
    flat = [(c, it) for c in cards for it in c["items"] if it.get("accept")]
    found, log = 0, []
    for start in range(0, len(flat), DOSE_BATCH):
        chunk = flat[start:start + DOSE_BATCH]
        listing = "\n".join(
            f"{n}. answer: {it['short']} | question: {c['question']} | accept: {json.dumps(it['accept'], ensure_ascii=False)}"
            f" | EVIDENCE: {_alt_evidence(c, it)}"
            for n, (c, it) in enumerate(chunk, 1))
        out = _call(ALT_SYSTEM, "ITEMS:\n" + listing, ALT_OUTPUT)
        rows = {r["n"]: r for r in out.get("items", []) if isinstance(r.get("n"), int)}
        for n, (c, it) in enumerate(chunk, 1):
            r = rows.get(n)
            if not r:
                continue
            # Never lose a phrasing: anything the model dropped stays a synonym.
            placed = {a.lower() for a in r["synonyms"]} | {a.lower() for alt in r["alternatives"]
                                                           for a in [alt["name"], *alt["accept"]]}
            synonyms = r["synonyms"] + [a for a in it["accept"] if a.lower() not in placed]
            alts = []
            for alt in r["alternatives"]:
                if not alt["name"].strip():
                    continue
                dose = None
                if alt["has_dose"]:
                    if _dose_ok(alt["dose"], alt["quote"], _alt_evidence(c, it)):
                        dose = {"text": alt["dose"].strip(), "quote": alt["quote"].strip(), "accept": []}
                    else:
                        log.append(f"NO ALT DOSE {c['cluster']} / {alt['name']}: {alt['dose']!r} not traceable")
                alts.append({"name": alt["name"].strip(),
                             "accept": [a.strip() for a in alt["accept"] if a.strip()][:4],
                             "dose": dose})
            it["accept"] = synonyms
            it["alternatives"] = alts
            found += len(alts)
    for c in cards:  # items with nothing to split still get an (empty) list, so reruns skip them
        for it in c["items"]:
            it.setdefault("alternatives", [])
    return found, log


def past_stations() -> list[str]:
    try:
        from app.db import get_conn
        with get_conn() as conn:
            rows = conn.execute("SELECT label, discipline_hint FROM curated_topics ORDER BY label").fetchall()
        return sorted({f"{r['label']} ({r['discipline_hint']})" for r in rows})
    except Exception:
        logger.exception("Couldn't read the past-station list; building without it")
        return []


def bank_path(group: str):
    return RAPID_DIR / f"{_slug(group)}.json"


def load_bank(group: str) -> list[dict]:
    p = bank_path(group)
    return json.loads(p.read_text())["cards"] if p.exists() else []


def save_bank(group: str, cards: list[dict]):
    RAPID_DIR.mkdir(exist_ok=True)
    seen, unique = set(), []
    for c in cards:
        cid, n = c["id"], 2
        while c["id"] in seen:
            c["id"] = f"{cid}-{n}"
            n += 1
        seen.add(c["id"])
        unique.append(c)
    # Atomic replace: the live server reads these files on every drill request.
    tmp = bank_path(group).with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"group": group, "cards": unique}, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(bank_path(group))


BATCH = 8  # cards per writing call: 25 at once overran the output budget at high effort


def build_group(group: str, count: int, existing: list[dict], stations: list[str]) -> tuple[list[dict], list[str]]:
    """Writes `count` cards in batches of BATCH, each batch shown everything written so far (so
    no repeats) and audited on its own. A batch that comes back short is topped up next round."""
    base = (f"Drill group: {group}\n\n"
            "GRILLING TOPICS THE STUDENT ALREADY COVERS FOR THIS GROUP (conditions here are fair "
            "game for rapid-fire management prompts):\n"
            + "\n".join(f"- {c} ({kind}): {focus}" for c, kind, focus in TOPIC_PLAN.get(group, []))
            + "\n\nPAST OSCE STATIONS (all disciplines; use the ones relevant to this group):\n"
            + "\n".join(f"- {s}" for s in stations))
    lessons = flag_lessons(group)
    if lessons:
        base += ("\n\nRULES LEARNT FROM THE STUDENT'S FLAGS ON THIS GROUP (follow them):\n"
                 + "\n".join(f"- {l}" for l in lessons))
    cards: list[dict] = []
    log: list[str] = []
    for _ in range(count // BATCH + 3):  # a few spare rounds for short batches
        need = min(BATCH, count - len(cards))
        if need <= 0:
            break
        user = base + f"\n\nWrite exactly {need} cards."
        written = existing + cards
        if written:
            user += ("\n\nALREADY IN THE BANK (don't repeat these questions or conditions-in-context):\n"
                     + "\n".join(f"- {c['question']}" for c in written))
        drafted = _call(GENERATE_SYSTEM, user, CARDS_OUTPUT)["cards"]
        # Checked against the web, not memory: every kept card carries verified citations.
        kept, notes = source_check(_finalise(drafted, group, "generated"))
        _, dose_notes = extract_doses(kept)
        _, alt_notes = extract_alternatives(kept)
        notes += dose_notes + alt_notes
        logger.info("%-28s batch: %d drafted, %d kept", group, len(drafted), len(kept))
        log.extend(notes)
        cards.extend(kept)
    return cards, log


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    for noisy in ("httpx", "httpcore", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--group", help="only this drill group")
    ap.add_argument("--count", type=int, help="cards to write per group (adds to an existing bank)")
    ap.add_argument("--rebuild", action="store_true", help="replace a group's unreviewed cards")
    ap.add_argument("--alternatives", action="store_true",
                    help="split accept lists into synonyms and alternative drugs, each with a dose (backfill)")
    ap.add_argument("--doses", action="store_true",
                    help="extract each drug item's dose target from its checked detail (backfill)")
    ap.add_argument("--source-check", action="store_true",
                    help="web-check existing cards that haven't been (the app only serves checked cards)")
    args = ap.parse_args()

    if args.alternatives:
        groups = [args.group] if args.group else [g for g in GROUPS if load_bank(g)]

        def alt_group(g):
            bank = load_bank(g)
            todo = [c for c in bank if any("alternatives" not in it for it in c["items"])]
            found, log = extract_alternatives(todo)
            save_bank(g, bank)
            return len(todo), found, log

        log_lines = []
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futures = {pool.submit(alt_group, g): g for g in groups}
            for fut in as_completed(futures):
                g = futures[fut]
                try:
                    n, found, log = fut.result()
                except Exception as e:
                    logger.error("FAILED %s: %s", g, e)
                    continue
                logger.info("%-28s %d cards, %d alternatives", g, n, found)
                log_lines.extend(f"[{g}] {l}" for l in log)
        with open(RAPID_DIR / "_source_log.txt", "a") as f:
            f.write("\n".join(log_lines) + "\n")
        return

    if args.doses:
        groups = [args.group] if args.group else [g for g in GROUPS if load_bank(g)]

        def dose_group(g):
            bank = load_bank(g)
            todo = [c for c in bank if any("dose" not in it for it in c["items"])]
            given, log = extract_doses(todo)
            save_bank(g, bank)  # todo's items were updated in place
            return len(todo), given, log

        log_lines = []
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futures = {pool.submit(dose_group, g): g for g in groups}
            for fut in as_completed(futures):
                g = futures[fut]
                try:
                    n, given, log = fut.result()
                except Exception as e:
                    logger.error("FAILED %s: %s", g, e)
                    continue
                logger.info("%-28s %d cards, %d items given a dose", g, n, given)
                log_lines.extend(f"[{g}] {l}" for l in log)
        with open(RAPID_DIR / "_source_log.txt", "a") as f:
            f.write("\n".join(log_lines) + "\n")
        return

    if args.source_check:
        groups = [args.group] if args.group else [g for g in GROUPS if load_bank(g)]

        def check_group(g):
            bank = load_bank(g)
            todo = [c for c in bank if not c.get("source_checked") and not c.get("reviewed")]
            kept, log = source_check(todo)
            by_id = {c["id"]: c for c in kept}
            # Keep order; unchecked cards that failed the check are removed.
            done_ids = {c["id"] for c in todo}
            new_bank = [by_id.get(c["id"], c) for c in bank if c["id"] not in done_ids or c["id"] in by_id]
            save_bank(g, new_bank)
            return len(todo), len(kept), log

        log_lines = []
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futures = {pool.submit(check_group, g): g for g in groups}
            for fut in as_completed(futures):
                g = futures[fut]
                try:
                    n, k, log = fut.result()
                except Exception as e:
                    logger.error("FAILED %s: %s", g, e)
                    log_lines.append(f"FAILED {g}: {e}")
                    continue
                logger.info("%-28s %d checked, %d kept (%d dropped)", g, n, k, n - k)
                log_lines.extend(f"[{g}] {l}" for l in log)
        RAPID_DIR.mkdir(exist_ok=True)
        with open(RAPID_DIR / "_source_log.txt", "a") as f:
            f.write("\n".join(log_lines) + "\n")
        logger.info("Done. Notes appended to rapidfire/_source_log.txt.")
        return

    groups = [args.group] if args.group else GROUPS
    stations = past_stations()
    jobs = []
    for g in groups:
        existing = load_bank(g)
        if existing and not (args.rebuild or args.count):
            continue
        keep = [c for c in existing if c.get("reviewed")] if args.rebuild else existing
        jobs.append((g, keep))

    logger.info("%d group(s) to build on %s", len(jobs), MODEL)
    review_log = []
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(build_group, g, args.count or DEFAULT_COUNT, keep, stations): (g, keep)
                   for g, keep in jobs}
        for fut in as_completed(futures):
            g, keep = futures[fut]
            try:
                cards, log = fut.result()
            except Exception as e:
                logger.error("FAILED %s: %s", g, e)
                review_log.append(f"FAILED {g}: {e}")
                continue
            logger.info("%-28s %2d cards (%d checker notes)", g, len(cards), len(log))
            review_log.extend(f"[{g}] {l}" for l in log)
            save_bank(g, keep + cards)  # after each group, so an interrupted run keeps its work

    RAPID_DIR.mkdir(exist_ok=True)
    (RAPID_DIR / "_build_log.txt").write_text("\n".join(review_log) + "\n")
    logger.info("Done. Checker notes in rapidfire/_build_log.txt.")


if __name__ == "__main__":
    main()
