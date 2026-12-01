"""
Builds the image cards for the 👶 Paediatrics and 🤰 Women's health tabs (image_cards/<tab>.json +
drill_images/): a short stem, a must-know clinical image under it (a rash, an X-ray, an ultrasound),
then "most likely diagnosis, and what next?" — diagnosis, key differential, investigation and
first-line management are marked.

Per target finding:
  1. Candidates: images embedded in your own vault notes for it, the curated media/manifest.json,
     and openly licensed Wikimedia Commons search results.
  2. One Claude Opus 5.5 vision call sees every candidate (with its title/caption), checks each
     really shows the finding, has NO text on it (labels, letters, arrows with letters,
     watermarks, scanner overlays), picks the best one (with an optional crop that removes edge
     text), and writes the card from what the chosen image shows.
  3. A second, independent vision pass re-checks every chosen (cropped) image for any text;
     anything with text is dropped.
Images are saved under a hash, so neither the file name nor the URL names the condition. The
credit (Commons titles often name it) is only shown after you answer.

  python -m pipeline.build_image_cards                     # targets not built yet
  python -m pipeline.build_image_cards --only kawasaki,measles --rebuild
"""
import argparse
import base64
import hashlib
import html
import io
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

from PIL import Image

from pipeline.build_grilling import EFFORT, MAX_TOKENS, MODEL, WORKERS, client, vault_index
from pipeline.pipeline_config import REPO_ROOT

logger = logging.getLogger("osce.build_image_cards")

CARD_DIR = REPO_ROOT / "image_cards"
IMAGE_DIR = REPO_ROOT / "drill_images"
VAULT_MEDIA = __import__("app.config", fromlist=["VAULT_MEDIA_DIR"]).VAULT_MEDIA_DIR
MANIFEST = REPO_ROOT / "media" / "manifest.json"
USER_AGENT = "osce-trainer/1.0 (personal medical study tool)"
OPEN_LICENCES = re.compile(r"^(?:CC0|CC BY(?:-SA)? \d|Public domain|PD)", re.I)
COMMONS_PER_QUERY = 4
MAX_CANDIDATES = 7
MODEL_PX = 1024
SAVE_PX = 1200

