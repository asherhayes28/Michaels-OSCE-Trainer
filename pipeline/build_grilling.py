"""
Builds the grilling bank (grilling/*.json) — quick-fire OSCE examiner questions served by
app/grilling.py. Offline, like the rest of pipeline/: run it, review the files, restart.

Two sources, both written by Claude Opus 5.5 and then checked card-by-card by a SEPARATE call
that didn't write them (fix or drop anything inaccurate, ambiguous or undrillable):

  1. vault  — the candidate's own "OSCE Drug Counselling" ATHLETICS flashcards (13 drugs) from
              their Obsidian vault, tidied into short answer points. Their content is kept where it's
              right; gaps are filled and errors corrected (the checker's notes say what changed).
  2. plan   — TOPIC_PLAN below: per drill group, the drugs and conditions OSCE examiners grill
              on, drawn from the past-stations list and its drug table. Each topic is written
              using the candidate's matching vault notes as reference where they exist.

Everything is pitched at Australian practice (eTG, AMH, Australian Immunisation Handbook,
RACGP) — generated cards are marked unreviewed until the candidate says otherwise.

  python -m pipeline.build_grilling                      # everything missing
  python -m pipeline.build_grilling --group Psychiatry   # one group (rebuilds its plan topics)
  python -m pipeline.build_grilling --group Neurology --topic "Myasthenia gravis" --count 4
  python -m pipeline.build_grilling --vault-only

Existing cards are kept unless their topic is rebuilt; a card with "reviewed": true is never
overwritten.
"""
import argparse
import json
import logging
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from anthropic import Anthropic

from pipeline.pipeline_config import ANTHROPIC_API_KEY, REPO_ROOT

logger = logging.getLogger("osce.build_grilling")

MODEL = "claude-opus-5-5"  # offline and accuracy-critical — the most capable model, high effort
EFFORT = "high"
MAX_TOKENS = 16000          # non-streaming; the SDK refuses larger without streaming
WORKERS = 6
TOPICS_PER_CALL = 3

GRILL_DIR = REPO_ROOT / "grilling"
VAULT_DIR = Path(os.environ.get("VAULT_DIR") or Path(__file__).resolve().parent.parent / "vault")  # optional
VAULT_EXCERPT_CHARS = 3500

# The candidate's ATHLETICS drug cards: vault note -> (drill group, cluster name).
VAULT_DRUGS = {
    "Lithium": ("Psychiatry", "Lithium"),
    "Clozapine": ("Psychiatry", "Clozapine"),
    "Warfarin": ("Cardiorespiratory", "Warfarin"),
    "Statin": ("Cardiorespiratory", "Statins"),
    "Angiotensin Converting Enzyme Inhibitor": ("Cardiorespiratory", "ACE inhibitors"),
    "Metformin": ("Abdominal & endocrine", "Metformin"),
    "Levothyroxine": ("Abdominal & endocrine", "Levothyroxine"),
    "Methotrexate": ("Musculoskeletal", "Methotrexate"),
    "Bisphosphonate": ("Musculoskeletal", "Bisphosphonates"),
    "Corticosteroid": ("Medicine", "Corticosteroids"),
    "Hormone Replacement Therapy": ("Women's health", "Menopausal hormone therapy"),
    "Emtricitabine-Tenofovir Disoproxil Fumarate": ("Primary care & prevention", "HIV PrEP"),
    "Iron Supplementation": ("Primary care & prevention", "Oral iron"),
}

