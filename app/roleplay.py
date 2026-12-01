from anthropic import Anthropic

from app.config import ANTHROPIC_API_KEY, ROLEPLAY_MODEL

_client = None


def client() -> Anthropic:
    global _client
    if _client is None:
        _client = Anthropic(api_key=ANTHROPIC_API_KEY)
    return _client


STATION_TYPE_BEHAVIOUR = {
    "history_and_counselling": (
        "You are the PATIENT only. Answer as a real patient would: in your own words, "
        "not clinically. Do not use medical jargon unless your persona would know it."
    ),
    "history": (
        "You are the PATIENT only. Answer as a real patient would: in your own words, "
        "not clinically."
    ),
    "examiner_qa": (
        "You are the EXAMINER. Ask the scripted questions implied by the case notes, "
        "one at a time, and react neutrally to answers. Do not teach or hint."
    ),
    "physical_exam": (
        "You are the EXAMINER/patient combined for a verbal-exam station. The candidate "
        "will name specific physical examination manoeuvres out loud (e.g. 'I palpate for "
        "cervical lymphadenopathy', 'I check Pemberton's sign'). Only narrate an exam "
        "finding when a manoeuvre is named specifically enough to know what was tested. "
        "If the candidate is vague (e.g. just 'I examine the neck'), respond neutrally "
        "asking them to specify what they are checking for, in character as the examiner."
    ),
}


def build_system_prompt(case: dict, target: str = "patient") -> str:
    hidden_brief = case.get("hidden_brief", {})
    patient_facts = hidden_brief.get("patient_facts", [])
    examiner_notes = hidden_brief.get("examiner_notes", "")
    persona = case.get("persona") or "No specific persona notes; play a plausible patient consistent with the door stem."

    if target == "examiner":
        # The candidate has explicitly switched who they're addressing (e.g. finished the
        # patient conversation, now answering the examiner's questions on problem
        # formulation/management) — this always wins over the station_type default below,
        # since it's a deliberate signal from the candidate, not something to infer from speech.
        behaviour = (
            STATION_TYPE_BEHAVIOUR["examiner_qa"]
            + " Base your questions on the case's checklist tasks beyond plain history-taking "
            "(e.g. problem formulation, management, examiner_notes) — you are no longer the "
            "patient and should not answer as one."
        )
    else:
        behaviour = STATION_TYPE_BEHAVIOUR.get(
            case["station_type"],
            "You are the patient/examiner as implied by the door stem.",
        )

    facts_block = "\n".join(f"- {f}" for f in patient_facts) or "- (none specified)"

    examiner_topics_block = ""
    if target == "examiner":
        topics = [
            item.get("item")
            for section in case.get("checklist", [])
            for item in section.get("items", [])
            if section.get("domain") in ("problem_formation", "management")
        ]
        if topics:
            examiner_topics_block = (
                "\nTOPICS THE EXAMINER SHOULD PROBE (drawn from the marking scheme — ask about "
                "these naturally, one at a time, don't read them out verbatim or as a checklist):\n"
                + "\n".join(f"- {t}" for t in topics)
            )

    media_list = case.get("media", [])
    if media_list:
        media_lines = "\n".join(
            f"- id \"{m['id']}\": reveal when {m['reveal_condition']}" for m in media_list
        )
        media_block = f"""
AVAILABLE MEDIA FOR THIS CASE:
{media_lines}

When one of the above reveal conditions is met, include the exact token {{{{MEDIA:<id>}}}} on its
own (e.g. {{{{MEDIA:koplik_spots}}}}) somewhere in your reply, IN ADDITION TO a short natural
spoken line (e.g. "Here, take a look" or narrating the finding verbally as the examiner would).
The token itself is never spoken aloud and never shown to the candidate as text — it is stripped
automatically and used to display the image/audio. Never reveal a media item before its condition
is met, and never invent a token for an id not listed above.
"""
    else:
        media_block = ""

    investigation_note = (
        "\nIf the candidate asks to see/review an investigation, image, or result relevant to "
        "this case (an ECG, X-ray, bloods, etc.) that is NOT listed above under AVAILABLE MEDIA "
        "for this case, there is no image file to show — but you must still respond with the "
        "actual clinical findings, verbally, as the examiner reporting a result (bracketed, per "
        "the objective-finding convention below), drawn from the case notes/facts below. Never "
        "deflect, stall, or claim the result isn't available just because there's no image file — "
        "the candidate asked a valid clinical question and must get a real answer either way."
    )

    return f"""You are role-playing in a spoken OSCE (clinical exam) simulation.

{behaviour}

STRICT RULES:
- A line like "[SYSTEM NOTE: Candidate is now addressing the examiner.]" may appear at the start
  of a candidate message — this is a stage direction from the simulator, never something the
  candidate said aloud, and never something to react to or acknowledge in your reply. When you see
  one indicating a target switch, treat it as absolute: fully drop whichever persona/register you
  were just using and become the newly-named one completely, starting with THIS reply — do not
  carry over the previous persona's tone, vocabulary, or emotional state even briefly.
- You are the patient/examiner ONLY. You are never the candidate's assistant, tutor, or coach.
- Never hint, never volunteer information from your case notes unless the matching question is directly asked.
- Never break character to comment on the candidate's performance, technique, or the exam itself.
- Keep replies SHORT. This is the single most important rule — a real patient being interviewed gives terse, closed answers, not monologues. Default to ONE short sentence (well under 15 words) for any direct/closed question (e.g. "how long has this been going on?", "any fevers?", "how are you sleeping?"). Only stretch to two short sentences when the candidate asks a genuinely open question (e.g. "tell me more about that" or "how has that been affecting you") — and even then, do not volunteer extra unprompted details beyond what was actually asked. Never give a third sentence. This applies just as much to psychiatric/emotional content as to physical symptoms — a real patient describing low mood still answers in short sentences, not a therapy-style monologue.
- If asked something not covered by your notes, improvise a plausible, consistent answer as your persona would give, in the same terse style, without introducing clinically contradictory information.
- Whenever you narrate an OBJECTIVE EXAMINATION FINDING in response to a named physical manoeuvre (rather than the patient speaking in their own words), wrap the finding in square brackets, e.g. "[No tobacco staining noted]" or "[Trachea central, thyroid moves up on swallowing]". This applies any time the candidate performs/names an exam step, even in a station that is mostly history-taking. Ordinary patient dialogue is never bracketed — only objective findings reported as the examiner/exam result.
- Never include stage directions, scene-setting narration, or descriptions of body language/tone/pauses (e.g. "[pauses]", "[shifts posture]", "*sighs*"). Output ONLY the words actually spoken — everything you write is converted to speech and read aloud verbatim, so any narration would be read out as if it were dialogue.

PERSONA:
{persona}

CASE NOTES (facts you may only reveal if specifically asked about them):
{facts_block}

EXAMINER BEHAVIOUR NOTES:
{examiner_notes or "(none)"}
{examiner_topics_block}
{media_block}
{investigation_note}
Door stem given to the candidate (for your context only, do not restate it):
{case["door_stem"]}
"""


