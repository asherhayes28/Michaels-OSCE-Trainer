"""
🧭 Frameworks: complex, staged management frameworks for Australian OSCE stations.

Three kinds of drill, all served as the "frame" source (unit ids "f:"):

  staged cards  frameworks/<group>.json, researched and source-checked by
                pipeline/build_frameworks.py: components → cut-offs/categories → management.
  worked cases  a patient generated fresh each time; YOU work out the score, category and next
                step. The answer is computed here by a calculator, never written by a model, so it
                is arithmetically right by construction. A case's unit id carries its seed
                ("f:case-curb65@1234") so marking regenerates the same patient; attempts are
                recorded against the base id, so spaced repetition sees one card per framework.
  door stems    read a stem, name the frameworks to jot (DOOR_STEMS below).

Calculator thresholds follow the published scores, cross-checked against the sources the
frameworks build cited (frameworks/_frameworks.json).
"""
import json
import random

from app.config import BASE_DIR
from app.grilling import build_grill_units

FRAME_DIR = BASE_DIR / "frameworks"
CASE_PREFIX = "f:case-"


def _item(short, detail="", accept=()):
    return {"short": short, "detail": detail, "full": short + (f" — {detail}" if detail else ""),
            "letter": "", "sub": [], "accept": list(accept)}


def _sex_word(sex):
    return "man" if sex == "M" else "woman"


# ---- Calculators: each returns (vignette, question, items, explanation) for a random patient ----

def case_curb65(rng):
    age = rng.choice([45, 58, 66, 72, 81])
    sex = rng.choice("MF")
    confused = rng.random() < 0.4
    urea = rng.choice([4.8, 6.5, 7.6, 9.8, 12.4])
    rr = rng.choice([18, 24, 30, 34])
    sbp, dbp = rng.choice([(128, 76), (104, 58), (86, 50), (118, 64)])
    crit = []
    if confused: crit.append("Confusion")
    if urea > 7: crit.append(f"Urea {urea} >7")
    if rr >= 30: crit.append(f"RR {rr} ≥30")
    if sbp < 90 or dbp <= 60: crit.append(f"BP {sbp}/{dbp} (SBP <90 or DBP ≤60)")
    if age >= 65: crit.append(f"Age {age} ≥65")
    n = len(crit)
    band = "Low severity — consider home treatment" if n <= 1 else (
        "Moderate severity — consider hospital (short stay/admission)" if n == 2 else
        "High severity — admit; if 4–5, consider ICU")
    v = (f"A {age}-year-old {_sex_word(sex)} with 3 days of productive cough and fever; CXR shows consolidation. "
         f"{'New confusion. ' if confused else 'Alert and orientated. '}RR {rr}, BP {sbp}/{dbp}. Urea {urea} mmol/L.")
    items = [_item(f"CURB-65 score {n}", "Counts: " + (", ".join(crit) if crit else "none"), [f"CURB {n}", f"score of {n}"]),
             _item(band.split(" — ")[0], band, [band.split(" — ")[1]])]
    return v, "Work out the CURB-65 score and say what it means for severity and site of care.", items, \
        "CURB-65: Confusion, Urea >7, RR ≥30, SBP <90 or DBP ≤60, age ≥65 — 0–1 low, 2 moderate, 3–5 high."