# group -> [(cluster, kind, focus)]. Kind: medication | condition. Focus says what an examiner
# would grill on, so the cards cover the classic questions rather than trivia.
M, C = "medication", "condition"
TOPIC_PLAN: dict[str, list[tuple[str, str, str]]] = {
    "Psychiatry": [
        ("SSRIs", M, "adverse effects, serotonin syndrome, discontinuation, youth suicidality warning, onset time"),
        ("Antipsychotics", M, "EPSEs, NMS, metabolic monitoring, hyperprolactinaemia, QT"),
        ("Clozapine monitoring", M, "agranulocytosis/myocarditis monitoring schedule, constipation, smoking interaction"),
        ("Benzodiazepines", M, "clonazepam/diazepam risks, dependence and withdrawal, falls, driving, overdose"),
        ("Sodium valproate", M, "teratogenicity, hepatotoxicity, pancreatitis, monitoring, women of childbearing age"),
        ("Alcohol withdrawal", C, "timeline, withdrawal scale, benzodiazepine regimen, thiamine and Wernicke's"),
        ("Suicide risk assessment", C, "risk factors, protective factors, questions to ask, means restriction"),
        ("Serotonin syndrome vs NMS", C, "distinguishing features, causes, management"),
        ("Perinatal depression", C, "EPDS, risk factors, postpartum psychosis red flags, management"),
        ("Delirium", C, "causes (PINCH ME), 4AT, non-drug and drug management"),
        ("Acute mania", C, "features, admission criteria, first-line drugs"),
        ("Eating disorders", C, "admission criteria, refeeding syndrome"),
    ],
    "Cardiorespiratory": [
        ("DOACs", M, "apixaban/rivaroxaban/dabigatran: renal dosing, missed doses, reversal, contraindications"),
        ("Post-MI secondary prevention", M, "the drug list, DAPT duration, lifestyle, cardiac rehab"),
        ("Heart failure with reduced EF", M, "the four pillars, monitoring, drugs to avoid, fluid/weight advice"),
        ("Atrial fibrillation", C, "stroke risk score, rate vs rhythm control drugs, anticoagulation decision"),
        ("Hypertension drugs", M, "first-line classes, targets, adverse effects of each class"),
        ("Asthma inhalers", M, "SABA vs ICS-formoterol reliever, spacer technique, action plan, poor-control signs"),
        ("COPD", C, "COPD-X stepwise therapy, exacerbation management, pulmonary rehab, vaccines"),
        ("Community-acquired pneumonia", C, "severity scoring, eTG empirical antibiotics, follow-up CXR"),
        ("Pulmonary embolism", C, "Wells, investigations, anticoagulation, thrombolysis indication"),
        ("Infective endocarditis", C, "Duke criteria, blood cultures, risk factors, prophylaxis indications"),
        ("Pleural effusion", C, "Light's criteria, transudate vs exudate causes"),
        ("ECG emergencies", C, "hyperkalaemia, complete heart block, STEMI territories, VT ECG features"),
    ],
    "Abdominal & endocrine": [
        ("Insulin", M, "types and timing, hypoglycaemia recognition and treatment, sick day rules, injection sites"),
        ("SGLT2 inhibitors", M, "euglycaemic DKA, sick day/pre-op cessation, genital infections, benefits"),
        ("Sulfonylureas", M, "hypoglycaemia risk, elderly/renal caution, counselling"),
        ("Carbimazole and PTU", M, "agranulocytosis warning, pregnancy choice, monitoring"),
        ("Proton pump inhibitors", M, "long-term adverse effects, deprescribing"),
        ("Diabetic ketoacidosis", C, "diagnostic criteria, fluids, insulin, potassium"),
        ("Type 2 diabetes monitoring", C, "HbA1c targets, annual cycle of care, complication screening"),
        ("Hypothyroidism and hyperthyroidism", C, "symptoms, signs, TFT patterns"),
        ("Adrenal insufficiency", C, "steroid sick day rules, adrenal crisis management"),
        ("Inflammatory bowel disease", C, "UC vs Crohn's, severe flare criteria, extraintestinal features, flare management"),
        ("Coeliac disease", C, "serology on gluten, biopsy, associated conditions"),
        ("Cirrhosis", C, "decompensation features, causes, surveillance"),
        ("Hepatitis B serology", C, "interpreting HBsAg/anti-HBs/anti-HBc/HBeAg"),
    ],
    "Neurology": [
        ("Bell's palsy and Ramsay Hunt", C, "UMN vs LMN, prednisolone, antivirals, eye protection"),
        ("Acute stroke", C, "thrombolysis window and contraindications, clot retrieval, FAST"),
        ("TIA and stroke prevention", C, "urgent assessment, antiplatelets, statin, carotid imaging"),
        ("Antiepileptic drugs", M, "valproate, levetiracetam, carbamazepine, lamotrigine: key adverse effects, pregnancy"),
        ("Status epilepticus", C, "time thresholds, first-line benzodiazepine routes/doses, second-line"),
        ("Seizures and driving", C, "Assessing Fitness to Drive rules after a first seizure"),
        ("Headache red flags", C, "red flags, thunderclap causes, SAH investigation"),
        ("Bacterial meningitis", C, "empirical antibiotics, dexamethasone, contacts prophylaxis, LP contraindications"),
        ("Parkinson's disease", M, "levodopa, drugs to avoid, on-off, non-motor features"),
        ("Cauda equina syndrome", C, "red flags, urgent MRI"),
        ("Idiopathic intracranial hypertension", C, "papilloedema, who gets it, acetazolamide"),
        ("Carpal tunnel syndrome", C, "signs/tests, nerve conduction, management"),
        ("Guillain-Barré syndrome", C, "presentation, FVC monitoring, treatment"),
    ],
    "Musculoskeletal": [
        ("Gout", M, "acute flare drugs, allopurinol start/titration/target urate, colchicine toxicity"),
        ("Rheumatoid arthritis", C, "serology, DMARDs, joint pattern, extra-articular"),
        ("Hydroxychloroquine and sulfasalazine", M, "monitoring, eye screening, key adverse effects"),
        ("Osteoporosis", C, "DEXA T-score, risk factors, calcium/vitamin D, denosumab rebound"),
        ("Osteoarthritis", C, "first-line non-drug and drug management, what not to use"),
        ("Septic arthritis", C, "aspiration before antibiotics, empirical antibiotics, Kocher"),
        ("Low back pain", C, "red flags, yellow flags, management, imaging indications"),
        ("Psoriatic arthritis", C, "patterns, nail changes, dactylitis"),
        ("Ankle and knee injury rules", C, "Ottawa ankle rules, Ottawa knee rules"),
        ("Compartment syndrome", C, "early signs, pain on passive stretch, fasciotomy"),
        ("Hand fractures", C, "boxer's fracture, scaphoid fracture, snuffbox"),
    ],
    "Women's health": [
        ("Combined oral contraceptive", M, "absolute contraindications, missed pill rule, VTE risk, drug interactions"),
        ("Long-acting reversible contraception", M, "implant/IUD/injection: efficacy, adverse effects, duration"),
        ("Emergency contraception", M, "options and time windows"),
        ("Medications in pregnancy", M, "folic acid doses, iodine, teratogens to avoid"),
        ("Pre-eclampsia", C, "diagnosis, severe features, antihypertensives, magnesium, aspirin prophylaxis"),
        ("Antenatal care", C, "booking bloods, screening schedule, GDM OGTT timing"),
        ("Pelvic inflammatory disease", C, "diagnosis, eTG regimen, partner management"),
        ("Ectopic pregnancy", C, "risk factors, beta-hCG, management options"),
        ("Heavy menstrual bleeding", C, "investigations, medical and surgical options"),
        ("Cervical screening", C, "National Cervical Screening Program intervals, ages, self-collection"),
        ("Postpartum haemorrhage", C, "4 Ts, first-line uterotonics"),
        ("Polycystic ovary syndrome", C, "Rotterdam criteria, management"),
        ("Breast cancer risk", C, "family history red flags, BRCA, screening"),
    ],
    "Paediatrics & adolescents": [
        ("Childhood immunisation schedule", M, "National Immunisation Program ages and vaccines, contraindications"),
        ("Bronchiolitis", C, "admission criteria, supportive care, what not to give"),
        ("Croup", C, "severity, oral steroid, nebulised adrenaline"),
        ("Febrile seizures", C, "simple vs complex, parent counselling, when to investigate"),
        ("Paediatric dehydration and fluids", C, "assessment signs, oral rehydration, maintenance fluids"),
        ("Acute otitis media", C, "watchful waiting, amoxicillin indications, complications"),
        ("Pyloric stenosis", C, "presentation, metabolic picture, management"),
        ("Developmental milestones", C, "red flags at key ages"),
        ("Faltering growth", C, "causes, investigations, coeliac/CF screening"),
        ("Paediatric anaphylaxis", M, "adrenaline autoinjector doses by weight, ASCIA action plan"),
        ("Testicular torsion", C, "presentation, time-critical surgery"),
        ("Kawasaki disease", C, "criteria, IVIG and aspirin, coronary aneurysm"),
        ("Nocturnal enuresis", C, "alarm, desmopressin, when to investigate"),
    ],
    "Acute care & emergencies": [
        ("Anaphylaxis", M, "adrenaline dose/route/repeat, adjuncts, observation, discharge"),
        ("Sepsis", C, "recognition, antibiotics timing, fluids, lactate, escalation"),
        ("Hyperkalaemia", M, "ECG changes, calcium gluconate, insulin-dextrose, salbutamol, potassium removal"),
        ("Opioid overdose", M, "naloxone dosing, observation, re-sedation"),
        ("Paracetamol overdose", M, "4-hour level, nomogram, acetylcysteine indications"),
        ("Upper GI bleed", C, "Glasgow-Blatchford, resuscitation, PPI, endoscopy timing, variceal extras"),
        ("Acute severe asthma", C, "severity features, management sequence"),
        ("Hyponatraemia", C, "symptoms, causes, safe correction rate, ODS"),
        ("Major trauma", C, "primary survey, haemorrhage control, tranexamic acid, pelvic binder"),
        ("Head injury", C, "GCS, CT head indications, extradural vs subdural"),
        ("Bradyarrhythmias", M, "atropine, pacing, complete heart block causes"),
        ("Unstable tachyarrhythmias", C, "adverse features, synchronised cardioversion, adenosine for SVT"),
        ("Acute coronary syndrome", M, "initial drugs, STEMI reperfusion times"),
    ],
    "Medicine": [
        ("Acute kidney injury", C, "pre/renal/post causes, nephrotoxic drugs to withhold, KDIGO staging"),
        ("Hyponatraemia workup", C, "SIADH causes, investigations"),
        ("Iron deficiency anaemia", C, "iron studies interpretation, causes, when to scope"),
        ("Primary hyperaldosteronism", C, "hypertension with hypokalaemia, aldosterone-renin ratio"),
        ("Hypercalcaemia", C, "causes, symptoms, management"),
        ("Chronic kidney disease", C, "eGFR/ACR staging, ACE inhibitor, complications"),
        ("Cellulitis and necrotising fasciitis", C, "eTG antibiotics, necrotising fasciitis red flags"),
        ("Urinary tract infection", M, "eTG cystitis/pyelonephritis antibiotics, pregnancy, men"),
        ("VTE prophylaxis", M, "risk assessment, enoxaparin, contraindications"),
        ("End-of-life symptom management", M, "pain, breathlessness, nausea, agitation, secretions — drug for each"),
        ("Opioid prescribing", M, "adverse effects, constipation prophylaxis, conversion, naloxone"),
        ("Falls in the elderly", C, "falls-risk medications, postural hypotension, assessment"),
        ("Post-streptococcal glomerulonephritis", C, "presentation, investigations"),
    ],
    "Surgery": [
        ("Acute appendicitis", C, "signs, Alvarado, imaging, management"),
        ("Biliary disease", C, "biliary colic vs cholecystitis vs cholangitis, Charcot's triad, management"),
        ("Small bowel obstruction", C, "causes, signs, AXR, conservative management"),
        ("Perforated peptic ulcer", C, "presentation, erect CXR, management"),
        ("Diverticulitis", C, "uncomplicated vs complicated, antibiotics indications, colonoscopy after"),
        ("Acute pancreatitis", C, "causes, diagnosis, severity, management"),
        ("Pre-operative medication management", M, "anticoagulants, antiplatelets, SGLT2i, insulin, fasting"),
        ("Post-operative fever", C, "causes by day"),
        ("Post-operative complications", C, "ileus, wound haemorrhage, anastomotic leak, atelectasis"),
        ("Valid consent", C, "elements of valid consent, material risks"),
        ("Colonoscopy", C, "indications, bowel prep, risks"),
        ("Hernias", C, "inguinal vs femoral, strangulation signs"),
    ],
    "Primary care & prevention": [
        ("Adult vaccinations", M, "influenza, pneumococcal, shingles, pertussis in pregnancy — who and when"),
        ("Smoking cessation", M, "5As, NRT, varenicline, bupropion adverse effects"),
        ("Cardiovascular risk assessment", C, "Australian CVD risk calculator ages, high-risk without calculation, targets"),
        ("Cancer screening programs", C, "bowel, breast, cervical — ages and intervals"),
        ("Chlamydia and gonorrhoea", M, "testing, eTG treatment, contact tracing, test of reinfection"),
        ("Obstructive sleep apnoea", C, "Epworth, STOP-BANG, sleep study, CPAP, driving"),
        ("PSA testing", C, "counselling, causes of raised PSA, next steps"),
        ("Red eye", C, "conjunctivitis vs acute angle-closure vs anterior uveitis vs keratitis red flags"),
        ("Otitis externa", C, "management, malignant otitis externa"),
        ("Fitness to drive", C, "conditions that affect driving, who reports"),
        ("Lifestyle advice", C, "alcohol guidelines, physical activity, BMI and waist targets"),
        ("Eczema in children", M, "emollients, topical steroid potency/fingertip units, steroid phobia"),
    ],
    "Communication & counselling": [
        ("Decision-making capacity", C, "the four elements, when to assess, what if lacking"),
        ("Open disclosure", C, "steps after an adverse event, what to say and not say"),
        ("Confidentiality exceptions", C, "mandatory reporting, risk to others, notifiable diseases"),
        ("Mature minor", C, "Gillick competence, confidentiality for adolescents"),
        ("Working with interpreters", C, "when, how, who not to use"),
        ("De-escalation", C, "verbal and environmental strategies, safety"),
        ("Advance care planning", C, "advance care directive, substitute decision-maker, goals of care"),
        ("Medication counselling essentials", C, "teach-back, written info, adherence aids, CMI"),
    ],
}

