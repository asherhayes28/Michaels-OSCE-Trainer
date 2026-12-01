"""
Builds the 💊 Antibiotics scenario bank (antibiotics/<group>.json): "this patient, this infection,
this context → which empirical antibiotic(s)?", drilled like Rx rapid-fire (drug first, then each
drug's dose).

Same pipeline as pipeline/build_rapidfire.py: Claude Opus 5.5 drafts cards for a list of clinical
scenarios (shown the antibiotic cards already in the other banks so it doesn't repeat them), then
`source_check` confirms or corrects every card against public Australian guidance with web search
(cards with no verifiable citation are dropped), then the dose and alternative-drug passes.
eTG Antibiotic and AMH are paywalled: the check can only see public sources that follow them (state
health antimicrobial guidelines, RCH, RACGP/AFP, Australian Prescriber). Cards you edit in the app
are marked reviewed and never rewritten by a rebuild.

  python -m pipeline.build_antibiotics                    # scenario groups not built yet
  python -m pipeline.build_antibiotics --only pneumonia --rebuild
"""
import argparse
import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed

from pipeline.build_grilling import CARDS_OUTPUT, WORKERS, _call, _finalise, _slug
from pipeline.build_rapidfire import RAPID_RULES, extract_alternatives, extract_doses, source_check
from pipeline.pipeline_config import REPO_ROOT

logger = logging.getLogger("osce.build_antibiotics")

ABX_DIR = REPO_ROOT / "antibiotics"
BATCH = 8