def case_smartcop(rng):
    age = rng.choice([38, 47, 59, 74])
    sbp = rng.choice([128, 96, 84])
    multilobar = rng.random() < 0.4
    alb = rng.choice([39, 33, 28])
    rr = rng.choice([20, 26, 31])
    hr = rng.choice([92, 118, 130])
    confused = rng.random() < 0.3
    spo2 = rng.choice([97, 93, 90, 88])
    ph = rng.choice([7.41, 7.36, 7.31])
    old = age > 50
    pts, why = 0, []
    if sbp < 90: pts += 2; why.append("SBP <90 (2)")
    if multilobar: pts += 1; why.append("Multilobar (1)")
    if alb < 35: pts += 1; why.append("Albumin <35 (1)")
    if (rr >= 30) if old else (rr >= 25): pts += 1; why.append(f"RR ≥{30 if old else 25} for age (1)")
    if hr >= 125: pts += 1; why.append("HR ≥125 (1)")
    if confused: pts += 1; why.append("Confusion (1)")
    if (spo2 <= 90) if old else (spo2 <= 93): pts += 2; why.append(f"SpO2 ≤{90 if old else 93}% for age (2)")
    if ph < 7.35: pts += 2; why.append("pH <7.35 (2)")
    risk = ("Low risk of needing IRVS" if pts <= 2 else "Moderate risk (about 1 in 8)" if pts <= 4
            else "High risk (about 1 in 3)" if pts <= 6 else "Very high risk (about 2 in 3)")
    v = (f"A {age}-year-old with community-acquired pneumonia: BP {sbp} systolic, HR {hr}, RR {rr}, SpO2 {spo2}% on air, "
         f"{'new confusion' if confused else 'alert'}. CXR: {'multilobar' if multilobar else 'single-lobe'} consolidation. "
         f"Albumin {alb} g/L, arterial pH {ph}.")
    items = [_item(f"SMART-COP score {pts}", "Points: " + (", ".join(why) if why else "none"), [f"SMART COP {pts}", f"{pts} points"]),
             _item(risk, "≥3 points identifies most patients who will need intensive respiratory or vasopressor support (IRVS).",
                   ["needs ICU review" if pts >= 3 else "unlikely to need ICU"])]
    return v, "Work out the SMART-COP score and the risk of needing intensive respiratory or vasopressor support.", items, \
        "SMART-COP: SBP<90 (2), Multilobar, Albumin<35, RR (age-adjusted), Tachycardia ≥125, Confusion, Oxygen (age-adjusted, 2), pH<7.35 (2)."


def case_cha2ds2va(rng):
    age = rng.choice([58, 68, 72, 79, 84])
    chf = rng.random() < 0.3; htn = rng.random() < 0.6; dm = rng.random() < 0.35
    stroke = rng.random() < 0.2; vasc = rng.random() < 0.3
    pts, why = 0, []
    if chf: pts += 1; why.append("CHF (1)")
    if htn: pts += 1; why.append("Hypertension (1)")
    if age >= 75: pts += 2; why.append("Age ≥75 (2)")
    elif age >= 65: pts += 1; why.append("Age 65–74 (1)")
    if dm: pts += 1; why.append("Diabetes (1)")
    if stroke: pts += 2; why.append("Prior stroke/TIA (2)")
    if vasc: pts += 1; why.append("Vascular disease (1)")
    hx = [x for x, on in [("heart failure", chf), ("hypertension", htn), ("type 2 diabetes", dm),
                          ("a TIA two years ago", stroke), ("a previous myocardial infarction", vasc)] if on]
    action = ("Recommend oral anticoagulation (DOAC preferred)" if pts >= 2 else
              "Consider oral anticoagulation" if pts == 1 else "Anticoagulation not indicated for stroke prevention")
    v = (f"A {age}-year-old {_sex_word(rng.choice('MF'))} with non-valvular AF. History: "
         f"{', '.join(hx) if hx else 'nil significant'}.")
    items = [_item(f"CHA2DS2-VA score {pts}", "Points: " + (", ".join(why) if why else "none"), [f"CHADS-VA {pts}", f"score of {pts}"]),
             _item(action.split(" (")[0], action, ["anticoagulate" if pts >= 2 else "discuss anticoagulation" if pts == 1 else "no anticoagulation"])]
    return v, "Work out the CHA2DS2-VA score and what it means for anticoagulation.", items, \
        "CHA2DS2-VA (no sex criterion): ≥2 recommend OAC, 1 consider; DOAC over warfarin unless mechanical valve or moderate–severe mitral stenosis."