# (key, tab, the finding, Commons search queries, vault note names, manifest ids)
TARGETS = [
    # 👶 Paediatrics — rashes and skin
    ("kawasaki", "peds", "Kawasaki disease features (strawberry tongue / cracked red lips, non-purulent conjunctival injection, or periungual desquamation)",
     ["Kawasaki disease", "Kawasaki disease lips", "Kawasaki desquamation"], ["Kawasaki Disease"], []),
    ("measles", "peds", "Measles: maculopapular rash or Koplik spots", ["measles rash child", "Koplik spots"], ["Measles"], ["koplik_spots"]),
    ("varicella", "peds", "Chickenpox: crops of vesicles at different stages", ["chickenpox child", "varicella vesicles"], ["Varicella", "Chickenpox"], []),
    ("hfmd", "peds", "Hand, foot and mouth disease: vesicles on palms/soles or mouth", ["hand foot and mouth disease"], ["Hand Foot and Mouth Disease"], []),
    ("fifth", "peds", "Erythema infectiosum (slapped cheek)", ["erythema infectiosum", "fifth disease slapped cheek"], ["Erythema Infectiosum"], []),
    ("scarlet", "peds", "Scarlet fever: sandpaper rash or strawberry tongue", ["scarlet fever rash", "scarlet fever tongue"], ["Scarlet Fever"], []),
    ("impetigo", "peds", "Impetigo: honey-crusted lesions", ["impetigo", "impetigo face child"], ["Impetigo"], []),
    ("meningococcal", "peds", "Meningococcal septicaemia: non-blanching purpuric / petechial rash", ["meningococcal purpura", "purpura fulminans", "meningococcemia rash"], ["Meningococcal Disease", "Neisseria Meningitidis"], []),
    ("hsp", "peds", "IgA vasculitis (Henoch-Schönlein purpura): palpable purpura on legs/buttocks", ["Henoch-Schonlein purpura", "IgA vasculitis purpura legs"], ["Henoch-Schonlein Purpura", "IgA Vasculitis"], []),
    ("eczema", "peds", "Atopic eczema in a child (flexural)", ["atopic dermatitis child", "flexural eczema"], ["Atopic Dermatitis", "Eczema"], []),
    ("eczema-herpeticum", "peds", "Eczema herpeticum: punched-out erosions on eczema", ["eczema herpeticum"], ["Eczema Herpeticum"], []),
    ("molluscum", "peds", "Molluscum contagiosum: umbilicated pearly papules", ["molluscum contagiosum"], ["Molluscum Contagiosum"], []),
    ("nappy-candida", "peds", "Candidal nappy rash with satellite lesions", ["candida diaper rash", "napkin candidiasis"], ["Nappy Rash", "Candidiasis"], []),
    ("tinea-capitis", "peds", "Tinea capitis / kerion", ["tinea capitis", "kerion"], ["Tinea Capitis"], []),
    ("periorbital", "peds", "Periorbital (preseptal) cellulitis in a child", ["periorbital cellulitis", "preseptal cellulitis"], ["Periorbital Cellulitis", "Orbital Cellulitis"], []),
    ("scabies", "peds", "Scabies: burrows / papules on hands or web spaces", ["scabies hand", "scabies burrows"], ["Scabies"], []),
    ("erythema-multiforme", "peds", "Erythema multiforme: target lesions", ["erythema multiforme target lesions"], ["Erythema Multiforme"], []),
    ("haemangioma", "peds", "Infantile haemangioma", ["infantile hemangioma"], ["Infantile Haemangioma", "Haemangioma"], []),
    ("dermal-melanocytosis", "peds", "Congenital dermal melanocytosis (Mongolian blue spot), a bruising mimic", ["congenital dermal melanocytosis", "Mongolian spot"], [], []),
    ("erythema-toxicum", "peds", "Erythema toxicum neonatorum", ["erythema toxicum neonatorum"], [], []),
    ("neonatal-jaundice", "peds", "Neonatal jaundice", ["neonatal jaundice"], ["Neonatal Jaundice"], []),
    # 👶 Paediatrics — eyes, ENT, structural
    ("aom", "peds", "Acute otitis media: bulging red tympanic membrane", ["acute otitis media tympanic membrane"], ["Acute Otitis Media", "Otitis Media"], []),
    ("tonsillitis", "peds", "Exudative tonsillitis", ["exudative tonsillitis", "tonsillitis exudate"], ["Tonsillitis"], []),
    ("leukocoria", "peds", "Leukocoria (white pupillary reflex)", ["leukocoria"], ["Retinoblastoma"], []),
    ("cleft-lip", "peds", "Cleft lip", ["cleft lip infant"], ["Cleft Lip"], []),
    ("talipes", "peds", "Congenital talipes equinovarus (clubfoot)", ["clubfoot infant", "talipes equinovarus"], ["Talipes"], []),
    # 👶 Paediatrics — imaging
    ("croup-xray", "peds", "Croup: steeple sign on AP neck X-ray", ["steeple sign croup"], ["Croup"], []),
    ("intussusception-us", "peds", "Intussusception: target sign on ultrasound", ["intussusception ultrasound", "target sign intussusception"], ["Intussusception"], []),
    ("pyloric-us", "peds", "Hypertrophic pyloric stenosis on ultrasound", ["pyloric stenosis ultrasound"], ["Pyloric Stenosis"], []),
    ("supracondylar", "peds", "Supracondylar humeral fracture in a child on X-ray", ["supracondylar fracture child x-ray"], ["Supracondylar Fracture"], []),
    ("buckle", "peds", "Torus (buckle) fracture of the distal radius", ["torus fracture radius", "buckle fracture wrist"], [], []),
    ("sufe", "peds", "Slipped upper femoral epiphysis on X-ray", ["slipped capital femoral epiphysis x-ray"], ["Slipped Upper Femoral Epiphysis", "Slipped Capital Femoral Epiphysis"], []),
    ("perthes", "peds", "Perthes disease on hip X-ray", ["Legg-Calve-Perthes disease x-ray"], ["Perthes Disease", "Legg-Calve-Perthes Disease"], []),
    ("tof-cxr", "peds", "Tetralogy of Fallot: boot-shaped heart on CXR", ["boot shaped heart tetralogy of Fallot"], ["Tetralogy of Fallot"], []),
    ("coin-oesophagus", "peds", "Ingested coin in the oesophagus on X-ray", ["coin oesophagus x-ray child", "swallowed coin x-ray"], [], []),
    ("rickets", "peds", "Rickets: metaphyseal cupping and fraying on wrist/knee X-ray", ["rickets x-ray"], ["Rickets"], []),
    ("nec", "peds", "Necrotising enterocolitis: pneumatosis intestinalis on neonatal AXR", ["pneumatosis intestinalis neonate", "necrotizing enterocolitis x-ray"], ["Necrotising Enterocolitis"], []),
    ("round-pneumonia", "peds", "Lobar (round) pneumonia on a child's CXR", ["round pneumonia child", "lobar pneumonia child chest x-ray"], [], []),
    # 🤰 Women's health — imaging
    ("ectopic-us", "wh", "Ectopic pregnancy on ultrasound (adnexal mass / empty uterus / free fluid)", ["ectopic pregnancy ultrasound"], ["Ectopic Pregnancy"], []),
    ("praevia-us", "wh", "Placenta praevia on ultrasound", ["placenta previa ultrasound"], ["Placenta Praevia"], []),
    ("molar-us", "wh", "Complete hydatidiform mole: 'snowstorm' ultrasound", ["hydatidiform mole ultrasound"], ["Hydatidiform Mole", "Molar Pregnancy"], []),
    ("pcos-us", "wh", "Polycystic ovarian morphology on ultrasound", ["polycystic ovary ultrasound"], ["Polycystic Ovary Syndrome"], []),
    ("fibroid", "wh", "Uterine fibroids (leiomyoma) on ultrasound or MRI", ["uterine leiomyoma ultrasound", "uterine fibroid MRI"], ["Uterine Fibroids", "Leiomyoma"], []),
    ("dermoid", "wh", "Ovarian mature cystic teratoma (dermoid) on imaging", ["ovarian teratoma CT", "dermoid cyst ovary"], ["Teratoma"], []),
    ("mammogram", "wh", "Spiculated mass on mammogram (breast cancer)", ["spiculated mass mammogram"], ["Breast Cancer"], []),
    # 🤰 Women's health — clinical
    ("ectropion", "wh", "Cervical ectropion on speculum examination", ["cervical ectropion"], ["Cervical Ectropion"], []),
    ("strawberry-cervix", "wh", "Trichomoniasis: 'strawberry' cervix", ["strawberry cervix trichomonas"], ["Trichomoniasis"], []),
    ("clue-cells", "wh", "Bacterial vaginosis: clue cells on microscopy", ["clue cells bacterial vaginosis"], ["Bacterial Vaginosis"], []),
    ("chancre", "wh", "Primary syphilis: painless chancre", ["syphilis chancre"], ["Syphilis"], []),
    ("genital-warts", "wh", "Anogenital warts (condylomata acuminata)", ["condyloma acuminatum"], ["Anogenital Warts", "Genital Warts"], []),
    ("genital-herpes", "wh", "Genital herpes: painful vesicles / ulcers", ["genital herpes lesions"], ["Genital Herpes", "Herpes Simplex Virus"], []),
    ("peau-dorange", "wh", "Peau d'orange of the breast (inflammatory / locally advanced breast cancer)", ["peau d'orange breast"], ["Inflammatory Breast Cancer"], []),
    ("paget-nipple", "wh", "Paget's disease of the nipple", ["Paget's disease of the nipple"], ["Paget's Disease of the Breast"], []),
    ("mastitis", "wh", "Lactational mastitis / breast abscess", ["mastitis breast", "breast abscess"], ["Mastitis"], []),
    ("bartholin", "wh", "Bartholin's cyst / abscess", ["Bartholin cyst"], ["Bartholin Cyst", "Bartholin Abscess"], []),
    ("lichen-sclerosus", "wh", "Vulval lichen sclerosus", ["lichen sclerosus vulva"], ["Lichen Sclerosus"], []),
    ("acanthosis", "wh", "Acanthosis nigricans (insulin resistance, PCOS)", ["acanthosis nigricans neck"], ["Acanthosis Nigricans"], []),
    ("hirsutism", "wh", "Hirsutism in a woman (hyperandrogenism)", ["hirsutism woman"], ["Hirsutism"], []),
    ("melasma", "wh", "Melasma (chloasma) in pregnancy", ["melasma face"], ["Melasma"], []),
]