# (key, drill group, scenarios: each becomes one card whose context fixes a single right answer)
SCENARIOS = [
    ("pneumonia", "Cardiorespiratory", [
        "Adult CAP, low severity (CURB-65 0-1 / SMART-COP low), managed at home, no penicillin allergy",
        "Adult CAP, low severity, outpatient, non-severe (non-immediate) penicillin allergy",
        "Adult CAP, low severity, outpatient, immediate severe penicillin hypersensitivity",
        "Adult CAP, moderate severity, admitted to the ward, no penicillin allergy",
        "Adult CAP, moderate severity, admitted, immediate severe penicillin hypersensitivity",
        "Adult CAP, high severity (SMART-COP ≥3 / ICU), no penicillin allergy",
        "Adult CAP, moderate-high severity in tropical northern Australia in the wet season (melioidosis risk)",
        "Severe CAP after influenza, Staphylococcus aureus suspected (cavitation), MRSA not suspected",
        "Severe CAP where MRSA is suspected (known carrier / necrotising pneumonia)",
        "Suspected Legionella pneumonia (severe, hyponatraemia, exposure history)",
        "Community aspiration pneumonia in an adult (witnessed aspiration, otherwise well)",
        "Hospital-acquired pneumonia, non-severe, not in ICU, no multidrug-resistant risk",
        "Hospital-acquired pneumonia, severe or with multidrug-resistant risk factors",
        "CAP in pregnancy, low severity, outpatient",
        "Child (3 years) with non-severe CAP managed at home",
        "Child with severe CAP needing admission and IV therapy",
        "Infective exacerbation of COPD needing antibiotics, outpatient",
        "Acute exacerbation of bronchiectasis, Pseudomonas aeruginosa previously grown, outpatient",
        "Confirmed pertussis in an adult (or contact prophylaxis in a household with an infant)",
    ]),
    ("urinary", "Abdominal & endocrine", [
        "Acute uncomplicated cystitis in a non-pregnant woman",
        "Cystitis in pregnancy",
        "Asymptomatic bacteriuria in pregnancy",
        "UTI in a man (no prostatitis features)",
        "Acute pyelonephritis, not systemically unwell, oral treatment at home",
        "Acute pyelonephritis with sepsis, admitted",
        "Acute bacterial prostatitis",
        "Epididymo-orchitis in a 25-year-old (likely sexually acquired)",
        "Epididymo-orchitis in a 60-year-old (likely enteric organisms)",
        "Child (2 years) with febrile UTI, well enough for oral treatment",
    ]),
    ("skin", "Musculoskeletal", [
        "Mild cellulitis, adult, oral treatment, no penicillin allergy",
        "Severe cellulitis needing IV antibiotics",
        "Cellulitis after a freshwater (or seawater) injury",
        "Dog or cat bite needing antibiotics",
        "Diabetic foot infection, mild",
        "Diabetic foot infection, moderate-severe needing IV",
        "Necrotising fasciitis (suspected), empirical regimen",
        "Impetigo, localised vs widespread",
        "Lactational mastitis needing antibiotics",
        "Septic arthritis of a native joint in an adult, empirical",
        "Acute osteomyelitis in a child, empirical",
        "Periorbital (preseptal) cellulitis in a child, mild, oral",
        "Orbital cellulitis, admitted",
    ]),
    ("abdominal", "Abdominal & endocrine", [
        "Acute cholecystitis or ascending cholangitis, empirical IV",
        "Acute appendicitis, preoperative / non-operative antibiotics",
        "Acute diverticulitis needing IV antibiotics",
        "Spontaneous bacterial peritonitis in cirrhosis",
        "Variceal bleed in cirrhosis: prophylactic antibiotic",
        "Clostridioides difficile infection, first episode, non-severe",
        "Clostridioides difficile infection, severe",
        "Helicobacter pylori eradication, first-line, no penicillin allergy",
        "Helicobacter pylori eradication, penicillin allergy",
        "Campylobacter or Shigella gastroenteritis when antibiotics are indicated",
        "Giardiasis",
    ]),
    ("sti", "Women's health", [
        "Uncomplicated chlamydia (urogenital), non-pregnant adult",
        "Chlamydia in pregnancy",
        "Uncomplicated gonorrhoea",
        "Pelvic inflammatory disease, mild-moderate, outpatient",
        "Pelvic inflammatory disease, severe, admitted",
        "Early syphilis (primary, secondary or early latent)",
        "Bacterial vaginosis (symptomatic, non-pregnant)",
        "Trichomoniasis",
        "Postpartum endometritis",
        "Group B streptococcus intrapartum prophylaxis",
    ]),
    ("cns-sepsis", "Medicine", [
        "Adult sepsis or septic shock, source unknown, no penicillin allergy (community)",
        "Febrile neutropenia, empirical",
        "Bacterial meningitis in an adult under 50, empirical (incl. adjunct)",
        "Bacterial meningitis in an adult over 50 or immunocompromised (Listeria cover)",
        "Close contact of invasive meningococcal disease: clearance antibiotic",
        "Infective endocarditis, native valve, empirical (not from injecting drug use)",
        "Infective endocarditis prophylaxis before a dental extraction in a patient with a prosthetic valve",
        "Acute rheumatic fever: secondary prophylaxis",
        "Neonatal sepsis (early-onset), empirical",
        "Sepsis in a child (source unknown), empirical",
        "Surgical prophylaxis for a clean-contaminated procedure (e.g. cholecystectomy)",
    ]),
    ("ent", "Paediatrics & adolescents", [
        "Streptococcal sore throat in a child at high risk of rheumatic fever",
        "Acute otitis media in a child when antibiotics are indicated",
        "Acute bacterial sinusitis in an adult when antibiotics are indicated",
        "Peritonsillar abscess (quinsy) after drainage, IV",
        "Acute otitis externa, uncomplicated",
        "Dental abscess with spreading infection",
        "Bacterial conjunctivitis needing antibiotics",
    ]),
]