def case_wells_pe(rng):
    feats = {
        "Clinical signs of DVT": (rng.random() < 0.3, 3.0, "calf swelling and tenderness"),
        "PE most likely diagnosis": (rng.random() < 0.5, 3.0, "no better alternative diagnosis"),
        "HR >100": (rng.random() < 0.5, 1.5, "HR 112"),
        "Immobilisation/surgery in 4 weeks": (rng.random() < 0.3, 1.5, "knee replacement 2 weeks ago"),
        "Previous DVT/PE": (rng.random() < 0.2, 1.5, "a previous DVT"),
        "Haemoptysis": (rng.random() < 0.2, 1.0, "haemoptysis"),
        "Active malignancy": (rng.random() < 0.2, 1.0, "active bowel cancer"),
    }
    pts = sum(p for on, p, _ in feats.values() if on)
    present = [desc for on, _, desc in feats.values() if on]
    likely = pts > 4
    v = (f"A {rng.choice([34, 52, 67])}-year-old with sudden pleuritic chest pain and breathlessness. "
         f"Findings: {', '.join(present) if present else 'HR 88, no leg signs, another diagnosis is as likely'}.")
    pts_s = f"{pts:g}"
    items = [_item(f"Wells score {pts_s}", "Points: " + ", ".join(f"{k} ({p:g})" for k, (on, p, _) in feats.items() if on) if present else "none",
                   [f"Wells {pts_s}", f"{pts_s} points"]),
             _item("PE likely — CTPA" if likely else "PE unlikely — D-dimer",
                   "Wells >4: PE likely → CTPA (V/Q if contrast contraindicated)." if likely else
                   "Wells ≤4: D-dimer (age-adjusted if >50); CTPA only if positive. PERC first if pre-test probability is low.",
                   ["CTPA" if likely else "D-dimer first"])]
    return v, "Work out the Wells score for PE and the next investigation.", items, \
        "Wells PE: DVT signs 3, PE most likely 3, HR>100 1.5, immobilisation/surgery 1.5, prior VTE 1.5, haemoptysis 1, malignancy 1; >4 likely."


def case_gbs(rng):
    sex = rng.choice("MF")
    urea = rng.choice([5.2, 7.1, 9.0, 14.6, 27.0])
    hb = rng.choice([138, 125, 112, 92])
    sbp = rng.choice([128, 104, 94, 86])
    hr = rng.choice([86, 108])
    melaena = rng.random() < 0.5; syncope = rng.random() < 0.3
    liver = rng.random() < 0.2; hf = rng.random() < 0.2
    pts, why = 0, []
    u = 6 if urea >= 25 else 4 if urea >= 10 else 3 if urea >= 8 else 2 if urea >= 6.5 else 0
    if u: pts += u; why.append(f"Urea {urea} ({u})")
    if sex == "M":
        h = 6 if hb < 100 else 3 if hb < 120 else 1 if hb < 130 else 0
    else:
        h = 6 if hb < 100 else 1 if hb < 120 else 0
    if h: pts += h; why.append(f"Hb {hb} ({h})")
    b = 3 if sbp < 90 else 2 if sbp < 100 else 1 if sbp < 110 else 0
    if b: pts += b; why.append(f"SBP {sbp} ({b})")
    for on, p, label in [(hr >= 100, 1, f"HR {hr} ≥100"), (melaena, 1, "Melaena"), (syncope, 2, "Syncope"),
                         (liver, 2, "Hepatic disease"), (hf, 2, "Cardiac failure")]:
        if on: pts += p; why.append(f"{label} ({p})")
    v = (f"A {rng.choice([42, 61, 77])}-year-old {_sex_word(sex)} with haematemesis"
         f"{' and melaena' if melaena else ''}{', and fainted at home' if syncope else ''}. HR {hr}, BP {sbp} systolic. "
         f"Hb {hb} g/L, urea {urea} mmol/L.{' Known cirrhosis.' if liver else ''}{' Known heart failure.' if hf else ''}")
    low = pts == 0  # NSW ACI: GBS 0 = low risk, suitable for discharge (ACG accepts ≤1)
    items = [_item(f"Glasgow-Blatchford score {pts}", "Points: " + (", ".join(why) if why else "none"), [f"Blatchford {pts}", f"GBS {pts}"]),
             _item("Low risk — consider outpatient management" if low else "Not low risk — admit for endoscopy",
                   "GBS 0: low risk, suitable for discharge/outpatient management (NSW ACI; some guidelines accept ≤1)." if low else
                   "GBS ≥1: admit (NSW ACI), resuscitate, endoscopy within 24 h (sooner if unstable); >7 likely needs intervention.",
                   ["outpatient" if low else "admit"])]
    return v, "Work out the Glasgow-Blatchford score and whether the patient can be managed as an outpatient.", items, \
        "Glasgow-Blatchford: urea, Hb (sex-specific), SBP, HR ≥100, melaena, syncope, hepatic disease, cardiac failure; 0 = low risk (NSW ACI)."