TAB_GROUP = {"peds": "Paediatrics & adolescents", "wh": "Women's health"}

ITEM = {
    "type": "object",
    "properties": {"short": {"type": "string"}, "detail": {"type": "string"},
                   "accept": {"type": "array", "items": {"type": "string"}}},
    "required": ["short", "detail", "accept"], "additionalProperties": False,
}
PICK_OUTPUT = {
    "type": "object",
    "properties": {
        "verdicts": {"type": "array", "items": {
            "type": "object",
            "properties": {"n": {"type": "integer"}, "shows_finding": {"type": "boolean"},
                           "has_text": {"type": "boolean"}, "quality": {"type": "integer"},
                           "note": {"type": "string"}},
            "required": ["n", "shows_finding", "has_text", "quality", "note"], "additionalProperties": False}},
        "best": {"type": "integer", "description": "candidate number to use, or 0 if none is good enough"},
        "crop": {"type": "object", "description": "fractions of width/height; 0,0,1,1 for no crop",
                 "properties": {"x0": {"type": "number"}, "y0": {"type": "number"},
                                "x1": {"type": "number"}, "y1": {"type": "number"}},
                 "required": ["x0", "y0", "x1", "y1"], "additionalProperties": False},
        "card": {"type": "object", "properties": {
            "cluster": {"type": "string"}, "question": {"type": "string"},
            "items": {"type": "array", "items": ITEM}, "explanation": {"type": "string"}},
            "required": ["cluster", "question", "items", "explanation"], "additionalProperties": False},
    },
    "required": ["verdicts", "best", "crop", "card"],
    "additionalProperties": False,
}

