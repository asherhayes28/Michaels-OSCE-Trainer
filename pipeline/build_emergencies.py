"""
Builds the 🚨 Emergencies bank (emergencies/<key>.json): acute emergencies run as an A–E
approach plus the condition's specific management (the octreotide/terlipressin in a variceal
bleed, IM adrenaline in anaphylaxis), drilled section by section like a full exam.

One Claude Opus 5.5 call per emergency researches the CURRENT Australian guidance with web search
(the same public Australian guideline sites as the Rx source check) and writes the checklist in
fixed sections: Call for help → Airway → Breathing → Circulation → Disability → Exposure →
Specific management → Disposition. Every emergency must cite pages its searches actually
returned (verified in code), or nothing is saved.

  python -m pipeline.build_emergencies                  # emergencies not built yet
  python -m pipeline.build_emergencies --only varices --rebuild
"""
import argparse
import json
import logging
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed

from pipeline.build_grilling import WORKERS
from pipeline.build_rapidfire import SOURCE_DOMAINS, _norm_url, _source_call
from pipeline.pipeline_config import REPO_ROOT

logger = logging.getLogger("osce.build_emergencies")

EMERG_DIR = REPO_ROOT / "emergencies"
MAX_SECTION_STEPS = 6
MAX_STEPS = 34

# In this order; "Catastrophic haemorrhage" is only for trauma (<C>ABCDE).
SECTIONS = ["Call for help", "Catastrophic haemorrhage", "Airway", "Breathing", "Circulation", "Disability",
            "Exposure", "Specific management", "Disposition"]
REQUIRED = [s for s in SECTIONS if s != "Catastrophic haemorrhage"]

