"""
Builds the 🧭 Frameworks bank (frameworks/<group>.json): complex, staged management frameworks
an Australian OSCE station leans on: scores (CURB-65, SMART-COP, CHA2DS2-VA, Wells, Glasgow-
Blatchford, CAT/mMRC), the categories their cut-offs give, and the management each category
leads to.

One Claude Opus 5.5 call per framework researches the CURRENT Australian source with web search
(restricted to the same public Australian guideline sites as the Rx source check, plus GOLD), and
writes the framework as staged cards: components → cut-offs/categories → management, each card
one clear question (the flag lessons apply: name what's wanted, parameters are detail). Every
framework must cite pages its searches actually returned (verified in code), or nothing is saved.

Worked cases (a patient → compute the score → category → next step) aren't stored here: they're
generated fresh each time by app/frameworks.py, whose calculators compute the answer.

  python -m pipeline.build_frameworks                  # frameworks not built yet
  python -m pipeline.build_frameworks --only copd --rebuild
"""
import argparse
import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed

from pipeline.build_grilling import CARD_SCHEMA, WORKERS, _finalise, _slug
from pipeline.build_rapidfire import SOURCE_DOMAINS, _host_allowed, _norm_url, _source_call
from pipeline.pipeline_config import REPO_ROOT

logger = logging.getLogger("osce.build_frameworks")

FRAME_DIR = REPO_ROOT / "frameworks"
MAX_POINTS = 12