CARD_SCHEMA = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "description": "short kebab-case slug, unique within the topic"},
        "cluster": {"type": "string", "description": "the topic name exactly as given"},
        "kind": {"type": "string", "enum": ["medication", "condition"]},
        "yield": {"type": "string", "enum": ["high", "core"]},
        "question": {"type": "string"},
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "short": {"type": "string"},
                    "detail": {"type": "string"},
                    "accept": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["short", "detail", "accept"],
                "additionalProperties": False,
            },
        },
        "explanation": {"type": "string"},
        "sources": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["id", "cluster", "kind", "yield", "question", "items", "explanation", "sources"],
    "additionalProperties": False,
}

CARDS_OUTPUT = {
    "type": "object",
    "properties": {"cards": {"type": "array", "items": CARD_SCHEMA}},
    "required": ["cards"],
    "additionalProperties": False,
}

VERIFY_OUTPUT = {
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
                },
                "required": ["index", "verdict", "reason", "card"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["checks"],
    "additionalProperties": False,
}

CARD_RULES = """Each card is one question an OSCE examiner might fire at a final-year Australian
medical student after a station ("What are the complications of clozapine?", "What's the
first-line management of Ramsay Hunt syndrome?"), plus the answer points that would earn full
marks. The student answers out loud from memory and is marked point by point.

Card rules:
- Clinical content follows current Australian practice: Therapeutic Guidelines (eTG), AMH, the
  Australian Immunisation Handbook, RACGP guidelines, Heart Foundation, ASCIA, national
  screening programs. Australian drug names and spelling (aciclovir, adrenaline, furosemide,
  paracetamol). If guidance has changed recently, use the current version.
- The question asks for ONE thing, unambiguously, and every answer point answers it. Don't mix
  "adverse effects and monitoring" in one card — make two cards.
- 1-8 answer points: the set an examiner would expect for full marks, high-yield first — aim
  for 3-6; go to 7-8 only when examiners genuinely expect that many. For open lists ("adverse
  effects"), include the important/classic ones, not every possible one.
  A one- or two-point card is fine for a "drug of choice" question.
- `short` is what the student would actually say: 1-5 words ("Agranulocytosis", "Valaciclovir
  or famciclovir", "Prednisolone"). `detail` is the clinically useful why/how in at most ~20
  words (frequency, threshold, dose only when a dose is classic exam knowledge, e.g. adrenaline
  0.5 mg IM). Never put a different answer point inside `detail`.
- `accept`: 1-5 other ways a student would naturally SAY this point out loud — synonyms, lay or
  technical equivalents, standard abbreviations ("Bradycardia" -> ["slow heart rate", "slow
  ventricular rate"]). Each must mean the same thing: never broader, vaguer, or a different point.
- The question must not give away any answer point.
- `explanation`: 1-3 sentences tying it together — the thing worth remembering.
- `yield`: "high" for classic, frequently grilled facts; "core" for the rest.
- No trivia, no mechanisms-only biochemistry, no eponyms nobody uses.
- `sources`: the vault note names you drew on (empty if none)."""