# (key, name, drill group, what the specific management must cover)
EMERGENCIES = [
    ("varices", "Ruptured oesophageal varices", "Abdominal & endocrine",
     "Variceal upper GI haemorrhage in cirrhosis: airway protection, restrictive transfusion target, "
     "massive transfusion, vasoactive drug (terlipressin / octreotide), prophylactic antibiotics "
     "(ceftriaxone), PPI until endoscopy, urgent endoscopy with band ligation and timing, balloon "
     "tamponade / TIPS if uncontrolled, avoid over-transfusion, lactulose for encephalopathy."),
    ("anaphylaxis", "Anaphylaxis", "Cardiorespiratory",
     "ASCIA acute management: remove trigger, lay flat (don't stand or walk), IM adrenaline dose and "
     "repeat interval, adrenaline infusion if refractory, fluids for hypotension, oxygen, inhaled "
     "bronchodilator/nebulised adrenaline for stridor, observation period, adrenaline injector and "
     "action plan, allergist referral."),
    ("asthma", "Acute severe / life-threatening asthma", "Cardiorespiratory",
     "Australian Asthma Handbook acute asthma: severity features, salbutamol by pMDI+spacer or "
     "nebuliser (doses), ipratropium, systemic corticosteroid (dose), IV magnesium, oxygen target, "
     "when to call ICU, ABG/no sedation, discharge criteria and follow-up."),
    ("copd", "Infective exacerbation of COPD with hypercapnia", "Cardiorespiratory",
     "COPD-X acute exacerbation: controlled oxygen target 88–92%, bronchodilators, prednisolone "
     "dose/duration, antibiotics when indicated, ABG, NIV indications, ICU escalation, discharge "
     "planning and pulmonary rehab."),
    ("sepsis", "Septic shock", "Medicine",
     "SA Health / national adult sepsis pathway: recognition criteria, cultures before antibiotics, "
     "lactate, IV antibiotics within 60 minutes (empirical choice), fluid bolus volumes, "
     "vasopressor if hypotension persists, source control, ICU referral."),
    ("acs", "STEMI / acute coronary syndrome", "Cardiorespiratory",
     "NHFA/CSANZ ACS guideline: 12-lead ECG within 10 minutes, aspirin loading dose, oxygen only if "
     "SpO2 < 90%, GTN, analgesia, P2Y12 inhibitor, anticoagulation, primary PCI timing vs "
     "fibrinolysis if PCI not available in time, troponin, cardiology referral, secondary prevention."),
    ("apo", "Acute pulmonary oedema", "Cardiorespiratory",
     "Acute decompensated heart failure with pulmonary oedema: sit up, oxygen, CPAP/NIV, IV "
     "frusemide, GTN if BP allows, find the precipitant (ACS, arrhythmia), monitoring, cardiology."),
    ("pe", "Massive pulmonary embolism", "Cardiorespiratory",
     "High-risk (massive) PE with shock: oxygen, cautious fluids, vasopressors, bedside echo, "
     "systemic thrombolysis indication, anticoagulation (heparin), CTPA when stable, ICU."),
    ("tension", "Tension pneumothorax", "Cardiorespiratory",
     "Clinical diagnosis, immediate needle/finger decompression site (2nd ICS MCL vs 4th/5th ICS "
     "mid-axillary line), high-flow oxygen, then intercostal catheter, CXR after."),
    ("dka", "Diabetic ketoacidosis", "Abdominal & endocrine",
     "Australian (ADS / state) adult DKA protocol: diagnostic criteria, fluid resuscitation volumes, "
     "fixed-rate insulin infusion rate, potassium replacement thresholds before/with insulin, add "
     "dextrose when glucose falls, monitoring (hourly glucose, ketones, VBG, K), find precipitant, "
     "cerebral oedema caution, transition to subcutaneous insulin."),
    ("hypo", "Severe hypoglycaemia", "Abdominal & endocrine",
     "Adult severe hypoglycaemia (unable to take oral): IV glucose (dose/concentration) or IM "
     "glucagon, then long-acting carbohydrate, recheck BGL, find the cause (sulfonylurea: admit, "
     "prolonged observation), thiamine if alcohol/malnutrition."),
    ("hyperk", "Severe hyperkalaemia", "Medicine",
     "Hyperkalaemia with ECG changes: cardiac monitoring, IV calcium gluconate/chloride (dose), "
     "insulin + glucose (doses), salbutamol, stop causative drugs, potassium removal (resonium, "
     "dialysis), repeat K and BGL monitoring."),
    ("status", "Status epilepticus", "Neurology",
     "Australian adult convulsive status epilepticus: time of onset, BGL, first-line benzodiazepine "
     "(midazolam IM/IV or diazepam doses), repeat once, second-line agent (levetiracetam / "
     "phenytoin / valproate doses), thiamine, ICU/RSI if refractory, find the cause."),
    ("stroke", "Acute ischaemic stroke (code stroke)", "Neurology",
     "Stroke Foundation Living Guidelines: time last known well, BGL, NIHSS, urgent non-contrast "
     "CT/CT angiography/perfusion, IV thrombolysis window and contraindications, endovascular clot "
     "retrieval window, BP thresholds, swallow screen/nil by mouth, stroke unit."),
    ("meningitis", "Bacterial meningitis", "Neurology",
     "Suspected bacterial meningitis in an adult: do not delay antibiotics for LP or CT, blood "
     "cultures, dexamethasone with/before first antibiotic, empirical ceftriaxone (dose) ± "
     "benzylpenicillin/vancomycin/ampicillin when indicated, when to CT before LP, public health "
     "notification and contact prophylaxis for meningococcal disease."),
    ("opioid", "Opioid overdose", "Psychiatry",
     "Opioid toxicity with respiratory depression: airway, bag-valve-mask ventilation, naloxone "
     "dose and titration (IV/IM), repeat doses/infusion for long-acting opioids, observation "
     "period, screen paracetamol level, mental health/drug and alcohol review, take-home naloxone."),
    ("paracetamol", "Paracetamol overdose", "Psychiatry",
     "Australian and New Zealand paracetamol poisoning guideline: risk assessment (dose mg/kg, "
     "time), 4-hour level and the nomogram, activated charcoal window, acetylcysteine regimen, "
     "when to start before a level is back, LFTs/INR, Poisons Information Centre 13 11 26, "
     "psychiatric assessment."),
    ("trauma", "Major trauma with haemorrhagic shock", "Medicine",
     "Primary survey <C>ABCDE: catastrophic haemorrhage control (direct pressure, tourniquet, pelvic "
     "binder), airway with C-spine protection, chest injuries, two large-bore IV, permissive "
     "hypotension, massive transfusion protocol, tranexamic acid within 3 hours (dose), FAST/eFAST, "
     "GCS and pupils, log roll, prevent hypothermia, surgical/trauma team."),
    ("pph", "Primary postpartum haemorrhage", "Women's health",
     "PPH (RANZCOG / state guideline): call obstetric team, 4 Ts, uterine massage/bimanual "
     "compression, oxytocin (doses), ergometrine, misoprostol, carboprost, tranexamic acid, empty "
     "bladder, check placenta, massive transfusion, theatre."),
    ("eclampsia", "Eclampsia", "Women's health",
     "Eclamptic seizure: left lateral, airway, IV magnesium sulfate loading and maintenance doses, "
     "repeat dose for recurrent seizure, toxicity monitoring (reflexes, RR, urine output) and "
     "calcium gluconate antidote, control severe hypertension (agents), delivery once stable."),
    ("ectopic", "Ruptured ectopic pregnancy", "Women's health",
     "Haemodynamically unstable ruptured ectopic: urine/serum beta-hCG, two large-bore IV, group and "
     "crossmatch, massive transfusion, bedside ultrasound (free fluid), urgent laparoscopy/"
     "laparotomy, anti-D if Rh negative, follow-up and support."),
    ("adrenal", "Adrenal crisis", "Abdominal & endocrine",
     "Adrenal crisis: IV/IM hydrocortisone 100 mg immediately then ongoing dosing, fluid "
     "resuscitation, glucose, electrolytes (Na, K), find precipitant, sick-day rules and emergency "
     "kit education, endocrinology."),
    ("croup", "Severe croup in a child", "Paediatrics & adolescents",
     "RCH / state paediatric guideline: keep the child calm with the parent, don't examine the "
     "throat, oral dexamethasone/prednisolone doses, nebulised adrenaline for severe croup (dose), "
     "oxygen, observation after adrenaline, when to call anaesthetics/ICU."),
    ("paedsepsis", "Sepsis in a febrile child", "Paediatrics & adolescents",
     "Paediatric sepsis pathway (state/RCH): recognition, IV/IO access, cultures, empirical "
     "antibiotics within 60 minutes (doses by weight), 10–20 mL/kg fluid boluses, glucose, "
     "reassess, inotropes, retrieval/PICU."),
]

