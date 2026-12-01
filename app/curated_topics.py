"""
Real past OSCE station topics (transcribed from pipeline/inputs/exemplars/Past-osce-stations.pdf,
a table of station topics 2014-2025 from the user's exam), generated into full cases so they can
be re-practiced — some are genuinely high-yield/left-field topics worth deliberately targeting.

Selection policy (per explicit user instruction): every not-yet-practiced curated topic that
already has a generated case gets EQUAL probability alongside genuinely fresh generation — not a
fixed 50/50 split against the whole pool. With N ready-and-unpracticed curated cases, each one
and "fresh" each get a 1/(N+1) chance. This means the curated pool gets proportionally MORE
weight as it grows, which is the intended behaviour: these are cases the user wants to
deliberately work through, not a capped side-pool.
"""
import logging
import random
import time

from app.db import (
    insert_curated_topics,
    mark_curated_topic_practiced_by_case,
    set_curated_topic_case,
    set_curated_topic_error,
    ungenerated_curated_topics,
    unpracticed_curated_topics_with_case,
)

logger = logging.getLogger("osce.curated_topics")

# discipline_hint values map onto pipeline.pipeline_config.DISCIPLINE_POOL; left as None where
# the historical column/topic doesn't map cleanly onto one discipline and the generation model
# should just decide for itself.
_TOPICS: list[dict] = []


def _add(label: str, discipline_hint: str | None, year: str):
    _TOPICS.append({"label": label, "discipline_hint": discipline_hint, "year_seen": year})


# --- Medicine ---
for label, year in [
    ("CXR interpretation station", "2014"), ("Gout", "2014"),
    ("SVT", "2016"), ("Post viral cough", "2016"), ("Malena (melaena) history", "2016"),
    ("CXR interpretation station", "2017"), ("Acute abdominal pain", "2017"),
    ("Calf pain", "2018"), ("Acute gout", "2018"),
    ("Elderly patient with hyponatraemia", "2021"), ("Post-strep glomerulonephritis", "2021"),
    ("COVID-19 history", "2021"), ("Hypothyroidism", "2021"),
    ("18yo female with hypertension and muscle weakness, interpret ECG and bloods", "2022"),
    ("T2DM presenting as increased urinary frequency in a man", "2023"),
    ("Psoriatic arthritis", "2023"),
]:
    _add(label, "medicine", year)

# --- Surgery ---
for label, year in [
    ("Consent for colonoscopy", "2014"),
    ("Pre-anaesthetic history for hernia repair", "2018"),
    ("Consent for laparoscopic cholecystectomy", "2021"),
    ("Post-op ileus", "2021"), ("Post-op wound haemorrhage", "2021"),
    ("GORD — Nissen/Watson fundoplication counselling", "2022"),
    ("Diverticulitis: abdominal exam, diagnosis, management", "2023"),
    ("Appendicitis", "2023"),
]:
    _add(label, "surgery", year)

# --- Physical exam ---
for label, year in [
    ("ENT exam — otitis externa", "2014"), ("Cardiac murmur exam", "2014"),
    ("Neck exam for neuropathy", "2014"),
    ("Hip exam + X-ray showing OA", "2015"),
    ("Upper limb neuro exam", "2016"), ("Cardiac murmur exam", "2016"),
    ("Cardiac exam", "2017"),
    ("Hip exam", "2018"), ("Cardiac murmur exam", "2018"), ("Ophthalmic exam for driving fitness", "2018"),
    ("Full abdominal exam leading to cholecystitis diagnosis", "2021"),
    ("Lower limb neuro exam with immediate cauda equina management", "2022"),
    ("Diverticulitis: abdominal exam, diagnosis, management", "2023"),
]:
    _add(label, "generic_skills", year)