def case_gold(rng):
    cat = rng.choice([6, 9, 14, 22])
    mmrc = rng.choice([0, 1, 2, 3])
    mod_ex = rng.choice([0, 1, 2])
    hosp = rng.random() < 0.3
    fev1 = rng.choice([84, 62, 41, 26])
    eos = rng.choice([150, 320])
    grade = 1 if fev1 >= 80 else 2 if fev1 >= 50 else 3 if fev1 >= 30 else 4
    # GOLD 2026: "Group E has been modified to include individuals with one moderate exacerbation in the
    # previous year" (previously ≥2 moderate, or ≥1 leading to admission).
    group = "E" if (mod_ex >= 1 or hosp) else ("B" if (cat >= 10 or mmrc >= 2) else "A")
    rx = {"A": "A bronchodilator", "B": "LABA + LAMA",
          "E": "LABA + LAMA" + (" + ICS (eosinophils ≥300)" if eos >= 300 else "")}[group]
    v = (f"A 66-year-old ex-smoker with COPD (post-bronchodilator FEV1/FVC 0.58, FEV1 {fev1}% predicted). CAT score {cat}, "
         f"mMRC {mmrc}. In the last year: {mod_ex} exacerbation{'s' if mod_ex != 1 else ''} treated with prednisolone"
         f"{', and one hospital admission for an exacerbation' if hosp else ', no admissions'}. Blood eosinophils {eos} cells/µL.")
    items = [_item(f"GOLD grade {grade}", "FEV1 ≥80% GOLD 1; 50–79% GOLD 2; 30–49% GOLD 3; <30% GOLD 4.", [f"GOLD {grade}"]),
             _item(f"GOLD group {group}", "GOLD 2026 — E: ≥1 moderate exacerbation or any leading to admission in the past year; otherwise B if CAT ≥10 or mMRC ≥2, else A.", [f"group {group}"]),
             _item(rx, "Initial pharmacological therapy for the group.", [])]
    return v, "Give this patient's GOLD spirometric grade, GOLD (ABE) group, and initial pharmacological therapy.", items, \
        "GOLD 2026 ABE: exacerbation history decides E first (now even ONE moderate exacerbation); then symptoms (CAT ≥10 or mMRC ≥2) separate B from A."


def case_kdigo(rng):
    base = rng.choice([70, 90, 110])
    mult = rng.choice([1.6, 2.4, 3.2])
    cr = int(base * mult)
    uo = rng.choice(["0.6 mL/kg/h", "0.4 mL/kg/h for 8 hours", "0.4 mL/kg/h for 14 hours", "0.2 mL/kg/h for 26 hours"])
    s_cr = 3 if (mult >= 3 or cr >= 354) else 2 if mult >= 2 else 1
    s_uo = {"0.6 mL/kg/h": 0, "0.4 mL/kg/h for 8 hours": 1, "0.4 mL/kg/h for 14 hours": 2, "0.2 mL/kg/h for 26 hours": 3}[uo]
    stage = max(s_cr, s_uo)
    v = (f"A 74-year-old after 4 days of vomiting and diarrhoea. Baseline creatinine {base} µmol/L, now {cr} µmol/L. "
         f"Urine output {uo}.")
    items = [_item(f"KDIGO AKI stage {stage}",
                   f"Creatinine {mult:g}× baseline → stage {s_cr}; urine output → stage {s_uo or 'none'}; the higher stage counts.",
                   [f"stage {stage}"])]
    return v, "Stage this AKI using KDIGO criteria.", items, \
        "KDIGO: 1.5–1.9× (or +26.5 µmol/L in 48 h) stage 1; 2.0–2.9× stage 2; ≥3× or ≥354 µmol/L or RRT stage 3; urine output criteria in parallel."