STEP_SCHEMA = {"type": "string"}
SPEC_OUTPUT = {
    "type": "object",
    "properties": {
        "stems": {"type": "array", "items": {"type": "string"},
                  "description": "2-3 door stems for the station, each ending with the task."},
        "sections": {"type": "array", "items": {
            "type": "object",
            "properties": {"title": {"type": "string", "enum": SECTIONS},
                           "steps": {"type": "array", "items": STEP_SCHEMA}},
            "required": ["title", "steps"], "additionalProperties": False}},
        "pearls": {"type": "array", "items": {"type": "string"},
                   "description": "2-4 one-line take-homes (the thing students forget)."},
        "citations": {"type": "array", "items": {
            "type": "object",
            "properties": {"url": {"type": "string"}, "title": {"type": "string"}, "quote": {"type": "string"}},
            "required": ["url", "title", "quote"], "additionalProperties": False}},
        "version_note": {"type": "string"},
    },
    "required": ["stems", "sections", "pearls", "citations", "version_note"],
    "additionalProperties": False,
}

SYSTEM = f"""You write the marking checklist for ONE acute emergency OSCE station for a final-year
Australian medical student (exam in under two weeks). The student will say it out loud, section by
section, saying each section's name first, and be marked step by step.

Research the CURRENT Australian guidance with web search first (state health pathways, especially
SA Health; ANZCOR; ACEM; eTG-aligned state guidelines; ASCIA; National Asthma Council; Lung
Foundation COPD-X; Heart Foundation/CSANZ; Stroke Foundation; ADS; GESA; RANZCOG; RCH; Austin
Toxicology/NSW Poisons). Then write the checklist from what you found.

Sections (use these titles, in this order; omit "Catastrophic haemorrhage" unless it's trauma):
- Call for help: recognise it's an emergency out loud, call for help (MET call/senior/the team
  this emergency needs), monitoring.
- Airway, Breathing, Circulation, Disability, Exposure: for EACH, what you assess that matters in
  THIS emergency (the specific signs: stridor, SpO2, BP, GCS, BGL…) and what you do right then
  (oxygen with its target, IV access, bloods to send, fluid with volume…). Generic steps that any
  A–E would have are fine but keep them short; the condition-specific ones are the point.
  Where the guideline puts the definitive drug inside A–E (IM adrenaline in anaphylaxis comes
  FIRST, before completing A–E), put it in Call for help or the section where it's given.
- Specific management: the condition's treatment — the drugs (exact Australian first-line choice),
  procedures and their timing (e.g. endoscopy within 12 h). This is what the student most needs.
- Disposition: where they go (ICU, theatre, stroke unit), referrals, monitoring, what happens
  next (secondary prevention, follow-up, notification).
Step rules (the student's flags taught these):
- Each step is ONE thing the student would say, 2-12 words, as they'd say it: "Two large-bore IV
  cannulas", "Terlipressin 2 mg IV", "Ceftriaxone 1 g IV daily". Never bundle two actions in a
  step ("IV access and bloods" is two steps).
- Doses: include the dose only where a final-year student is expected to know it on the spot (IM
  adrenaline, IV glucose, aspirin loading, salbutamol, magnesium, naloxone, hydrocortisone,
  tranexamic acid, key antibiotic). Otherwise drug and route only.
- Where the guideline gives equal alternatives, write them in one step joined by "or"
  ("Vasoactive drug: terlipressin or octreotide").
- At most {MAX_SECTION_STEPS} steps per section and {MAX_STEPS} in total; cut generic padding first.
- Every step must be supported by what you retrieved or be standard A–E practice; nothing from
  memory that a source contradicts.
`stems`: 2-3 door stems (age, setting, key findings incl. vitals) that each end with the task,
e.g. "…Assess and manage her using an A–E approach."
`pearls`: 2-4 one-line take-homes. `citations`: 2-6 pages you actually retrieved, exact URLs from
your searches, each with a short verbatim quote. Never cite a page you didn't retrieve.
`version_note`: which guideline(s) and version/year you followed."""