# (key, framework name, drill group, what to research and how to stage it)
FRAMEWORKS = [
    ("copd", "COPD: CAT, mMRC, GOLD ABE and COPD-X management", "Cardiorespiratory",
     "The LATEST GOLD report (2026) ABE assessment (CAT + mMRC + exacerbation history → group A, B "
     "or E) and spirometric grades GOLD 1-4 (FEV1 % predicted), with the Australian COPD-X plan's "
     "stepwise management. Cards: the 8 CAT questions (each scored 0-5, total 0-40); the mMRC grades "
     "0-4; GOLD 1-4 FEV1 cut-offs; how A/B/E are assigned (thresholds); initial pharmacological "
     "therapy for A, B and E (incl. the blood eosinophil count rule); follow-up escalation for "
     "persistent dyspnoea vs exacerbations; non-pharmacological must-dos (smoking cessation, "
     "vaccines, pulmonary rehabilitation, action plan); acute exacerbation management."),
    ("asthma", "Asthma: Australian Asthma Handbook", "Cardiorespiratory",
     "The CURRENT Australian Asthma Handbook (adults and adolescents): assessing recent symptom "
     "control (good / partial / poor and what defines each); the stepped treatment options for "
     "adults (starting treatment and stepping up/down, with ICS-formoterol anti-inflammatory "
     "reliever and maintenance-and-reliever regimens, doses as the Handbook gives them); what to "
     "check before stepping up; the written asthma action plan's contents and zones; acute asthma "
     "severity (mild/moderate, severe, life-threatening: the features of each) and initial ED "
     "management by severity."),
    ("cap", "Community-acquired pneumonia: CURB-65, SMART-COP and treatment", "Cardiorespiratory",
     "CURB-65 (each criterion and its exact threshold; score bands → low/moderate/high severity "
     "and site of care); SMART-COP (each criterion, its points and thresholds incl. age-adjusted "
     "RR and oxygenation, and what score predicts the need for intensive respiratory or "
     "vasopressor support); and the Australian (eTG-aligned, prefer SA Health) empirical antibiotic "
     "tiers for low, moderate and high severity CAP with drugs and doses."),
    ("af", "Atrial fibrillation: CHA2DS2-VA and management", "Cardiorespiratory",
     "The 2025 Australian (NHFA/CSANZ) AF guideline: CHA2DS2-VA (each component and points, no "
     "sex criterion), the score thresholds for recommending vs considering oral anticoagulation, "
     "DOAC preferred over warfarin and when warfarin is needed, bleeding risk factors to address, "
     "rate vs rhythm control choices and rate targets, and the AF-CARE/integrated care "
     "components (risk factor management)."),
    ("cvd", "Absolute cardiovascular risk: AusCVDRisk", "Cardiorespiratory",
     "The 2023 Australian Guideline for assessing and managing cardiovascular disease risk "
     "(AusCVDRisk calculator): who to assess and from what age (incl. Aboriginal and Torres Strait "
     "Islander people), who is automatically high risk without the calculator, the inputs of the "
     "calculator, the risk categories (low/intermediate/high with % thresholds over 5 years), "
     "reclassification factors, and management for each category (lifestyle, when to start BP- "
     "and lipid-lowering, targets)."),
    ("hf", "Heart failure: classification and HFrEF management", "Cardiorespiratory",
     "Australian (NHFA/CSANZ) heart failure guidance: HFrEF / HFmrEF / HFpEF by LVEF thresholds; "
     "NYHA classes I-IV definitions; the four pillars of HFrEF therapy (classes and examples); "
     "diuretics for congestion; non-pharmacological care (fluid/salt advice, daily weights, "
     "exercise/rehab, vaccines); and acute decompensated HF initial management."),
    ("vte", "Suspected PE and DVT: Wells, PERC and D-dimer", "Cardiorespiratory",
     "Wells score for PE (each criterion and points; 'PE likely' threshold), the PERC rule (all 8 "
     "criteria) and when it applies, D-dimer use incl. the age-adjusted cut-off, the imaging "
     "pathway (CTPA vs V/Q), the Wells score for DVT (criteria, points, likely/unlikely) with the "
     "ultrasound pathway, and first-line anticoagulation in Australia."),
    ("ugib", "Upper GI bleed: Glasgow-Blatchford and management", "Abdominal & endocrine",
     "Glasgow-Blatchford score (each component with its points bands: urea, haemoglobin by sex, "
     "systolic BP, pulse, melaena, syncope, hepatic disease, cardiac failure), the score that "
     "allows outpatient management, and initial management of acute upper GI bleeding in "
     "Australia (resuscitation, transfusion threshold, PPI timing, endoscopy timing, variceal "
     "bleeding specifics: terlipressin/octreotide and antibiotics)."),
    ("sepsis", "Adult sepsis: SA Health pathway", "Acute care & emergencies",
     "The SA Health adult sepsis pathway (prefer SA; otherwise the national/Qld/NSW adult sepsis "
     "pathway): who to screen, the 'could this be sepsis' risk factors, the criteria that define "
     "suspected sepsis / severe sepsis (the vital sign and lactate thresholds), and the time-"
     "critical bundle (what and by when: cultures, lactate, antibiotics within the hour, fluids "
     "with volume, escalation)."),
    ("anaphylaxis", "Anaphylaxis: ASCIA recognition and management", "Acute care & emergencies",
     "ASCIA acute management of anaphylaxis: the definition/criteria for anaphylaxis, the "
     "immediate steps in order (incl. positioning: lie flat, don't stand or walk), adrenaline IM "
     "dose by age/weight and repeat interval, what to do if no response, the observation period, "
     "discharge requirements (action plan, adrenaline injector, referral)."),
    ("t2dm", "Type 2 diabetes: stepwise management", "Abdominal & endocrine",
     "The current Australian Diabetes Society T2DM management algorithm and RACGP guidance: "
     "HbA1c targets (general and individualised), first-line therapy, how CVD, heart failure and "
     "CKD change the second agent (SGLT2 inhibitor / GLP-1 RA), the order of escalation when "
     "above target, when to start insulin, and the annual cycle-of-care checks."),
    ("delirium", "Delirium: 4AT screening and management", "Medicine",
     "The 4AT delirium assessment test (the four items with exact scoring: alertness, AMT4, attention "
     "with months of the year backwards, acute change or fluctuating course; the score bands and "
     "what each means) and Australian delirium care (ACSQHC Delirium Clinical Care Standard): who "
     "to screen, the common causes to look for, non-pharmacological prevention and management, "
     "when (and when not) to use antipsychotics, and family/carer involvement."),
    ("kidney", "Kidney: KDIGO AKI staging and CKD staging/management", "Medicine",
     "KDIGO AKI stages 1-3 (creatinine and urine-output criteria), the AKI initial management "
     "checklist; CKD classification by eGFR (G1-G5) and albuminuria (A1-A3) with thresholds, and "
     "the Kidney Health Australia CKD management action plan by stage (BP targets, ACEi/ARB, "
     "SGLT2 inhibitor, monitoring frequency, when to refer to a nephrologist)."),
]

SPEC_OUTPUT = {
    "type": "object",
    "properties": {
        "triggers": {"type": "array", "items": {"type": "string"},
                     "description": "Door-stem features that should make a student jot this framework."},
        "cards": {"type": "array", "items": CARD_SCHEMA},
        "citations": {"type": "array", "items": {
            "type": "object",
            "properties": {"url": {"type": "string"}, "title": {"type": "string"}, "quote": {"type": "string"}},
            "required": ["url", "title", "quote"], "additionalProperties": False}},
        "version_note": {"type": "string", "description": "Which guideline version/year the cards follow."},
    },
    "required": ["triggers", "cards", "citations", "version_note"],
    "additionalProperties": False,
}