GENERATE_SYSTEM = f"""You write a high-yield OSCE grilling question bank for a final-year
Australian medical student who has about a month until their exam.

{CARD_RULES}

For each topic, write 3-5 cards covering what examiners actually grill on (the topic's focus is
given). Reference notes from the student's own study vault are attached where they exist: use
them to match how the student learnt it, but where they are wrong or out of date, follow current
Australian guidance instead."""

VAULT_SYSTEM = f"""You turn a medical student's own ATHLETICS drug-counselling flashcards into
grilling cards for verbal recall drills.

{CARD_RULES}

ATHLETICS: Action, Timing, How it's taken, Length of treatment, Effects (expected + side
effects), Tests/monitoring, Interactions, Complications/contraindications, Supplementary advice.

Turn the drug's flashcards into 5-9 cards, one per question an examiner would ask (you may merge
thin sections, e.g. timing + how + length into one "how should it be taken" card). Keep the
student's content and phrasing where it's right, add important points their cards miss, and fix
anything wrong, outdated or not Australian practice. Write clean cards — no annotations about
what was added or changed, and no references to "the student" or their cards.
`sources` = ["<note name>"]."""

VERIFY_SYSTEM = f"""You are a senior Australian clinician and OSCE examiner auditing a question
bank that another author wrote. You did not write these cards. Be strict: a wrong card taught
by rote is worse than no card.

{CARD_RULES}

Check every card, and return each one:
- "ok": clinically accurate for current Australian practice, unambiguous, the points answer the
  question completely and nothing else, nothing given away. Return the card unchanged.
- "fixed": salvageable — return the corrected card (fix wrong facts, outdated guidance, a
  missing classic point, an answer point that doesn't fit the question, overlong short/detail).
  Say what you changed in `reason`.
- "drop": wrong at its core, trivia, or impossible to mark fairly. Return it unchanged; say why.
Keep the card's id, cluster and sources."""