PICK_SYSTEM = """You choose a clinical image for an OSCE recall card and write the card. A final-year
Australian medical student sees a short stem, the image under it, then answers out loud.

TARGET FINDING: {finding}

STEP 1: judge every numbered candidate image (its source title/caption is given; titles can be
wrong, so trust what you see):
- `shows_finding`: it clearly shows the target finding, as a clinician would recognise it.
- `has_text`: ANY readable text anywhere: words, letters, numbers, labels, arrows or markers with
  letters, scale bars with numbers, scanner/ultrasound overlay text, patient details, watermarks,
  logos, captions. Be strict: one letter counts.
- `quality` 1-5: how clearly and typically it shows the finding (5 = textbook).
STEP 2: `best`: the best candidate that shows the finding, quality ≥3, and has no text, OR has
text only near an edge that a crop removes while keeping the finding. Give that `crop` (fractions
0-1 of width and height; 0,0,1,1 for none). Never pick an image of a patient that's degrading or
gratuitous. 0 if none qualifies (then write an empty card).
STEP 3: the card, written from what the CHOSEN image shows:
- `question`: a 1-3 sentence stem: patient age/sex, setting, the key history (and vitals if they
  matter) — WITHOUT naming the diagnosis or describing the image's finding in words that give it
  away ("see the image" is implied). End with: "What is the most likely diagnosis, and what are
  your next steps?" (or a variant fitting an imaging study).
- `items` (3-5 points, marked by meaning): FIRST the most likely diagnosis (`accept` its synonyms
  and eponyms); then the single most important differential OR complication to exclude; the key
  investigation; the first-line management as Australian guidance (RCH, eTG, RANZCOG, state
  guidelines) gives it. `short` 1-8 words as said aloud; exact doses or thresholds in `detail`.
- `explanation`: the visual clue that clinches it and the classic trap.
- `cluster`: the diagnosis, short."""