SYSTEM = f"""You build a staged recall set for ONE clinical framework for a final-year Australian
medical student's OSCE (about three weeks away). They will drill each card out loud, and on exam
day they want to read a door stem and immediately jot the right framework to structure their
questions and their management.

Research the CURRENT version with web search first: Australian sources (state health pathways,
especially SA Health; national guidelines; RACGP; Lung Foundation; National Asthma Council;
Heart Foundation; Kidney Health Australia; ASCIA), and GOLD for COPD. Then write the cards
straight from what you found: exact thresholds, points and doses as the source states them.

Cards, in staged order:
1. COMPONENTS: what goes into the score/assessment (each criterion with its exact threshold and
   points in `detail`). A score with many items may be one card per logical half.
2. CUT-OFFS → CATEGORY: what score/finding gives which category, severity, site of care.
3. MANAGEMENT by category or step: what you do for each.
4. Anything else examiners ask about it (a red flag, a common trap).
Card rules (the student's flags taught these):
- Each question says exactly what's wanted and for which context ("CURB-65: what are the five
  criteria and the threshold for each?"), and names the framework.
- One point = one thing the student would say. Parameters (a threshold, dose, duration, the drugs
  of one regimen) go in that point's `detail`, not separate points. At most {MAX_POINTS} points.
- `short` 1-8 words, as the student would say it; `detail` up to ~30 words, exact numbers; `accept`:
  other ways to say it. `explanation`: the one thing worth remembering. `kind`: "condition";
  `yield`: "high"; `sources`: []; `cluster`: the framework name as given; `id`: a short slug.
- Nothing from memory that you couldn't confirm in what you retrieved; if a detail isn't in the
  sources, leave it out.
`triggers`: 4-10 door-stem features that should make the student think of this framework.
`citations`: 2-6 pages you actually retrieved, exact URLs from your searches, each with a short
verbatim quote of key thresholds. Never cite a page you didn't retrieve.
`version_note`: which guideline version/year you followed."""

FRAME_DOMAINS = list(dict.fromkeys(SOURCE_DOMAINS + ["goldcopd.org", "lungfoundation.com.au", "copdx.org.au",
                                                     "asthmahandbook.org.au", "diabetessociety.com.au", "cvdcheck.org.au"]))


def bank_path(group: str):
    return FRAME_DIR / f"{_slug(group)}.json"


def load_bank(group: str) -> list[dict]:
    p = bank_path(group)
    return json.loads(p.read_text())["cards"] if p.exists() else []


def save_bank(group: str, cards: list[dict]):
    FRAME_DIR.mkdir(exist_ok=True)
    tmp = bank_path(group).with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"group": group, "cards": cards}, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(bank_path(group))


def build_framework(key: str, name: str, group: str, brief: str) -> tuple[list[dict], dict]:
    out, seen, searches = _source_call(f"FRAMEWORK: {name}\nCOVER: {brief}", SYSTEM, SPEC_OUTPUT,
                                       max_uses=14, domains=FRAME_DOMAINS)
    host_ok = lambda u: any((__import__("urllib.parse").parse.urlparse(u).hostname or "").lower().endswith(d) for d in FRAME_DOMAINS)
    cites = [c for c in out.get("citations", []) if host_ok(c["url"]) and _norm_url(c["url"]) in seen and c["quote"].strip()]
    meta = {"key": key, "name": name, "group": group, "triggers": out.get("triggers", [])[:10],
            "version_note": out.get("version_note", ""), "citations": cites, "searches": searches,
            "dropped_citations": [c["url"] for c in out.get("citations", []) if c not in cites]}
    if not cites:
        raise RuntimeError(f"{name}: no verifiable citation — nothing saved")
    cards = _finalise([{**c, "cluster": name, "kind": "condition", "yield": "high"} for c in out.get("cards", [])],
                      group, "guideline", MAX_POINTS)
    for k, c in enumerate(cards):
        c.update({"id": f"{key}--{k:02d}-{_slug(c['id'].split('--')[-1])[:30]}", "framework": key,
                  "stage": k, "sources": cites[:4], "source_checked": True})
    return cards, meta


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    for noisy in ("httpx", "httpcore", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", help="framework key")
    ap.add_argument("--rebuild", action="store_true")
    args = ap.parse_args()
    FRAME_DIR.mkdir(exist_ok=True)
    meta_path = FRAME_DIR / "_frameworks.json"
    metas = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    jobs = [f for f in FRAMEWORKS if (not args.only or f[0] == args.only) and (args.rebuild or f[0] not in metas)]
    logger.info("%d framework(s) to build", len(jobs))
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(build_framework, *f): f for f in jobs}
        for fut in as_completed(futures):
            key, name, group, _ = futures[fut]
            try:
                cards, meta = fut.result()
            except Exception as e:
                logger.error("FAILED %s: %s", key, e)
                continue
            bank = [c for c in load_bank(group) if c.get("framework") != key or c.get("reviewed")]
            save_bank(group, bank + cards)
            metas[key] = meta
            meta_path.write_text(json.dumps(metas, indent=2, ensure_ascii=False) + "\n")
            logger.info("%-12s %2d cards, %d citations, %d searches — %s", key, len(cards), len(meta["citations"]),
                        meta["searches"], meta["version_note"][:80])


if __name__ == "__main__":
    main()