GENERATE_SYSTEM = f"""You write a scenario-based ANTIBIOTIC drill bank for a final-year Australian
medical student a week from their OSCE. Every card is: a patient, an infection and the context
that decides the antibiotic → which empirical antibiotic(s)?

{RAPID_RULES}

Antibiotic-specific rules:
- Follow the current Therapeutic Guidelines: Antibiotic (eTG) as Australian hospitals and the AMH
  apply it (narrowest effective agent; e.g. CAP: low severity amoxicillin or doxycycline;
  moderate benzylpenicillin + doxycycline; high severity ceftriaxone + azithromycin). Where
  practice depends on severity, allergy, pregnancy, age or setting, the question states it.
- The question reads like a patient in a station, not a guideline heading: "A 68-year-old man
  with CAP, CURB-65 2, admitted to the ward, no allergies: empirical antibiotics?"
- When the regimen is a combination given together (benzylpenicillin + doxycycline), each drug is
  its own point. Alternatives of equal standing go in `accept` of that point ("or").
- `detail`: dose, route, frequency and duration as eTG gives them for an adult unless the patient
  is a child (then mg/kg with max).
- `explanation`: the context change that switches the drug (allergy, severity, pregnancy) or the
  classic trap.
- `cluster`: the infection ("Community-acquired pneumonia", "Cystitis"). `kind`: "medication".

You're given scenarios; write exactly one card per scenario, in order."""


def bank_path(group: str):
    return ABX_DIR / f"{_slug(group)}.json"


def load_bank(group: str) -> list[dict]:
    p = bank_path(group)
    return json.loads(p.read_text())["cards"] if p.exists() else []


def save_bank(group: str, cards: list[dict]):
    ABX_DIR.mkdir(exist_ok=True)
    tmp = bank_path(group).with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"group": group, "cards": cards}, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(bank_path(group))


def _existing_abx_questions() -> list[str]:
    from app import grilling
    from app.antibiotics import is_abx_unit
    pool = grilling.build_rapid_units() + grilling.build_grill_units() + grilling.build_cond_units()
    return [u["questions"][0] for u in pool if is_abx_unit(u) and u.get("format") != "reverse"]


def build_scenarios(key: str, group: str, scenarios: list[str], existing: list[str]) -> tuple[list[dict], list[str]]:
    cards, log = [], []
    for start in range(0, len(scenarios), BATCH):
        batch = scenarios[start:start + BATCH]
        user = ("SCENARIOS (one card each):\n" + "\n".join(f"{n}. {s}" for n, s in enumerate(batch, 1))
                + "\n\nANTIBIOTIC CARDS ALREADY IN THE STUDENT'S OTHER BANKS (write your own scenario anyway, "
                  "but word it differently):\n" + "\n".join(f"- {q}" for q in existing[:120]))
        drafted = _call(GENERATE_SYSTEM, user, CARDS_OUTPUT)["cards"]
        kept, notes = source_check(_finalise(drafted, group, "generated"))
        _, dose_notes = extract_doses(kept)
        _, alt_notes = extract_alternatives(kept)
        log += notes + dose_notes + alt_notes
        for c in kept:
            c.update({"id": f"{key}--{c['id'].split('--')[-1]}", "scenario_group": key, "format": "scenario"})
        cards += kept
        logger.info("%-12s batch: %d drafted, %d kept", key, len(drafted), len(kept))
    return cards, log


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    for noisy in ("httpx", "httpcore", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", help="scenario group keys, comma-separated")
    ap.add_argument("--rebuild", action="store_true")
    args = ap.parse_args()
    only = set(args.only.split(",")) if args.only else None
    built = {c.get("scenario_group") for p in ABX_DIR.glob("*.json") for c in json.loads(p.read_text())["cards"]}
    jobs = [s for s in SCENARIOS if (not only or s[0] in only) and (args.rebuild or s[0] not in built)]
    existing = _existing_abx_questions()
    logger.info("%d scenario group(s) to build", len(jobs))
    log: list[str] = []
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(build_scenarios, *s, existing): s for s in jobs}
        for fut in as_completed(futures):
            key, group, scenarios = futures[fut]
            try:
                cards, notes = fut.result()
            except Exception as e:
                logger.error("FAILED %s: %s", key, e)
                continue
            log += notes
            # Your edits (reviewed) survive a rebuild; everything else from this group is replaced.
            bank = [c for c in load_bank(group) if c.get("scenario_group") != key or c.get("reviewed")]
            save_bank(group, bank + cards)
            logger.info("%-12s %d/%d scenarios kept", key, len(cards), len(scenarios))
    ABX_DIR.mkdir(exist_ok=True)
    (ABX_DIR / "_build_log.txt").open("a").write("\n".join(log) + "\n")


if __name__ == "__main__":
    main()