CHECK_OUTPUT = {
    "type": "object",
    "properties": {"images": {"type": "array", "items": {
        "type": "object",
        "properties": {"n": {"type": "integer"}, "has_text": {"type": "boolean"}, "what": {"type": "string"}},
        "required": ["n", "has_text", "what"], "additionalProperties": False}}},
    "required": ["images"], "additionalProperties": False,
}
CHECK_SYSTEM = """For each numbered image, report `has_text`: true if ANY readable text, letter,
digit, label, watermark, logo, caption, scale-bar number or scanner overlay is visible anywhere in
it, however small; false only if there is none at all. `what`: the text you see (empty if none)."""

_save_lock = threading.Lock()


def _vision_call(system: str, content: list, schema: dict) -> dict:
    raw = client().messages.with_raw_response.create(
        model=MODEL, max_tokens=MAX_TOKENS, system=system,
        messages=[{"role": "user", "content": content}],
        extra_body={"output_config": {"effort": EFFORT, "format": {"type": "json_schema", "schema": schema}},
                    "fallbacks": "default"},
        extra_headers={"anthropic-beta": "server-side-fallback-2026-07-01"},
    )
    data = json.loads(raw.http_response.text)
    if data.get("stop_reason") in ("refusal", "max_tokens"):
        raise RuntimeError(f"model stopped: {data.get('stop_reason')}")
    return json.loads(next(b["text"] for b in data["content"] if b["type"] == "text"))


def _jpeg(img: Image.Image, px: int) -> bytes:
    img = img.convert("RGB")
    img.thumbnail((px, px))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=88)
    return buf.getvalue()


def _image_block(data: bytes) -> dict:
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                        "data": base64.b64encode(data).decode()}}


_fetch_lock = threading.Lock()
_last_fetch = [0.0]
FETCH_GAP_S = 3.0  # Wikimedia rate-limits bursts (HTTP 429): one request at a time, spaced out


def _fetch(url: str) -> bytes:
    for wait in (0, 5, 20, 60):
        time.sleep(wait)
        with _fetch_lock:
            time.sleep(max(0.0, _last_fetch[0] + FETCH_GAP_S - time.monotonic()))
            _last_fetch[0] = time.monotonic()
            try:
                req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=30) as r:
                    return r.read()
            except urllib.error.HTTPError as e:
                if e.code != 429:
                    raise
    raise RuntimeError(f"rate-limited: {url}")