def case_ckd(rng):
    egfr = rng.choice([95, 72, 52, 38, 22, 12])
    acr = rng.choice([1.5, 12.0, 45.0])
    g = ("G1" if egfr >= 90 else "G2" if egfr >= 60 else "G3a" if egfr >= 45 else "G3b" if egfr >= 30
         else "G4" if egfr >= 15 else "G5")
    a = "A1" if acr < 3 else "A2" if acr <= 30 else "A3"
    v = f"Two results 3 months apart in a 62-year-old with diabetes: eGFR {egfr} mL/min/1.73m², urine ACR {acr} mg/mmol."
    items = [_item(f"CKD stage {g}", "G1 ≥90, G2 60–89, G3a 45–59, G3b 30–44, G4 15–29, G5 <15.", [g]),
             _item(f"Albuminuria {a}", "A1 <3, A2 3–30, A3 >30 mg/mmol (KDIGO).", [a])]
    return v, "Classify this patient's CKD by eGFR (G stage) and albuminuria (A stage).", items, \
        "CKD needs abnormal kidney function or damage for ≥3 months; stage = G + A (e.g. G3a A2)."


def case_4at(rng):
    alert = rng.choice(["normal", "mildly sleepy for under 10 seconds after waking, then normal", "clearly abnormal (drowsy, hard to rouse)"])
    amt_errors = rng.choice([0, 1, 2, 3])
    months = rng.choice(["recites 8 months correctly", "gets to 4 months, then stops", "unable to start (unwell, drowsy)"])
    acute = rng.random() < 0.5
    a = 4 if alert.startswith("clearly") else 0
    m = 0 if amt_errors == 0 else 1 if amt_errors == 1 else 2
    t = 0 if months.startswith("recites") else 1 if months.startswith("gets") else 2
    c = 4 if acute else 0
    total = a + m + t + c
    band = ("Possible delirium ± cognitive impairment" if total >= 4 else
            "Possible cognitive impairment" if total >= 1 else "Delirium or severe cognitive impairment unlikely")
    v = (f"An 84-year-old woman, day 2 after a hip fracture repair. Alertness: {alert}. AMT4 (age, date of birth, place, "
         f"current year): {amt_errors} mistake{'s' if amt_errors != 1 else ''}. Months of the year backwards: {months}. "
         f"Her daughter says she {'has been muddled since yesterday, worse at night' if acute else 'is her usual self'}.")
    items = [_item(f"4AT score {total}", f"Alertness {a}, AMT4 {m}, attention {t}, acute change/fluctuation {c}.", [f"4AT {total}", f"score of {total}"]),
             _item(band, "≥4 possible delirium (± cognitive impairment); 1–3 possible cognitive impairment; 0 delirium or severe cognitive impairment unlikely.",
                   ["delirium likely" if total >= 4 else "possible cognitive impairment" if total else "delirium unlikely"])]
    return v, "Work out her 4AT score and what it suggests.", items, \
        "4AT: Alertness (normal 0, clearly abnormal 4), AMT4 (0/1/2 for 0/1/≥2 mistakes), Attention — months backwards (≥7 right 0, <7 or refuses 1, untestable 2), Acute change or fluctuating course (4); ≥4 = possible delirium."


CASES = {
    "curb65": ("Community-acquired pneumonia: CURB-65, SMART-COP and treatment", "Cardiorespiratory", case_curb65, "CURB-65 worked case"),
    "smartcop": ("Community-acquired pneumonia: CURB-65, SMART-COP and treatment", "Cardiorespiratory", case_smartcop, "SMART-COP worked case"),
    "cha2ds2va": ("Atrial fibrillation: CHA2DS2-VA and management", "Cardiorespiratory", case_cha2ds2va, "CHA2DS2-VA worked case"),
    "wells-pe": ("Suspected PE and DVT: Wells, PERC and D-dimer", "Cardiorespiratory", case_wells_pe, "Wells (PE) worked case"),
    "gbs": ("Upper GI bleed: Glasgow-Blatchford and management", "Abdominal & endocrine", case_gbs, "Glasgow-Blatchford worked case"),
    "gold": ("COPD: CAT, mMRC, GOLD ABE and COPD-X management", "Cardiorespiratory", case_gold, "GOLD ABE worked case"),
    "kdigo": ("Kidney: KDIGO AKI staging and CKD staging/management", "Medicine", case_kdigo, "KDIGO AKI worked case"),
    "ckd": ("Kidney: KDIGO AKI staging and CKD staging/management", "Medicine", case_ckd, "CKD staging worked case"),
    "4at": ("Delirium: 4AT screening and management", "Medicine", case_4at, "4AT worked case"),
}