# --- Women's Health ---
for label, year in [
    ("Subfertility discussion", "2014"), ("Antenatal booking appointment and dating", "2014"),
    ("Antenatal booking appointment and dating", "2015"),
    ("Contraception counselling", "2016"), ("Antenatal booking appointment and dating", "2016"),
    ("Women's health check", "2017"),
    ("PID with cervical swab", "2018"), ("Morphology scan counselling", "2018"),
    ("Menorrhagia", "2021"),
    ("Infertility discussion (patient BMI 40)", "2022"),
    ("Contraception counselling", "2023"), ("Termination of pregnancy counselling", "2023"),
    ("Menopause presenting with trouble sleeping", "2023"),
    ("Women's health counselling, 45yo with no abnormal findings", "2024"),
    ("STI history/counselling", "2024"),
    ("Menopause", "2025"),
    ("Breast cancer risk assessment (family history), risk reduction and screening discussion", "2025"),
]:
    _add(label, "womens_health", year)

# --- ALS / acute ---
for label, year in [
    ("Paediatric resuscitation post febrile seizure, parent present", "2014"),
    ("Conscious VT", "2015"),
    ("Paediatric resuscitation post febrile seizure, parent present", "2016"),
    ("Opioid overdose", "2017"),
    ("Complete heart block with hypernatraemia", "2018"),
    ("Unstable AF with deranged electrolytes", "2021"), ("Post-op wound haemorrhage following bowel resection", "2021"),
    ("MVA trauma assessment", "2022"), ("Unstable AF with deranged electrolytes", "2022"),
    ("Subdural haematoma on neuro ward", "2023"),
    ("MVA with conservatively-managed pelvic fracture and intra-abdominal bleeding", "2023"),
    ("A-E assessment: upper GI bleed", "2024"),
    ("A-E assessment: anaphylaxis", "2024"),
    ("Pneumonia with sepsis (A-E)", "2025"),
    ("Sepsis with hypotension due to cellulitis or necrotising fasciitis (A-E)", "2025"),
]:
    _add(label, "acute_health", year)

# --- Paediatrics ---
for label, year in [
    ("Paediatric respiratory exam", "2014"),
    ("Bronchiolitis", "2015"), ("Pertussis phone consult", "2015"),
    ("Developmental delay", "2017"),
    ("Pneumonia with CXR interpretation", "2018"),
    ("Developmental delay", "2021"), ("Poor growth", "2021"),
    ("8yo with bed wetting (prior workup already done), febrile seizures, poor growth", "2022"),
    ("Query pyloric stenosis", "2022"),
    ("Bronchiolitis", "2023"), ("OSA in an obese child, post-adenoidectomy", "2023"),
    ("Testicular torsion", "2024"),
    ("Pyloric stenosis", "2024"),
    ("Otitis media with effusion", "2025"),
    ("Faltering growth — possible coeliac disease or cystic fibrosis", "2025"),
]:
    _add(label, "childs_health", year)

# --- Psychiatry ---
for label, year in [
    ("Mania history", "2014"), ("Alcohol use history", "2014"),
    ("Mania history plus starting bipolar treatment", "2015"),
    ("PTSD in a farmer", "2016"),
    ("PTSD in a farmer", "2017"), ("Post-natal depression with psychosis", "2017"),
    ("Explaining borderline personality disorder to family", "2018"), ("Psychosis MSE (watch video, respond)", "2018"),
    ("Schizophreniform MSE (watch video, respond)", "2021"), ("Paracetamol overdose risk screen", "2021"),
    ("Vague depression / suicide risk screen", "2022"), ("Borderline personality disorder screen and management", "2022"), ("OCD", "2022"),
    ("Depression history", "2024"),
    ("Schizophrenia/psychosis", "2024"),
    ("Suicide risk assessment, BPD, after overdose", "2025"),
    ("Suicidal ideation with deteriorating heart disease and firearm access", "2025"),
]:
    _add(label, "mental_health", year)