def _strip_html(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", s or "")).strip()


def commons_candidates(query: str) -> list[dict]:
    params = {"action": "query", "format": "json", "generator": "search", "gsrnamespace": "6",
              "gsrsearch": f"{query} filetype:bitmap", "gsrlimit": str(COMMONS_PER_QUERY * 2),
              "prop": "imageinfo", "iiprop": "url|extmetadata|mime", "iiurlwidth": "960"}
    data = json.loads(_fetch("https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode(params)))
    pages = sorted((data.get("query") or {}).get("pages", {}).values(), key=lambda p: p.get("index", 0))
    out = []
    for p in pages:
        ii = (p.get("imageinfo") or [{}])[0]
        meta = ii.get("extmetadata") or {}
        licence = (meta.get("LicenseShortName") or {}).get("value", "")
        if ii.get("mime") not in ("image/jpeg", "image/png") or not OPEN_LICENCES.match(licence):
            continue
        out.append({"source": "commons", "url": ii.get("thumburl") or ii["url"], "title": p["title"],
                    "caption": _strip_html((meta.get("ImageDescription") or {}).get("value", ""))[:300],
                    "credit": {"title": p["title"].removeprefix("File:"), "page": ii.get("descriptionurl", ""),
                               "author": _strip_html((meta.get("Artist") or {}).get("value", ""))[:120],
                               "licence": licence}})
        if len(out) >= COMMONS_PER_QUERY:
            break
    return out


def vault_candidates(notes: list[str]) -> list[dict]:
    index = vault_index()
    out = []
    for name in notes:
        path = index.get(name.lower())
        if not path:
            continue
        for ref in re.findall(r"!\[\[([^\]|]+\.(?:png|jpe?g|webp))", path.read_text(errors="ignore"), re.I):
            f = VAULT_MEDIA / ref.split("/")[-1]
            if f.exists():
                out.append({"source": "vault", "path": str(f), "title": f"Your vault note “{path.stem}”: {f.name}",
                            "caption": "", "credit": {"title": f"Your notes ({path.stem})", "licence": "personal"}})
    return out


def manifest_candidates(ids: list[str]) -> list[dict]:
    if not ids or not MANIFEST.exists():
        return []
    m = json.loads(MANIFEST.read_text())
    return [{"source": "manifest", "path": str(MANIFEST.parent / m[i]["file"]), "title": m[i]["caption"], "caption": "",
             "credit": {"title": m[i]["caption"], "author": m[i].get("attribution", ""), "licence": m[i].get("license", "")}}
            for i in ids if i in m and m[i]["type"] == "image"]


def _load(c: dict) -> Image.Image | None:
    try:
        raw = _fetch(c["url"]) if c["source"] == "commons" else open(c["path"], "rb").read()
        img = Image.open(io.BytesIO(raw))
        img.load()
        return img if min(img.size) >= 200 else None
    except Exception as e:
        logger.info("  skip candidate %s: %s", c["title"][:60], e)
        return None


def build_target(key, tab, finding, queries, notes, manifest_ids) -> dict | None:
    cands = vault_candidates(notes) + manifest_candidates(manifest_ids)
    for q in queries:
        try:
            cands += commons_candidates(q)
        except Exception as e:
            logger.info("  commons search failed (%s): %s", q, e)
    seen, uniq = set(), []
    for c in cands:
        ident = c.get("url") or c.get("path")
        if ident not in seen:
            seen.add(ident)
            uniq.append(c)
    loaded = [(c, img) for c in uniq[:MAX_CANDIDATES + 3] for img in [_load(c)] if img is not None][:MAX_CANDIDATES]
    if not loaded:
        logger.warning("%-20s no candidates", key)
        return None
    content = []
    for n, (c, img) in enumerate(loaded, 1):
        content.append({"type": "text", "text": f"CANDIDATE {n} ({c['source']}): {c['title']}. {c['caption']}"[:500]})
        content.append(_image_block(_jpeg(img, MODEL_PX)))
    out = _vision_call(PICK_SYSTEM.replace("{finding}", finding), content, PICK_OUTPUT)
    best = out.get("best", 0)
    if not (1 <= best <= len(loaded)) or not out["card"]["items"]:
        logger.warning("%-20s no usable image (%s)", key, "; ".join(f"{v['n']}:{v['note'][:40]}" for v in out["verdicts"]))
        return None
    c, img = loaded[best - 1]
    cr = out["crop"]
    w, h = img.size
    x0, y0, x1, y1 = (max(0.0, min(1.0, cr[k])) for k in ("x0", "y0", "x1", "y1"))
    if x1 - x0 > 0.3 and y1 - y0 > 0.3 and (x0, y0, x1, y1) != (0, 0, 1, 1):
        img = img.crop((int(x0 * w), int(y0 * h), int(x1 * w), int(y1 * h)))
    data = _jpeg(img, SAVE_PX)
    name = hashlib.sha1(data).hexdigest()[:16] + ".jpg"
    IMAGE_DIR.mkdir(exist_ok=True)
    (IMAGE_DIR / name).write_bytes(data)
    card = out["card"]
    return {
        "id": key, "group": TAB_GROUP[tab], "tab": tab, "cluster": card["cluster"], "kind": "condition",
        "yield": "high", "question": card["question"].strip(),
        "items": [{"short": it["short"].strip(), "detail": it["detail"].strip(),
                   "accept": [a.strip() for a in it["accept"] if a.strip()][:5]} for it in card["items"]][:5],
        "explanation": card["explanation"].strip(), "provenance": "generated", "format": "image",
        "image": {"file": name, "credit": c["credit"], "finding": finding},
        "source_checked": True, "reviewed": False, "target": key,
    }


def text_check(cards: list[dict]) -> list[dict]:
    """Independent re-check of every chosen image for text; cards whose image has any are dropped."""
    kept = []
    for start in range(0, len(cards), 6):
        batch = cards[start:start + 6]
        content = []
        for n, c in enumerate(batch, 1):
            content += [{"type": "text", "text": f"IMAGE {n}"},
                        _image_block((IMAGE_DIR / c["image"]["file"]).read_bytes())]
        out = _vision_call(CHECK_SYSTEM, content, CHECK_OUTPUT)
        verdict = {r["n"]: r for r in out.get("images", [])}
        for n, c in enumerate(batch, 1):
            r = verdict.get(n)
            if r and not r["has_text"]:
                kept.append(c)
            else:
                logger.warning("%-20s dropped: text on image (%s)", c["id"], (r or {}).get("what", "unchecked")[:60])
    return kept


def bank_path(tab: str):
    return CARD_DIR / f"{tab}.json"


def load_bank(tab: str) -> list[dict]:
    p = bank_path(tab)
    return json.loads(p.read_text())["cards"] if p.exists() else []


def save_bank(tab: str, cards: list[dict]):
    CARD_DIR.mkdir(exist_ok=True)
    tmp = bank_path(tab).with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"tab": tab, "cards": cards}, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(bank_path(tab))


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    for noisy in ("httpx", "httpcore", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", help="target keys, comma-separated")
    ap.add_argument("--rebuild", action="store_true")
    args = ap.parse_args()
    only = set(args.only.split(",")) if args.only else None
    built = {c["target"] for tab in TAB_GROUP for c in load_bank(tab)}
    jobs = [t for t in TARGETS if (not only or t[0] in only) and (args.rebuild or t[0] not in built)]
    logger.info("%d target(s) to build", len(jobs))
    made = []
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(build_target, *t): t for t in jobs}
        for fut in as_completed(futures):
            key = futures[fut][0]
            try:
                card = fut.result()
            except Exception as e:
                logger.error("FAILED %s: %s", key, e)
                continue
            if card:
                made.append(card)
                logger.info("%-20s ✓ %s (%s)", key, card["cluster"], card["image"]["credit"].get("licence"))
    made = text_check(made)
    with _save_lock:
        for tab in TAB_GROUP:
            new = [c for c in made if c["tab"] == tab]
            keys = {c["target"] for c in new}
            # Your edits (reviewed) survive a rebuild.
            bank = [c for c in load_bank(tab) if c["target"] not in keys or c.get("reviewed")]
            save_bank(tab, bank + [c for c in new if c["target"] not in {b["target"] for b in bank}])
    logger.info("Done: %d image cards kept of %d targets.", len(made), len(jobs))


if __name__ == "__main__":
    main()
