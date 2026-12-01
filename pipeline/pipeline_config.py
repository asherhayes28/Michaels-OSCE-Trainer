import os
from pathlib import Path
from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(REPO_ROOT / ".env")

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
GENERATION_MODEL = os.environ.get("GRADING_MODEL", "claude-sonnet-5")

DOMAIN_POOL = [
    "cardiology",
    "respiratory",
    "endocrine",
    "gastroenterology",
    "neurology",
    "renal",
    "rheumatology",
    "haematology",
    "infectious_diseases",
    "psychiatry",
    "dermatology",
    "ENT",
    "ophthalmology",
    "obstetrics_gynaecology",
    "paediatrics",
    "geriatrics",
    "toxicology",
    "orthopaedics",
    "urology",
    "ethics_communication",
]

STATION_TYPE_POOL = ["history", "history_and_counselling", "examiner_qa", "physical_exam"]

# The real exam's 8 station rooms and the 5 possible domains each station is marked against
# (exactly 3 of the 5 per station). Every generated/converted case must be tagged with one
# discipline and exactly 3 exam_domains, and every checklist item's `domain` field must be one
# of those 3 — this is a different axis from the clinical `domain` above (e.g. "cardiology"),
# which describes the medical topic, not the exam-structure category.
DISCIPLINE_POOL = [
    "medicine",
    "surgery",
    "primary_care",
    "womens_health",
    "mental_health",
    "acute_health",
    "childs_health",
    "generic_skills",
]

EXAM_DOMAIN_POOL = [
    "history_taking",
    "examination",
    "problem_formation",
    "management",
    "communication",
]

FEEDBACK_DIR = REPO_ROOT / "pipeline" / "inputs" / "feedback"
EXEMPLARS_DIR = REPO_ROOT / "pipeline" / "inputs" / "exemplars"
GENERATED_DIR = REPO_ROOT / "pipeline" / "generated_cases"
CASES_DIR = REPO_ROOT / "cases"

CASE_SCHEMA_REFERENCE = f"""
Each case is one JSON object with this exact shape. The checklist is HIERARCHICAL, mirroring how
real assessor rubrics are laid out: numbered station TASKS, each broken into row-heading SECTIONS
(e.g. "Intro", "Indication", "Procedure", "Risks", "Problem formation", "Management"), each
containing the actual gradable leaf ITEMS:

{{
  "id": "domain-shortname-01",
  "domain": "endocrine",
  "station_type": "history_and_counselling",
  "discipline": "medicine",
  "exam_domains": ["history_taking", "management", "communication"],
  "door_stem": "...",
  "reading_time_sec": 150,
  "station_time_sec": 600,
  "tasks": [
    {{"label": "Take a focused history exploring her symptoms and risk factors", "recommended_minutes": 5}},
    {{"label": "Counsel her on management options, including safety", "recommended_minutes": 5}}
  ],
  "persona": "short persona note: age, affect, level of detail in answers",
  "hidden_brief": {{
    "patient_facts": ["fact revealed only if the matching question is asked", "..."],
    "examiner_notes": "when/how an examiner may prompt if the candidate misses something"
  }},
  "checklist": [
    {{
      "id": "t1-intro",
      "task": "Task 1 - <short label for this station task/segment>",
      "section": "Intro",
      "domain": "history_taking",
      "items": [
        {{
          "id": "t1-intro-1",
          "item": "short description of what the candidate should do",
          "detection": "plain-language, unambiguous description of what in the transcript satisfies this item",
          "weight": 1,
          "critical": false
        }}
      ]
    }}
  ]
}}

Rules:
- `discipline` is exactly one of: {DISCIPLINE_POOL}. This mirrors the exam's 8 station rooms.
- `exam_domains` is exactly 3 (never more, never fewer) of: {EXAM_DOMAIN_POOL}. This mirrors the
  exam's per-station domain scoring (out of 3).
- Every checklist item's `domain` field MUST be one of the case's 3 chosen `exam_domains` values —
  no other domain strings are allowed there (this is a different field from the top-level clinical
  `domain`, e.g. "endocrine" — that one is the medical topic, this one is the exam-structure axis).
  Distribute items reasonably across all 3 exam_domains; don't dump everything into one.
- `tasks` is a short list (2-3) of the station's actual instructions to the candidate, each with a
  `recommended_minutes` — these should roughly sum to `station_time_sec / 60` and correspond to the
  `task` groupings used in the checklist below. This is what's printed under the door stem.
- Be COMPREHENSIVE, matching real assessor rubric density: a typical station has multiple tasks,
  each with several sections, each with several items — not just one flat list of 3-4 checks.
  Extract/generate every row-heading and every bullet under it, not just the highlights.
- `critical: true` items are safety/reasoning items only — use sparingly (roughly 1-3 per task).
- `detection` strings must be checkable directly against a spoken transcript by another LLM with
  no further context. Avoid vague wording like "handles well" — say exactly what must be said/asked.
- For physical_exam station_type (or any exam component within a mixed station), checklist items
  and detection strings must describe a NAMED verbal manoeuvre (e.g. "checks Pemberton's sign"),
  since this is a voice-only simulator — there is no physical patient to actually examine.
- station_type is one of: history, history_and_counselling, examiner_qa, physical_exam. A station
  with multiple tasks (e.g. a procedure consent task followed by an examiner Q&A task) still gets
  ONE station_type reflecting its dominant/first mode — model the task split via `task` labels in
  the checklist, not by inventing a new station_type value.
- checklist item ids must be unique across the whole case.
- Do not include a `media` field — reference images/audio are matched and attached separately,
  after this content is generated, based on what the case's presentation naturally suggests.
  Write the case as a pure voice/communication station; don't try to anticipate or engineer it
  around visual findings.
"""