def client() -> Anthropic:
    return Anthropic(api_key=ANTHROPIC_API_KEY, timeout=900, max_retries=3)


def _call(system: str, user: str, schema: dict) -> dict:
    """One structured-output call. The project's pinned SDK predates output_config, so the
    current parameters go through extra_body and the response is read from the raw JSON."""
    raw = client().messages.with_raw_response.create(
        model=MODEL,
        max_tokens=MAX_TOKENS,
        system=system,
        messages=[{"role": "user", "content": user}],
        extra_body={
            "output_config": {"effort": EFFORT, "format": {"type": "json_schema", "schema": schema}},
            # Medical content occasionally trips a safety classifier; fall back rather than fail.
            "fallbacks": "default",
        },
        extra_headers={"anthropic-beta": "server-side-fallback-2026-07-01"},
    )
    data = json.loads(raw.http_response.text)
    if data.get("stop_reason") in ("refusal", "max_tokens"):
        raise RuntimeError(f"model stopped: {data.get('stop_reason')} {data.get('stop_details')}")
    text = next(b["text"] for b in data["content"] if b["type"] == "text")
    return json.loads(text)


# ---- Vault access ----

_vault_index: dict[str, Path] | None = None
_vault_lock = threading.Lock()


def vault_index() -> dict[str, Path]:
    """note name (lower-case) -> path. Built once, under a lock: the build workers all call this
    at start-up, and a half-built index silently reports notes as missing."""
    global _vault_index
    with _vault_lock:
        if _vault_index is None:
            index: dict[str, Path] = {}
            if VAULT_DIR.is_dir():
                for p in VAULT_DIR.rglob("*.md"):
                    index.setdefault(p.stem.lower(), p)
            _vault_index = index
    return _vault_index


