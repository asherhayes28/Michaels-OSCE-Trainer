"""
💊 Antibiotics tab: scenario-based antibiotic choice, Australian guidance.

Two kinds of card live here:
  - the scenario bank (antibiotics/<group>.json, pipeline/build_antibiotics.py): "a 70-year-old
    with moderate-severity CAP: empirical antibiotics?" — drug(s) marked, then each one's dose.
  - every existing card whose answer IS an antibiotic choice (Rx, grilling, Conditions
    management), found by `is_abx_unit`. Rx and grilling cards move here (they're left out of
    their own tabs); a Conditions management card also stays in its condition's set of four.
"""
import re

ABX_DRUGS = (
    r"amoxi?cillin|amoxycillin|clavulan\w*|augmentin|benzathine|benzylpenicillin|phenoxymethylpenicillin|"
    r"penicillin|flucloxacillin|dicloxacillin|ampicillin|piperacillin|tazobactam|cefalexin|cephalexin|"
    r"cefazolin|ceftriaxone|cefotaxime|ceftazidime|cefepime|cefuroxime|cefaclor|cephalosporin|meropenem|"
    r"imipenem|ertapenem|carbapenem|gentamicin|amikacin|tobramycin|aminoglycoside|vancomycin|teicoplanin|"
    r"linezolid|daptomycin|doxycycline|minocycline|azithromycin|clarithromycin|erythromycin|roxithromycin|"
    r"macrolide|clindamycin|lincomycin|metronidazole|tinidazole|trimethoprim|sulfamethoxazole|"
    r"co-?trimoxazole|nitrofurantoin|fosfomycin|ciprofloxacin|norfloxacin|moxifloxacin|levofloxacin|"
    r"rifampicin|isoniazid|pyrazinamide|ethambutol|fidaxomicin|chloramphenicol|mupirocin|fusidic"
)
ABX_RE = re.compile(rf"\b(?:{ABX_DRUGS})\b", re.I)
ASKS_ABX_RE = re.compile(r"\bantibiotic|\bantimicrobial|\bprophyla", re.I)


def _names_abx(item: dict) -> bool:
    text = " ".join([item.get("short", ""), *(a.get("name", "") for a in item.get("alternatives") or [])])
    return bool(ABX_RE.search(text))


def is_abx_unit(unit: dict) -> bool:
    """A bank card whose answer is an antibiotic choice (or, for a reverse card, an antibiotic's
    uses). Interaction/counselling cards that merely mention one, and management cards where an
    antibiotic is one step among many, stay where they are."""
    if unit.get("source") == "abx":
        return True
    if unit.get("source") not in ("rapid", "grill", "cond") or unit.get("format") == "athletics":
        return False
    if unit.get("source") == "cond" and unit.get("format") != "mx":
        return False
    if unit.get("format") == "reverse":
        return bool(ABX_RE.search(unit.get("cluster", "")))
    answers = [it for it in unit["items"] if it.get("dose_of") is None]
    n = sum(_names_abx(it) for it in answers)
    if not n:
        return False
    return 2 * n >= len(answers) or bool(ASKS_ABX_RE.search(unit["questions"][0]))
