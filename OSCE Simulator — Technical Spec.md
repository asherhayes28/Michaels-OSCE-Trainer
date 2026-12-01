# OSCE Simulator — Technical Spec

2026-09-17 · @Someone

## Overview

A voice-first OSCE practice simulator: the candidate talks through a case out loud (phone or desktop, no typing), an LLM plays the patient/examiner, and a separate grading pass scores the transcript against a hidden checklist afterward. Served as a page on the existing Vultr box, same FastAPI/SQLite pattern as his other apps (Focus, ED consultant app).

Core loop: pick a case (or random) → 2.5 min silent reading of the door stem → 10 min spoken station, timer visible → automatic cutoff → retrospective screen (checklist coverage %, critical misses flagged, what to remember next time). Designed for high-volume verbal reps (a handful of cases before each day) as much as focused single sessions.

Two LLM roles per session, kept strictly separate:

- **Roleplay model** — plays the patient/examiner in character, only reveals what's asked, never coaches or hints.
- **Grading model** — never seen by the candidate during the session, reads the full transcript afterward against the hidden checklist and produces the report.

API usage is metered per session (transcript + grading pass) so cost stays predictable even at high practice volume — see Data model for how sessions are logged for this.

## Case spec schema

Each case is one JSON file. This is the asset that actually determines quality — extract the first batch from the existing peer-group station rubrics and assessor templates rather than writing from scratch.

```json
{
  "id": "endo-hrt-counselling-01",
  "domain": "endocrine",
  "station_type": "history_and_counselling",
  "door_stem": "A 52-year-old woman presents to discuss starting hormone replacement therapy for menopausal symptoms. Take a focused history and counsel her appropriately.",
  "reading_time_sec": 150,
  "station_time_sec": 600,
  "hidden_brief": {
    "patient_facts": [
      "Reveals 20 pack-year smoking history only if asked directly about smoking or risk factors",
      "No personal or family history of VTE, breast cancer, or CVD unless asked",
      "Wants to know if HRT is 'safe' — will ask this unprompted partway through"
    ],
    "examiner_notes": "If candidate fails to ask about smoking by minute 6, examiner may prompt once: 'Anything else in her background that changes your plan?'"
  },
  "checklist": [
    {
      "id": "c1",
      "domain": "history",
      "weight": 1,
      "critical": false,
      "item": "Explores menopausal symptoms (vasomotor, mood, sleep, sexual)",
      "detection": "Candidate asks about at least two distinct menopausal symptom categories"
    },
    {
      "id": "c2",
      "domain": "history",
      "weight": 2,
      "critical": true,
      "item": "Screens for VTE/CVD/breast cancer risk factors including smoking",
      "detection": "Candidate directly asks about smoking status or explicit VTE/CVD/cancer risk factors"
    },
    {
      "id": "c3",
      "domain": "counselling",
      "weight": 2,
      "critical": true,
      "item": "Adjusts recommendation given smoking history (e.g. avoids/cautions on oral oestrogen, favours transdermal)",
      "detection": "Candidate's final recommendation reflects the smoking history once revealed"
    }
  ]
}
```

Key design choices:

- `critical: true` items are safety/reasoning items that should cap the score or trigger an explicit fail flag on the retrospective, regardless of overall %, mirroring real marking rubrics.
- `detection` is written in plain language a grading LLM can check directly against the transcript — this is the single biggest lever on grading accuracy, worth more editing effort than anything else in the schema.
- `hidden_brief.patient_facts` are conditionally revealed — the roleplay prompt is instructed never to volunteer them unless the matching question is asked, which is what creates the 'lo and behold' moments.
- Physical exam items (e.g. "wraps both hands around posterior thyroid", "checks Pemberton's sign") are handled as *verbal* actions for a voice-only build: candidate states the manoeuvre out loud, roleplay model narrates a finding in response, detection checks that the manoeuvre was named specifically enough (not just "I examine the thyroid").

## Roleplay engine

**Flow per station**

1. Serve door stem as text + read aloud (TTS), start a 150s reading timer — no mic input accepted yet.
2. On reading timer end (or manual skip), start the 600s station timer and open the mic continuously (voice activity detection, not push-to-talk — closer to real exam pressure).
3. Every candidate utterance → STT → appended to transcript → sent to roleplay model with case's `hidden_brief` and full conversation so far → spoken reply via TTS.
4. Station ends at 600s or candidate says a wrap-up phrase ("that concludes my assessment" or similar) → mic closes, session locked, transcript frozen → grading pass kicks off automatically.

**System prompt design for the roleplay model**

- Told explicitly: you are the patient/examiner ONLY, never the candidate's assistant. Never hint, never volunteer `hidden_brief` facts unless the matching question is asked. Never break character to comment on performance.
- Given the `station_type` to decide behaviour: a `history` station roleplays purely as the patient; an `examiner_qa` station roleplays as an examiner asking questions from a script; a `physical_exam` (verbal) station narrates exam findings only when a specific manoeuvre is named.
- Given a short persona note per case (age, affect, level of detail in answers) so patients don't all sound identical — this can be generated once per case and cached, not re-generated per session.
- Instructed to keep replies short and naturalistic (this is a spoken conversation, not a chat) — 1–3 sentences typically, matching real patient answers.

**Voice loop latency** is the main technical risk: STT → LLM → TTS round-trip needs to feel conversational, not laggy. Worth prototyping this path first in isolation before building out the rest of the app, since it decides whether voice-first is actually viable versus a push-to-talk fallback.

## Grading engine

Runs once, automatically, right after the station locks. Separate call, separate system prompt, never mixed with the roleplay context (a model that's been in character all station shouldn't also grade — clean slate avoids bias toward being lenient on itself).