def vault_excerpt(name: str) -> str | None:
    path = vault_index().get(name.lower())
    if path is None:
        return None
    text = path.read_text(errors="ignore")
    text = "\n".join(l for l in text.splitlines()
                     if not l.startswith("<!--ID") and not re.fullmatch(r"\s*(#\S+\s*)+", l))
    return text[:VAULT_EXCERPT_CHARS]


def related_notes(cluster: str, focus: str) -> list[str]:
    """Vault notes whose name matches the topic or a term in its focus line."""
    terms = [cluster] + [t.strip() for t in re.split(r"[,:;/()]| vs ", focus) if len(t.strip()) > 3]
    found = []
    for t in terms:
        for candidate in (t, t.rstrip("s"), t.title()):
            if candidate.lower() in vault_index() and candidate.lower() not in [f.lower() for f in found]:
                found.append(vault_index()[candidate.lower()].stem)
                break
    return found[:4]


def athletics_cards(note: str) -> str | None:
    path = vault_index().get(note.lower())
    if path is None:
        return None
    text = path.read_text(errors="ignore")
    start = text.find("**OSCE Drug Counselling")
    if start < 0:
        return None
    lines = [l for l in text[start:].splitlines()
             if not l.startswith("<!--ID") and not re.fullmatch(r"\s*(#\S+\s*)+", l)]
    return "\n".join(lines).strip()


def flag_lessons(group: str) -> list[str]:
    """Rules distilled from the candidate's flags on this group's cards (app/drill_feedback.py)."""
    try:
        from app.db import get_drill_lessons
        return get_drill_lessons(["bank:all", f"grill:{group}"], limit=15)
    except Exception:
        return []


# ---- Building ----

def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:48] or "x"


def _verify(cards: list[dict], system: str | None = None) -> tuple[list[dict], list[str]]:
    """Independent check; returns (kept cards, log lines). `system`: another bank's audit rules
    (pipeline/build_rapidfire.py) — same card shape, same verdicts."""
    if not cards:
        return [], []
    listing = "\n\n".join(f"CARD {i}:\n{json.dumps(c, ensure_ascii=False, indent=1)}" for i, c in enumerate(cards))
    out = _call(system or VERIFY_SYSTEM, f"Audit these {len(cards)} cards.\n\n{listing}", VERIFY_OUTPUT)
    kept, log = [], []
    seen = set()
    for chk in out["checks"]:
        i = chk["index"]
        if not 0 <= i < len(cards) or i in seen:
            continue
        seen.add(i)
        if chk["verdict"] == "drop":
            log.append(f"DROP {cards[i]['cluster']}: {cards[i]['question']} — {chk['reason']}")
            continue
        card = chk["card"] if chk["verdict"] == "fixed" else cards[i]
        if chk["verdict"] == "fixed":
            log.append(f"FIX  {cards[i]['cluster']}: {cards[i]['question']} — {chk['reason']}")
        kept.append(card)
    for i in range(len(cards)):  # a card the checker skipped is not trusted
        if i not in seen:
            log.append(f"DROP {cards[i]['cluster']}: {cards[i]['question']} — not checked")
    return kept, log


def _finalise(cards: list[dict], group: str, provenance: str, max_items: int = 8) -> list[dict]:
    out = []
    for c in cards:
        items = [{"short": it["short"].strip(), "detail": it["detail"].strip(),
                  "accept": [a.strip() for a in it.get("accept", []) if a.strip()][:5]}
                 for it in c["items"] if it.get("short", "").strip()][:max_items]
        if not items:
            continue
        out.append({
            "id": f"{_slug(c['cluster'])}--{_slug(c['id'])}",
            "group": group,
            "cluster": c["cluster"],
            "kind": c["kind"],
            "yield": c["yield"],
            "question": c["question"].strip(),
            "items": items,
            "explanation": c["explanation"].strip(),
            "provenance": provenance,
            "sources": c.get("sources", []),
            "reviewed": False,
        })
    return out


def build_vault_drug(note: str) -> tuple[list[dict], list[str]]:
    group, cluster = VAULT_DRUGS[note]
    cards_text = athletics_cards(note)
    if not cards_text:
        return [], [f"SKIP {note}: no ATHLETICS cards found in vault"]
    user = (f"Drug: {cluster} (vault note \"{note}\"). Use exactly \"{cluster}\" as each card's "
            f"cluster.\n\nTHE STUDENT'S FLASHCARDS:\n{cards_text}")
    drafted = _call(VAULT_SYSTEM, user, CARDS_OUTPUT)["cards"]
    for c in drafted:
        c["cluster"] = cluster
    kept, log = _verify(drafted)
    return _finalise(kept, group, "vault"), log


