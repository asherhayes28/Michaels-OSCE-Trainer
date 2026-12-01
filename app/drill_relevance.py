"""Exam relevance of each drill — the "yield" half of drill sampling (weakness is the other half,
in drills.unit_accuracy). Without it, a never-drilled high-yield checklist and a never-drilled
low-yield one look identical to the sampler, and with ~200 units plus station extras some would
never come up before the exam.

A checklist's relevance multiplies the sampling weight of every unit drawn from it:

  past stations — how often the real exam (and the peer practice sessions) has set a station
                  this checklist answers. The strongest signal, so the widest range.
  disciplines   — how many of the exam's 8 station rooms it serves (systems review: all 8;
                  SPIKES: a few). Broad checklists pay off in more stations.
  domains       — which of the 5 marked exam domains it trains, scaled by how weak you are in
                  them (analytics.domain_weakness_scores: peer feedback + graded sessions, live).

Then a depth discount: the whole-checklist outline and its main sections matter more than a deep
sub-section ("Knee → Special tests → Ligaments") — forgetting a whole stage costs more marks.

Edit CHECKLIST_TAGS to re-rank; a checklist missing from it gets a neutral 1.0.
"""
from pipeline.pipeline_config import DISCIPLINE_POOL, EXAM_DOMAIN_POOL

ALL = DISCIPLINE_POOL

# past: stations in Past-osce-stations.pdf (2014–2025) + peer feedback sheets this checklist
# answers, capped at PAST_CAP. Evidence noted alongside so a count can be checked or argued with.
CHECKLIST_TAGS: dict[str, dict] = {
    "generalhistoryapproach": {"past": 6, "disciplines": ALL, "domains": ["history_taking", "communication"]},
    # Every history station.
    "systems_review": {"past": 6, "disciplines": ALL, "domains": ["history_taking"]},
    # Every history station.
    "wwqqaab": {"past": 6, "disciplines": ["medicine", "surgery", "primary_care", "acute_health",
                                           "childs_health", "womens_health"], "domains": ["history_taking"]},
    # Calf pain, acute abdo, gout, appendicitis, diverticulitis, cholecystitis, back strain,
    # testicular torsion, SBO, perforation.
    "ample": {"past": 6, "disciplines": ["acute_health", "surgery"], "domains": ["history_taking"]},
    # An A–E/ALS station every year: MVA ×2, GI bleed, anaphylaxis, sepsis, post-op haemorrhage.
    "sssss": {"past": 6, "disciplines": ["mental_health"], "domains": ["history_taking"]},
    # A psych history every year: mania ×2, PTSD ×2, BPD, OD, depression, psychosis, suicide ×2.
    "smocc": {"past": 6, "disciplines": ["womens_health", "primary_care"], "domains": ["history_taking"]},
    # Women's health every year: subfertility, booking ×3, contraception ×2, menorrhagia,
    # termination, menopause ×2, STI, breast cancer risk.
    "binds": {"past": 6, "disciplines": ["childs_health"], "domains": ["history_taking"]},
    # Bronchiolitis ×2, pertussis, developmental delay ×2, poor/faltering growth ×3, pyloric
    # stenosis ×2, bedwetting, febrile seizure, otitis media; FTT + gastro + ARF peer sheets.
    "ecg_approach": {"past": 6, "disciplines": ["medicine", "acute_health"], "domains": ["problem_formation"]},
    # SVT, VT, complete HB ×2, unstable AF ×2, PAF with RBBB, interpret ECG 2022; AF/hyperK peer sheets.
    "physicalexam_abdominal": {"past": 6, "disciplines": ["surgery", "medicine"], "domains": ["examination"]},
    # Acute abdo, full abdo → cholecystitis, diverticulitis ×2, SBO, perforation, UC.
    "athletics": {"past": 6, "disciplines": ["primary_care", "medicine", "generic_skills"],
                  "domains": ["management", "communication"]},
    # Warfarin, metformin ×2, post-MI drugs, MMR, COVID vaccine, starting HTN meds (unfilled
    # skeleton for now — not drillable until its items are written).
    "physicalexam_cardiovascular": {"past": 5, "disciplines": ["medicine"], "domains": ["examination"]},
    # Cardiac murmur ×3, cardiac exam 2017; infective endocarditis peer sheet.
    "physicalexam_mse": {"past": 5, "disciplines": ["mental_health"], "domains": ["examination", "problem_formation"]},
    # Psychosis MSE, schizophreniform MSE, mania, schizophrenia 2024, PTSD.
    "sigecaps": {"past": 5, "disciplines": ["mental_health", "primary_care", "womens_health"], "domains": ["history_taking"]},
    # Depression 2024, post-natal depression, vague depression, suicidal ×2.
    "physicalexam_hand_msk_screen": {"past": 5, "disciplines": ["primary_care", "medicine", "surgery"], "domains": ["examination"]},
    # Carpal tunnel, psoriatic arthritis, gout ×2; De Quervain's + boxer's fracture peer sheets.
    "cxr_approach": {"past": 4, "disciplines": ["medicine", "childs_health", "acute_health"], "domains": ["problem_formation"]},
    # CXR 2014, 2017, pneumonia CXR, pleural effusion.
    "spikes": {"past": 4, "disciplines": ["generic_skills", "primary_care", "womens_health"], "domains": ["communication"]},
    # Bad news: chlamydia ×2, bowel cancer; palliative care 2025.
    "physicalexam_vertebral_column_hip": {"past": 4, "disciplines": ["primary_care", "surgery"], "domains": ["examination"]},
    # Hip exam ×2, hip OA 2025, lower back strain 2024.
    "asthma_ladder": {"past": 3, "disciplines": ["medicine", "primary_care", "childs_health", "acute_health"],
                      "domains": ["management"]},
    # Asthma action plan ×2; asthma exacerbation peer sheet.
    "physicalexam_respiratory": {"past": 3, "disciplines": ["medicine", "childs_health"], "domains": ["examination"]},
    # Paeds resp exam, pleural effusion; pneumonia/IECOPD peer sheet.
    "physicalexam_pelvic_cervix_screening": {"past": 3, "disciplines": ["womens_health", "primary_care"],
                                             "domains": ["examination"]},
    # PID cervical swab, STI 2024, well-woman 45 y/o; obstetric exam peer sheet.
    "headsss": {"past": 2, "disciplines": ["childs_health", "mental_health", "primary_care"],
                "domains": ["history_taking", "communication"]},
    # 18 y/o F, adolescent BPD screen.
    "physicalexam_cranial_nerves": {"past": 2, "disciplines": ["medicine", "acute_health"], "domains": ["examination"]},
    # Papilloedema 2025, ophthalmic exam for driving.
    "physicalexam_diabetic_foot": {"past": 2, "disciplines": ["medicine", "primary_care"], "domains": ["examination"]},
    # Diabetic neuropathy ×2.
    "physicalexam_lower_limb_neurological": {"past": 2, "disciplines": ["medicine", "primary_care", "acute_health"],
                                             "domains": ["examination"]},
    # LL neuro + cauda equina, back strain.
    "physicalexam_upper_limb_neuro": {"past": 2, "disciplines": ["medicine", "primary_care"], "domains": ["examination"]},
    # Upper limb neuro 2016, carpal tunnel.
    "physicalexam_thyroid": {"past": 2, "disciplines": ["medicine"], "domains": ["examination"]},
    # Neck exam 2014, hypothyroidism 2020.
    "physicalexam_knee_ankle": {"past": 1, "disciplines": ["primary_care", "surgery"], "domains": ["examination"]},
    # Gout.
    "physicalexam_shoulder_elbow": {"past": 0, "disciplines": ["primary_care"], "domains": ["examination"]},
    # Never set.
}