def _case_unit(key: str, seed: int | None) -> dict:
    cluster, group, fn, label = CASES[key]
    base = {
        "unit_id": CASE_PREFIX + key, "checklist_id": f"frame:{key}", "checklist_name": cluster,
        "checklist_type": "frame", "group": group, "path": [], "is_root": False, "acronym": None,
        "source": "frame", "format": "case", "cluster": cluster, "kind": "condition", "yield": "high",
        "provenance": "calculator", "reviewed": True, "sources": [], "title": f"{cluster} — {label}",
        "questions": [f"{label}: a new patient each time."], "items": [_item(label)], "explanation": "",
    }
    if seed is None:
        return base
    vignette, ask, items, expl = fn(random.Random(seed))
    for it in items:
        it["letter"] = "#"
    return {**base, "unit_id": f"{CASE_PREFIX}{key}@{seed}", "questions": [f"{vignette}\n\n{ask}"],
            "items": items, "explanation": expl}


def case_units() -> list[dict]:
    """The stable, schedulable case units (no patient yet — that's drawn when served)."""
    return [_case_unit(k, None) for k in CASES]


def case_with_seed(unit_id: str) -> dict | None:
    key, _, seed = unit_id[len(CASE_PREFIX):].partition("@")
    if key not in CASES:
        return None
    return _case_unit(key, int(seed) if seed.isdigit() else random.randrange(1, 10**6))


# ---- Door stems: which frameworks do you jot? ----