def build_topics(group: str, topics: list[tuple[str, str, str]], count: int | None = None) -> tuple[list[dict], list[str]]:
    parts = []
    for cluster, kind, focus in topics:
        block = f"TOPIC: {cluster}\n  kind: {kind}\n  focus: {focus}"
        if count:
            block += f"\n  write exactly {count} cards"
        for note in related_notes(cluster, focus):
            ex = vault_excerpt(note)
            if ex:
                block += f"\n  VAULT NOTE \"{note}\":\n" + "\n".join("    " + l for l in ex.splitlines())
        parts.append(block)
    user = (f"Drill group: {group}. Use each topic's name exactly as the card's cluster.\n\n"
            + "\n\n".join(parts))
    lessons = flag_lessons(group)
    if lessons:
        user += ("\n\nRULES LEARNT FROM THE STUDENT'S FLAGS ON THIS GROUP (follow them):\n"
                 + "\n".join(f"- {l}" for l in lessons))
    drafted = _call(GENERATE_SYSTEM, user, CARDS_OUTPUT)["cards"]
    names = {t[0] for t in topics}
    drafted = [c for c in drafted if c["cluster"] in names]
    kept, log = _verify(drafted)
    return _finalise(kept, group, "generated"), log


# ---- Tidy pass: make existing cards fair to mark by voice ----

TIDY_BATCH = 12

TIDY_OUTPUT = {
    "type": "object",
    "properties": {
        "cards": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "items": CARD_SCHEMA["properties"]["items"],
                    "change": {"type": "string", "description": "What you changed beyond adding accept lists, or empty."},
                },
                "required": ["id", "items", "change"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["cards"],
    "additionalProperties": False,
}

TIDY_SYSTEM = """You prepare a bank of OSCE grilling cards for VOICE marking: a medical student
answers out loud, and an AI marks each answer point as said or not. Students lose marks unfairly
when a point is worded the way a textbook writes it rather than the way people say it. Fix that
without making the cards easier.

For every card, return its answer points with:
- `accept`: 1-5 other ways a student would naturally say this point out loud — synonyms, lay or
  technical equivalents, standard abbreviations, the common shorthand ("Slow escape rhythm" ->
  ["bradycardia", "slow ventricular rate", "slow heart rate"]). Each must mean the SAME thing —
  never broader, vaguer, or a different point. Don't list something that would be a different
  answer point on the same card.
- `short`: keep it, unless it's phrasing nobody would say aloud — then use the natural spoken
  form and move the textbook wording into `accept`.
- Merge two points into one ONLY when one is merely a restatement or definition of the other (the
  same piece of knowledge said twice). Distinct findings stay separate even if related.
- Never add, drop or change a clinical fact; keep each `detail` (merge details when merging).
Report anything beyond accept lists in `change`. Return every card, ids unchanged."""


def tidy_group(group: str) -> list[str]:
    cards = load_bank(group)
    todo = [c for c in cards if not c.get("reviewed") and not c.get("tidied")]
    log = []
    by_id = {c["id"]: c for c in cards}
    for i in range(0, len(todo), TIDY_BATCH):
        batch = todo[i:i + TIDY_BATCH]
        listing = "\n\n".join(json.dumps({"id": c["id"], "question": c["question"], "items": c["items"]},
                                          ensure_ascii=False) for c in batch)
        try:
            out = _call(TIDY_SYSTEM, f"Prepare these {len(batch)} cards.\n\n{listing}", TIDY_OUTPUT)
        except Exception as e:
            log.append(f"[{group}] TIDY FAILED batch {i // TIDY_BATCH}: {e}")
            continue
        for row in out["cards"]:
            card = by_id.get(row["id"])
            if card is None or card.get("reviewed") or not row["items"]:
                continue
            card["items"] = [{"short": it["short"].strip(), "detail": it["detail"].strip(),
                              "accept": [a.strip() for a in it.get("accept", []) if a.strip()][:5]}
                             for it in row["items"] if it.get("short", "").strip()][:8]
            card["tidied"] = True
            if row.get("change"):
                log.append(f"[{group}] TIDY {card['cluster']}: {card['question']} — {row['change']}")
        # Re-read and merge so a parallel build of this group isn't clobbered, then save.
        fresh = {c["id"]: c for c in load_bank(group)}
        fresh.update({c["id"]: c for c in batch if c.get("tidied")})
        save_bank(group, list(fresh.values()))
    return log


# ---- Bank files ----

def bank_path(group: str) -> Path:
    return GRILL_DIR / f"{_slug(group)}.json"


def load_bank(group: str) -> list[dict]:
    p = bank_path(group)
    return json.loads(p.read_text())["cards"] if p.exists() else []


def save_bank(group: str, cards: list[dict]):
    GRILL_DIR.mkdir(exist_ok=True)
    seen, unique = set(), []
    for c in cards:
        cid, n = c["id"], 2
        while c["id"] in seen:  # two cards slugged alike — keep both
            c["id"] = f"{cid}-{n}"
            n += 1
        seen.add(c["id"])
        unique.append(c)
    # Atomic replace: the live server reads these files on every drill request.
    tmp = bank_path(group).with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"group": group, "cards": unique}, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(bank_path(group))