**Input:** full transcript + the case's `checklist` array (item, detection, weight, critical flag) — not the `hidden_brief`, since grading only needs to know what was said, not what was withheld.

**Instructed to:**

- Go item by item through the checklist, decide satisfied / not satisfied / partially satisfied against each `detection` string, quoting or paraphrasing the transcript moment that satisfied it (or noting absence).
- Never infer intent charitably — if the detection criterion wasn't clearly met in the transcript, mark it not satisfied. Strict grading is the point.
- Output structured JSON: per-item verdict, overall weighted %, list of critical items missed (separate from the %, always shown even if overall % is high), and a short free-text "remember next time" list (this is where lines like the Pemberton's sign / two-hands examples come from).

**Retrospective screen shows, in this order:** critical misses first (if any — visually distinct, these matter more than the %), overall weighted %, per-domain breakdown (history/exam/counselling/communication), full checklist with verdicts, "remember next time" list. Session and its full grading output get stored (see Data model) so trends across weeks are queryable later.

## Data model (SQLite)

| Table | Key columns |
| --- | --- |
| `cases` | id, domain, station\_type, door\_stem, hidden\_brief (json), checklist (json), created\_at |
| `sessions` | id, case\_id, started\_at, ended\_at, station\_time\_used\_sec, status (in\_progress / completed / abandoned) |
| `transcript_turns` | id, session\_id, turn\_index, speaker (candidate/roleplay), text, timestamp |
| `grading_results` | id, session\_id, overall\_pct, critical\_missed (json list of checklist item ids), per\_domain\_pct (json), remember\_list (json), graded\_at |
| `checklist_verdicts` | id, session\_id, checklist\_item\_id, verdict (satisfied/partial/not\_satisfied), evidence\_text |

Separating `checklist_verdicts` from the summary `grading_results` row is what makes trend analysis possible later — e.g. querying "which checklist item IDs get missed most often across all sessions" once there's enough history, rather than just looking at per-session %.

## Voice architecture

Served as a single web page from the Vultr box (works identically on phone browser and desktop — no native app needed).

- **STT:** browser's Web Speech API is the zero-cost starting point and works fine for prototyping the latency loop, but is Chrome-only and inconsistent on iOS Safari — likely blocker for reliable phone use. Fallback/production path: stream mic audio to the FastAPI backend and use a hosted STT API (e.g. Deepgram or Whisper API) — small per-minute cost, but works consistently across all devices/browsers, which matters more than saving a few cents given the exam stakes.
- **TTS:** same trade-off — browser `SpeechSynthesis` is free but voice quality/consistency varies by device; a hosted TTS API gives a consistent, naturalistic patient voice and is worth the small per-session cost.
- **Transport:** WebSocket connection between browser and FastAPI backend for the duration of a station — streams audio chunks up, streams synthesized speech back down, keeps the round-trip tight enough to feel conversational.
- **Mic handling:** voice activity detection (silence-based turn-taking) rather than push-to-talk, since real OSCE conversation doesn't involve pressing a button before speaking — this is worth getting right since it's the main thing separating this from Neural Consult-style tools.
- **Practical fallback:** always keep a text-input option alongside voice (useful for noisy environments, or quick early testing before the voice loop is solid) — doesn't cost much to support both and de-risks the build.

## Case generation pipeline

Offline tool, run in Claude Code, separate from the live app — generates case JSON files that get committed to the case bank, not generated live during practice.

1. **Extract from existing rubrics first.** The peer OSCE group's assessor templates and marking rubrics (Ramsay Hunt, diabetic foot, respiratory/smoking cases already built) convert most directly into the checklist schema — this is lower-risk than generating fresh cases and should be the first batch, since the checklist items are already exam-calibrated by the group.
2. **Generate new cases from feedback documents + example cases.** Feed the peer feedback documents and example cases as reference material to a generation prompt that outputs new door stems + checklists in the same domains, explicitly instructed to vary presentation details (age, exact history, twist) while keeping the underlying checklist structure realistic and exam-appropriate.
3. **Human review step, non-negotiable.** Every generated case gets a quick manual pass before entering the bank — checking the checklist is clinically accurate and the `detection` strings are unambiguous. A wrong or fuzzy detection string silently produces bad grading, which is worse than a smaller case bank.
4. **Tag by domain and station\_type** at generation time so sessions can be filtered/randomised by weak area later, once retrospective data shows which domains need more reps.

## Build plan for Claude Code

Suggested order — de-risk the voice loop before investing in the full app:

1. **Voice loop prototype.** Single page, single hardcoded case, STT → roleplay LLM call → TTS round-trip. Goal: confirm latency feels conversational and pick the STT/TTS approach (browser vs hosted) before building anything else on top of it.
2. **Case loader + station timer.** Reading timer → station timer → transcript logging, still one hardcoded case.
3. **Grading pass.** Feed a saved transcript + checklist through the grading prompt, get structured output, build the retrospective screen.
4. **SQLite wiring.** Cases, sessions, transcripts, grading results — persist everything from steps 1–3.
5. **Case bank.** Import the first batch of cases converted from existing rubrics; add case selection/randomisation to the UI.
6. **Case generation pipeline.** Build once the schema has proven itself against real sessions — no point generating hundreds of cases before confirming the grading pass is calibrated correctly on a handful of hand-built ones.
7. **Deploy to Vultr**, same pattern as the other apps — likely usable in rough form well before step 6-7 for early practice reps.

Suggested layout: `app/` (FastAPI + WebSocket handlers), `cases/` (case JSON files, version-controlled), `static/` (frontend), `pipeline/` (offline case generation scripts, run locally not on the server).