DOOR_STEMS = [
    ("cap", "A 71-year-old man, 3 days of productive cough and fever, new confusion, RR 28. You're asked to assess and manage.",
     [("CURB-65", ["CURB 65"]), ("SMART-COP", ["SMART COP"]), ("Sepsis screen", ["sepsis pathway", "sepsis criteria"])]),
    ("pe", "A 54-year-old woman with sudden pleuritic chest pain and breathlessness, 3 days after a long-haul flight. HR 108.",
     [("Wells score for PE", ["Wells"]), ("PERC rule", ["PERC"]), ("D-dimer / CTPA pathway", ["D-dimer", "CTPA"])]),
    ("af", "A 76-year-old man with palpitations; his pulse is irregularly irregular. Assess and discuss management.",
     [("CHA2DS2-VA", ["CHADS-VA", "stroke risk score"]), ("Bleeding risk assessment", ["bleeding risk", "HAS-BLED"]),
      ("Rate vs rhythm control", ["rate control", "rhythm control"])]),
    ("copd", "A 64-year-old woman, 40 pack-years, with increasing breathlessness and two courses of prednisolone this year.",
     [("CAT score", ["COPD assessment test", "CAT"]), ("mMRC dyspnoea scale", ["mMRC"]), ("GOLD ABE group", ["GOLD group", "ABE"]),
      ("Spirometry / GOLD grade", ["spirometry", "FEV1 grade"])]),
    ("asthma", "A 23-year-old with asthma who uses her reliever most days and wakes at night coughing. Review her asthma.",
     [("Asthma symptom control assessment", ["asthma control", "symptom control"]), ("Stepped treatment (Australian Asthma Handbook)", ["step up", "stepped treatment"]),
      ("Written asthma action plan", ["action plan"])]),
    ("ugib", "A 58-year-old man with haematemesis and black stools; HR 115, BP 102/64.",
     [("Glasgow-Blatchford score", ["Blatchford", "GBS"]), ("Resuscitation / transfusion threshold", ["resuscitation", "transfusion"]),
      ("Endoscopy timing and PPI", ["endoscopy", "PPI"])]),
    ("anaphylaxis", "A 30-year-old stung by a bee: lip swelling, wheeze and BP 82/50.",
     [("ASCIA anaphylaxis criteria", ["anaphylaxis criteria", "ASCIA"]), ("IM adrenaline dosing", ["adrenaline", "epinephrine"]),
      ("ASCIA action plan on discharge", ["action plan", "autoinjector"])]),
    ("cvd", "A 52-year-old man, smoker, BP 152/94 at his check-up, asks whether he needs tablets for his heart.",
     [("AusCVDRisk calculator", ["absolute cardiovascular risk", "CVD risk", "AusCVDRisk"]), ("Risk category management", ["risk category", "low intermediate high risk"])]),
    ("sepsis", "A 79-year-old nursing-home resident with a UTI: temperature 38.9, HR 124, BP 88/52, confused.",
     [("Sepsis pathway (SA Health)", ["sepsis pathway", "sepsis bundle"]), ("MET call criteria", ["MER call", "MET call"]), ("Lactate and cultures before antibiotics", ["lactate", "blood cultures"])]),
    ("t2dm", "A 66-year-old man with T2DM on metformin, HbA1c 8.6%, previous MI. Optimise his diabetes.",
     [("T2DM stepwise algorithm", ["diabetes algorithm", "stepwise management"]), ("HbA1c target", ["target HbA1c"]),
      ("SGLT2i / GLP-1 RA for CVD", ["SGLT2", "GLP-1"])]),
    ("hf", "A 72-year-old with ankle swelling and orthopnoea; echo shows LVEF 30%.",
     [("NYHA class", ["NYHA"]), ("HFrEF four pillars", ["four pillars", "GDMT"]), ("Diuretics for congestion", ["furosemide", "diuretic"])]),
    ("delirium", "An 86-year-old man, 2 days after admission with pneumonia, is pulling at his drip and is muddled tonight; he was independent at home.",
     [("4AT", ["4 A T", "delirium screen"]), ("Delirium causes screen (PINCH ME / infection, drugs, retention, constipation)", ["causes of delirium", "PINCH ME", "delirium workup"]),
      ("Non-pharmacological delirium management", ["reorientation", "non-drug measures"])]),
    ("kidney", "An 80-year-old after a week of gastroenteritis; creatinine has risen from 90 to 210 µmol/L.",
     [("KDIGO AKI staging", ["KDIGO", "AKI stage"]), ("AKI initial checklist (fluids, nephrotoxics, obstruction)", ["stop nephrotoxics", "fluid status"]),
      ("Baseline CKD stage", ["CKD stage", "eGFR stage"])]),
]


def door_stem_units() -> list[dict]:
    units = []
    for key, stem, frames in DOOR_STEMS:
        items = [{**_item(name, "", accept), "letter": name[0]} for name, accept in frames]
        units.append({
            "unit_id": f"f:door-{key}", "checklist_id": f"frame:door", "checklist_name": "Door stems",
            "checklist_type": "frame", "group": "Door stems", "path": [], "is_root": False, "acronym": None,
            "source": "frame", "format": "door", "cluster": "Door stems", "kind": "condition", "yield": "high",
            "provenance": "hand", "reviewed": True, "sources": [],
            "title": f"Door stem — {stem[:60]}…", "questions": [f"Door stem: {stem}\n\nWhich frameworks do you jot down before you go in?"],
            "items": items, "explanation": "Jot them on your sheet before knocking — they structure both your questions and your plan.",
        })
    return units


def build_frame_units(include_retired: bool = False) -> list[dict]:
    staged = build_grill_units(FRAME_DIR, prefix="f", source="frame", require_checked=True, include_retired=include_retired)
    for u in staged:
        u["format"] = u.get("format") or "staged"
    return staged + case_units() + door_stem_units()


def find_frame_unit(unit_id: str) -> dict | None:
    if unit_id.startswith(CASE_PREFIX):
        return case_with_seed(unit_id)
    return next((u for u in build_frame_units(include_retired=True) if u["unit_id"] == unit_id), None)


def framework_meta() -> dict:
    p = FRAME_DIR / "_frameworks.json"
    return json.loads(p.read_text()) if p.exists() else {}