def merge(existing: list[dict], new: list[dict], rebuilt_clusters: set[str], append: bool) -> list[dict]:
    """Replace the rebuilt clusters' unreviewed cards with the new ones (or just add, when
    `append`); reviewed cards are never touched."""
    if append:
        return existing + new
    keep = [c for c in existing if c["cluster"] not in rebuilt_clusters or c.get("reviewed")]
    return keep + new


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    for noisy in ("httpx", "httpcore", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--group", help="only this drill group")
    ap.add_argument("--topic", help="with --group: write cards on this (new or existing) topic")
    ap.add_argument("--count", type=int, help="with --topic: how many cards")
    ap.add_argument("--kind", default="condition", choices=["medication", "condition"])
    ap.add_argument("--vault-only", action="store_true")
    ap.add_argument("--plan-only", action="store_true")
    ap.add_argument("--rebuild", action="store_true", help="rebuild topics that already have cards")
    ap.add_argument("--tidy", action="store_true",
                    help="add spoken accept-phrasings to existing cards (and merge restated points)")
    args = ap.parse_args()

    if args.tidy:
        groups = [args.group] if args.group else sorted(
            json.loads(p.read_text())["group"] for p in GRILL_DIR.glob("*.json"))
        log = []
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            for group, glog in zip(groups, pool.map(tidy_group, groups)):
                logger.info("%-28s tidied (%d changes noted)", group, len(glog))
                log.extend(glog)
        (GRILL_DIR / "_tidy_log.txt").write_text("\n".join(log) + "\n")
        return

    jobs = []  # (group, label, fn, clusters, append)
    if args.topic:
        if not args.group:
            ap.error("--topic needs --group")
        focus = next((f for c, _, f in TOPIC_PLAN.get(args.group, []) if c == args.topic), "the classic exam questions")
        jobs.append((args.group, args.topic, lambda: build_topics(args.group, [(args.topic, args.kind, focus)], args.count),
                     {args.topic}, True))
    else:
        existing = {g: {c["cluster"] for c in load_bank(g)} for g in set(TOPIC_PLAN) | {g for g, _ in VAULT_DRUGS.values()}}
        if not args.plan_only:
            for note, (group, cluster) in VAULT_DRUGS.items():
                if args.group and group != args.group:
                    continue
                if cluster in existing.get(group, set()) and not args.rebuild:
                    continue
                jobs.append((group, f"vault:{cluster}", lambda n=note: build_vault_drug(n), {cluster}, False))
        if not args.vault_only:
            for group, topics in TOPIC_PLAN.items():
                if args.group and group != args.group:
                    continue
                todo = [t for t in topics if args.rebuild or args.group or t[0] not in existing.get(group, set())]
                for i in range(0, len(todo), TOPICS_PER_CALL):
                    chunk = todo[i:i + TOPICS_PER_CALL]
                    jobs.append((group, ", ".join(t[0] for t in chunk),
                                 lambda g=group, c=chunk: build_topics(g, c), {t[0] for t in chunk}, False))

    logger.info("%d build job(s) on %s", len(jobs), MODEL)
    results: dict[str, list] = {}
    review_log = []
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(fn): (group, label, clusters, append) for group, label, fn, clusters, append in jobs}
        for fut in as_completed(futures):
            group, label, clusters, append = futures[fut]
            try:
                cards, log = fut.result()
            except Exception as e:
                logger.error("FAILED %s / %s: %s", group, label, e)
                review_log.append(f"FAILED {group} / {label}: {e}")
                continue
            logger.info("%-28s %-60s %2d cards (%d checker notes)", group, label[:60], len(cards), len(log))
            review_log.extend(f"[{group}] {l}" for l in log)
            # Write after each job so an interrupted run keeps what it finished.
            save_bank(group, merge(load_bank(group), cards, clusters, append))
            results.setdefault(group, []).extend(cards)

    GRILL_DIR.mkdir(exist_ok=True)
    (GRILL_DIR / "_build_log.txt").write_text("\n".join(review_log) + "\n")
    total = sum(len(load_bank(g)) for g in {j[0] for j in jobs})
    logger.info("Done: %d new cards; checker notes in grilling/_build_log.txt; %d cards in the touched groups.",
                sum(len(v) for v in results.values()), total)


if __name__ == "__main__":
    main()