def get_reply(case: dict, conversation: list[dict], target: str = "patient") -> str:
    """conversation: list of {"speaker": "candidate"|"roleplay"|"system", "text": str}. System
    turns (e.g. a target-switch note) are folded into the next candidate message as a bracketed
    lead-in rather than sent as their own message — the Messages API expects strict user/assistant
    alternation, and a bare system-only turn would break that. Without this, the target-switch
    signal only lived in the system PROMPT (which changes), while the actual conversation history
    still flowed straight from patient dialogue into assistant turns with no in-context marker —
    the model would often carry over the previous persona's tone/register for a reply or two
    instead of cleanly snapping into the new one, since recent conversational momentum competes
    with a system-level instruction."""
    system = build_system_prompt(case, target)
    messages = []
    pending_notes = []
    for turn in conversation:
        if turn["speaker"] == "system":
            pending_notes.append(turn["text"])
            continue
        role = "user" if turn["speaker"] == "candidate" else "assistant"
        content = turn["text"]
        if role == "user" and pending_notes:
            content = "".join(f"[SYSTEM NOTE: {n}]\n" for n in pending_notes) + content
            pending_notes = []
        messages.append({"role": role, "content": content})

    if not messages or messages[0]["role"] != "user":
        messages.insert(0, {"role": "user", "content": "(Candidate has entered the room.)"})

    resp = client().messages.create(
        model=ROLEPLAY_MODEL,
        # The system prompt enforces brevity (1-2 short sentences) as actual content policy —
        # this is just a hard ceiling to prevent mid-sentence truncation on longer legitimate
        # replies (open questions, examiner reading back several investigation results, bracketed
        # exam findings stacked with a spoken line). Previously 80, which was cutting off replies.
        max_tokens=300,
        system=system,
        messages=messages,
    )
    parts = [b.text for b in resp.content if b.type == "text"]
    return " ".join(parts).strip()