EMERG_DOMAINS = list(dict.fromkeys(SOURCE_DOMAINS + [
    "anzcor.org", "copdx.org.au", "austin.org.au", "mja.com.au", "anzics.org", "aci.health.nsw.gov.au",
    "clinicalexcellence.qld.gov.au", "kemh.health.wa.gov.au", "starship.org.nz", "predict.org.au"]))


def emerg_path(key: str):
    return EMERG_DIR / f"{key}.json"


def build_emergency(key: str, name: str, group: str, brief: str) -> dict:
    out, seen, searches = _source_call(f"EMERGENCY: {name}\nSPECIFIC MANAGEMENT MUST COVER: {brief}", SYSTEM,
                                       SPEC_OUTPUT, max_uses=14, domains=EMERG_DOMAINS)
    host_ok = lambda u: any((urllib.parse.urlparse(u).hostname or "").lower().endswith(d) for d in EMERG_DOMAINS)
    cites = [c for c in out.get("citations", []) if host_ok(c["url"]) and _norm_url(c["url"]) in seen and c["quote"].strip()]
    if not cites:
        raise RuntimeError(f"{name}: no verifiable citation — nothing saved")
    by_title: dict[str, list[str]] = {}
    for s in out.get("sections", []):
        steps = [t.strip() for t in s["steps"] if t.strip()]
        by_title.setdefault(s["title"], [])
        by_title[s["title"]].extend(t for t in steps if t not in by_title[s["title"]])
    missing = [t for t in REQUIRED if not by_title.get(t)]
    if missing:
        raise RuntimeError(f"{name}: sections missing {missing}")
    sections = [{"label": t, "items": by_title[t][:MAX_SECTION_STEPS]} for t in SECTIONS if by_title.get(t)]
    return {
        "id": f"emergency_{key}",
        "key": key,
        "name": name,
        "type": "structured",
        "group": group,
        "stems": [s.strip() for s in out.get("stems", []) if s.strip()][:3],
        "items": sections,
        "pearls": out.get("pearls", [])[:4],
        "sources": cites[:6],
        "version_note": out.get("version_note", ""),
        "searches": searches,
        "dropped_citations": [c["url"] for c in out.get("citations", []) if c not in cites],
    }


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    for noisy in ("httpx", "httpcore", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", help="emergency key (comma-separated for several)")
    ap.add_argument("--rebuild", action="store_true")
    args = ap.parse_args()
    EMERG_DIR.mkdir(exist_ok=True)
    only = set(args.only.split(",")) if args.only else None
    jobs = [e for e in EMERGENCIES if (not only or e[0] in only) and (args.rebuild or not emerg_path(e[0]).exists())]
    logger.info("%d emergenc(ies) to build", len(jobs))
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(build_emergency, *e): e for e in jobs}
        for fut in as_completed(futures):
            key = futures[fut][0]
            try:
                spec = fut.result()
            except Exception as e:
                logger.error("FAILED %s: %s", key, e)
                continue
            tmp = emerg_path(key).with_suffix(".json.tmp")
            tmp.write_text(json.dumps(spec, indent=2, ensure_ascii=False) + "\n")
            tmp.replace(emerg_path(key))
            n = sum(len(s["items"]) for s in spec["items"])
            logger.info("%-12s %2d steps in %d sections, %d citations, %d searches — %s", key, n, len(spec["items"]),
                        len(spec["sources"]), spec["searches"], spec["version_note"][:80])


if __name__ == "__main__":
    main()
