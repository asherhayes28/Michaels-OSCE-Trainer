import json

from anthropic import Anthropic

from app.config import ANTHROPIC_API_KEY, GRADING_MODEL

_client = None


def client() -> Anthropic:
    global _client
    if _client is None:
        _client = Anthropic(api_key=ANTHROPIC_API_KEY)
    return _client


GRADING_SYSTEM_PROMPT = """You are a strict OSCE (clinical exam) grading assistant.

You will be given a full transcript of a spoken clinical station and a checklist structured as
a hierarchy: a list of SECTIONS (mirroring rubric row-groups like "Intro", "Procedure", "Risks",
each tagged with which numbered station TASK it belongs to), each containing leaf ITEMS that are
the actual gradable checks, each with a plain-language `detection` description.

The transcript may contain [SYSTEM NOTE] lines marking when the candidate switched who they were
addressing (patient vs examiner) — these are not spoken dialogue, just context for you to
correctly attribute what follows (e.g. examiner Q&A about problem formulation/management should
be graded against those checklist items even though it isn't patient conversation).

Rules:
- Grade every leaf item across every section, not just the first section. Decide: "satisfied",
  "partial", or "not_satisfied" against the `detection` string for that item, based ONLY on what
  appears in the transcript.
- Never infer intent charitably. If the detection criterion was not clearly met in the
  transcript, mark it "not_satisfied". Strict grading is the entire point of this exercise.
- For each item, give a short `evidence` string: quote or closely paraphrase the transcript
  moment that satisfied it, or state "not addressed in transcript" if not satisfied.
- You do NOT need to compute any percentages or aggregate scores — that's done deterministically
  from your verdicts afterwards. Just grade each item accurately.
- Produce a short remember_list: 2-5 concise, concrete bullet points of what the candidate should
  remember next time, phrased as actionable reminders (this is where memorable specific misses,
  like a missed physical sign or missed risk-factor question, belong).

You must respond by calling the `submit_grading` tool exactly once with the complete structured result.
"""

GRADING_TOOL = {
    "name": "submit_grading",
    "description": "Submit the structured grading result for an OSCE station.",
    "input_schema": {
        "type": "object",
        "properties": {
            "verdicts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "checklist_item_id": {"type": "string"},
                        "verdict": {
                            "type": "string",
                            "enum": ["satisfied", "partial", "not_satisfied"],
                        },
                        "evidence": {"type": "string"},
                    },
                    "required": ["checklist_item_id", "verdict", "evidence"],
                },
            },
            "remember_list": {
                "type": "array",
                "items": {"type": "string"},
            },
        },
        "required": ["verdicts", "remember_list"],
    },
}


SPEAKER_LABELS = {"candidate": "CANDIDATE", "roleplay": "PATIENT/EXAMINER", "system": "SYSTEM NOTE"}


def format_transcript(turns: list[dict]) -> str:
    lines = []
    for t in turns:
        speaker = SPEAKER_LABELS.get(t["speaker"], "PATIENT/EXAMINER")
        lines.append(f"[{speaker}] {t['text']}")
    return "\n".join(lines)


def grade_session(checklist: list, turns: list[dict]) -> dict:
    transcript_text = format_transcript(turns)
    checklist_text = json.dumps(checklist, indent=2)

    user_content = (
        f"CHECKLIST:\n{checklist_text}\n\n"
        f"TRANSCRIPT:\n{transcript_text}\n\n"
        "Grade this station now."
    )

    resp = client().messages.create(
        model=GRADING_MODEL,
        max_tokens=4000,
        system=GRADING_SYSTEM_PROMPT,
        tools=[GRADING_TOOL],
        tool_choice={"type": "tool", "name": "submit_grading"},
        messages=[{"role": "user", "content": user_content}],
    )

    for block in resp.content:
        if block.type == "tool_use" and block.name == "submit_grading":
            return block.input

    raise RuntimeError("Grading model did not return structured output")