PAST_CAP = 6
UNKNOWN_WEAKNESS = 0.4  # a domain with no peer-feedback or session data yet

# Multiplier per depth below the root (root and its main sections are both 1.0).
DEPTH_FACTOR = {0: 1.0, 1: 1.0, 2: 0.7}
DEEP_FACTOR = 0.5


def checklist_relevance(checklist_id: str, weakness: dict[str, float]) -> float:
    """~0.35 (never set, one discipline, a strong domain) to ~3 (set every year, every room, a
    weak domain)."""
    tags = CHECKLIST_TAGS.get(checklist_id)
    if tags is None:
        return 1.0
    past = min(tags["past"], PAST_CAP) / PAST_CAP
    breadth = len(set(tags["disciplines"])) / len(DISCIPLINE_POOL)
    domains = [d for d in tags["domains"] if d in EXAM_DOMAIN_POOL]
    weak = (sum(weakness.get(d, UNKNOWN_WEAKNESS) for d in domains) / len(domains)) if domains else UNKNOWN_WEAKNESS
    return (0.5 + 1.5 * past) * (0.75 + 0.5 * breadth) * (0.6 + weak)


def unit_relevance(units: list[dict], weakness: dict[str, float]) -> dict[str, float]:
    """{unit_id: multiplier}. Station extras stay neutral — they're already a separate track
    with its own mix share, and their priority comes from the station misses they were built on.
    Grilling cards carry their own yield (app/grilling.py)."""
    from app.grilling import relevance as grill_relevance
    by_checklist: dict[str, float] = {}
    out = {}
    for u in units:
        if u.get("source") == "extra":
            out[u["unit_id"]] = 1.0
            continue
        if u.get("source") in ("frame", "emerg"):
            out[u["unit_id"]] = 1.5  # high-yield frameworks / emergencies: weighted to reach you early
            continue
        if u.get("source") in ("grill", "rapid", "cond", "abx", "img"):
            out[u["unit_id"]] = grill_relevance(u)
            continue
        cid = u["checklist_id"]
        if cid not in by_checklist:
            by_checklist[cid] = checklist_relevance(cid, weakness)
        depth = len(u.get("path") or [])
        out[u["unit_id"]] = by_checklist[cid] * DEPTH_FACTOR.get(depth, DEEP_FACTOR)
    return out
