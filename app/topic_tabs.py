"""
👶 Paediatrics and 🤰 Women's health tabs: every existing card about children's or women's health,
whatever its style (checklist mnemonic, full exam, grilling, Rx, antibiotics, Conditions,
emergencies, frameworks, station extras), plus the image cards (app/image_cards.py).

A card isn't copied: it's the same card (same id, history and spaced-repetition schedule) shown in
its own tab AND here, so doing it in either tab counts for both.

A card belongs here if its topic group is the tab's group, or its question/title says so (a child's
age, pregnancy, a gynae condition, a classic paediatric condition).
"""
import re

PAEDS_GROUP = "Paediatrics & adolescents"
WOMENS_GROUP = "Women's health"

_PAEDS_RE = re.compile(
    r"\b(?:child|children|childhood|infant|infants|baby|babies|neonat\w*|newborn|toddler|paediatric\w*|"
    r"pediatric\w*|preschool\w*|school-?aged?|adolescen\w*|teenager|boy|girl|"
    r"\d+[- ](?:month|week|day)s?[- ]old|bronchiolitis|croup|kawasaki|intussusception|pyloric stenosis|"
    r"febrile (?:convulsion|seizure)|necrotising enterocolitis|developmental dysplasia|perthes|"
    r"slipped (?:upper|capital) femoral|osgood|hand,? foot and mouth|slapped cheek|erythema infectiosum|"
    r"roseola|nappy|infantile colic|faltering growth|failure to thrive|milestone\w*|enuresis|bedwetting|"
    r"immunisation schedule|cystic fibrosis|BINDS|HEADSSS|PDFBINDS)\b", re.I)
_AGE_RE = re.compile(r"\b(\d{1,2})[- ](?:year|yr)s?[- ]old\b", re.I)
_WOMENS_RE = re.compile(
    r"\b(?:pregnan\w*|gestation\w*|antenatal|antepartum|postnatal|postpartum|peripartum|obstetric\w*|"
    r"trimester|labour|miscarriage|ectopic|pre-?eclampsia|eclampsia|placenta\w*|breast-?feed\w*|"
    r"lactation\w*|mastitis|menstrua\w*|menorrhagia|amenorrh\w*|dysmenorrh\w*|menopaus\w*|"
    r"perimenopaus\w*|contracepti\w*|IUD|OCP|PCOS|polycystic ovar\w*|endometri\w*|fibroids?|ovar(?:y|ies|ian)|"
    r"cervix|cervical (?:screening|cancer|malignancy|ectropion|smear)|uter(?:us|ine)|vagin\w*|vulv\w*|"
    r"gyna?ec\w*|pelvic inflammatory|breast|hysterectomy|(?:sub)?fertility|bartholin|vaginosis|thrush|"
    r"hyperemesis|SMOCC)\b", re.I)


# Mentions that aren't about the tab's population: "non-pregnant adult", "adults and adolescents".
_NOT_THIS_RE = re.compile(r"\b(?:non-?|not |never |no )pregnan\w*|\badults?\s*(?:and|&|/)\s*adolescents?\b", re.I)


def _text(unit: dict) -> str:
    text = " ".join([unit.get("title", ""), unit.get("cluster") or "", unit.get("checklist_name", ""),
                     *(unit.get("questions") or [])[:1]])
    return _NOT_THIS_RE.sub(" ", text)


def is_paeds(unit: dict) -> bool:
    if unit.get("group") == PAEDS_GROUP or unit.get("tab") == "peds":
        return True
    text = _text(unit)
    if _PAEDS_RE.search(text):
        return True
    return any(int(m.group(1)) < 16 for m in _AGE_RE.finditer(text))


def is_womens(unit: dict) -> bool:
    if unit.get("group") == WOMENS_GROUP or unit.get("tab") == "wh":
        return True
    return bool(_WOMENS_RE.search(_text(unit)))


TABS = {"peds": is_paeds, "wh": is_womens}