# --- Counselling / general practice ---
for label, year in [
    ("MMR vaccine counselling", "2014"), ("Starting warfarin counselling", "2014"),
    ("Asthma action plan", "2015"), ("Anaphylaxis action plan counselling", "2015"),
    ("Asthma action plan", "2016"), ("Diabetic neuropathy management, Indigenous patient", "2016"), ("Breaking bad news — chlamydia", "2016"),
    ("Anaphylaxis action plan counselling", "2017"), ("Diabetic neuropathy management, Indigenous patient", "2017"), ("Breaking bad news — bowel cancer", "2017"),
    ("Elevated PSA discussion", "2018"),
    ("COVID-19 vaccine counselling", "2021"),
    ("Starting metformin counselling", "2022"), ("Post-MI medications counselling", "2022"), ("Sleep apnoea management and polysomnography interpretation", "2022"), ("Breaking bad news — chlamydia", "2022"),
    ("Patient's grandchild upset about a medication error", "2023"),
    ("Carpal tunnel syndrome: history, exam, and management", "2024"),
    ("Lower back muscle strain", "2024"),
    ("Cardiovascular risk assessment and lifestyle advice before starting antihypertensives", "2025"),
    ("Palliative care communication", "2025"),
    ("Hip exam and osteoarthritis management", "2025"),
    ("De-escalating a patient who wants to leave", "2025"),
]:
    _add(label, "primary_care", year)

# --- Procedural / general surgery / general medicine from the 2024-2025 day lists ---
for label, discipline, year in [
    ("Procedural station: inserting an NG tube", "generic_skills", "2024"),
    ("Paroxysmal AF with RBBB", "medicine", "2024"),
    ("Acute cholecystitis", "surgery", "2024"),
    ("Heart block", "medicine", "2024"),
    ("Procedural station: inserting a urinary catheter", "generic_skills", "2024"),
    ("Exacerbation of ulcerative colitis/diverticulitis progressing to sepsis/peritonitis", "surgery", "2024"),
    ("Pleural effusion", "medicine", "2025"),
    ("Small bowel obstruction with abdominal exam", "surgery", "2025"),
    ("Papilloedema / intracranial hypertension", "medicine", "2025"),
    ("Pneumoperitoneum / peptic ulcer perforation", "surgery", "2025"),
]:
    _add(label, discipline, year)


def seed_curated_topics():
    insert_curated_topics(_TOPICS)
    logger.info("Seeded %d curated topics (idempotent, skips existing labels)", len(_TOPICS))


def pick_generation_source() -> tuple[str, dict | None]:
    """Returns ("curated", topic_row) or ("fresh", None). Equal probability across every
    not-yet-practiced curated topic that already has a case, plus one slot for "fresh"."""
    pool = unpracticed_curated_topics_with_case()
    n = len(pool)
    if n == 0:
        return "fresh", None
    # n topics + 1 "fresh" slot, each equally likely
    r = random.randint(0, n)
    if r == n:
        return "fresh", None
    return "curated", pool[r]


def mark_practiced(case_id: str):
    mark_curated_topic_practiced_by_case(case_id)


def generate_all_pending(delay_sec: float = 2.0):
    """Background-run: generates a case for every curated topic that doesn't have one yet.
    Meant to be run as a long-lived background task — logs progress, tolerates individual
    failures (records them on the topic row) rather than aborting the whole batch."""
    from app.case_generation import generate_one_case
    from app.db import get_conn, insert_generated_case

    pending = ungenerated_curated_topics()
    logger.info("Generating cases for %d pending curated topics", len(pending))
    for i, topic in enumerate(pending, 1):
        try:
            case = generate_one_case(
                discipline=topic.get("discipline_hint"),
                topic_hint=topic["label"],
            )
            with get_conn() as conn:
                insert_generated_case(conn, case)
            set_curated_topic_case(topic["id"], case["id"])
            logger.info("[%d/%d] Generated '%s' -> %s", i, len(pending), topic["label"], case["id"])
        except Exception as e:
            logger.exception("[%d/%d] Failed to generate case for topic '%s'", i, len(pending), topic["label"])
            set_curated_topic_error(topic["id"], str(e)[:500])
        time.sleep(delay_sec)
    logger.info("Curated topic generation batch complete")
