"""
Predictive response cache: the 2.5-minute door-stem reading window is free latency budget, so we
spend it pre-generating (text + audio) answers to the most predictable questions a candidate will
ask — derived from hidden_brief.patient_facts plus the obvious opening question — each with
several natural phrasing variants. A live question that fuzzy-matches one of these gets served
instantly (no LLM call, no TTS call); anything that doesn't match falls through to the normal
live roleplay path unchanged. Answers are generated with the same terse/closed-form rules as the
live model, so this never "gives away" more than asking would.

Deliberately scoped to target == "patient" only (see main.py) — examiner exchanges are more
open-ended Q&A where caching genuinely predictable phrasing is less meaningful.
"""
import logging
import re

from anthropic import Anthropic

from app.config import ANTHROPIC_API_KEY, ROLEPLAY_MODEL
from app.db import get_case_qa_cache, set_case_qa_cache

logger = logging.getLogger("osce.qa_cache")

_client = None

# How similar an incoming question needs to be (word-overlap Jaccard) to a cached variant before
# we trust the cached answer instead of calling the live model. Tuned conservatively high since a
# wrong cache hit (answering the wrong question confidently) is worse than an unnecessary live
# call — err toward falling through when in doubt.
MATCH_THRESHOLD = 0.6


def client() -> Anthropic:
    global _client
    if _client is None:
        _client = Anthropic(api_key=ANTHROPIC_API_KEY)
    return _client


QA_CACHE_TOOL = {
    "name": "submit_qa_cache",
    "description": "Submit a bank of predictable question/answer pairs for this OSCE case.",
    "input_schema": {
        "type": "object",
        "properties": {
            "qa_pairs": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "question_variants": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "3-6 natural ways a candidate might phrase this exact question",
                        },
                        "answer": {
                            "type": "string",
                            "description": "the patient's terse, closed-form answer — same brevity rules as live roleplay: one short sentence for a closed question",
                        },
                    },
                    "required": ["question_variants", "answer"],
                },
            }
        },
        "required": ["qa_pairs"],
    },
}

SYSTEM_PROMPT = """You pre-generate a bank of the most PREDICTABLE question/answer pairs for an
upcoming OSCE station, so common questions can be answered instantly instead of waiting on a live
model call. Base this on:
1. Each fact in hidden_brief.patient_facts — one QA pair per fact, phrased as the direct question
   that would elicit it.
2. The obvious opening question ("what brings you in today" / "how can I help") — answer with the
   presenting complaint consistent with the door stem, briefly.
3. A handful of other closed questions that are near-certain to come up early given the door stem
   (e.g. basic demographics, straightforward yes/no screening questions clearly implied by the
   presentation) — but do NOT invent facts not already implied by the door stem or hidden_brief.

For each pair, give 3-6 natural phrasing VARIANTS a candidate might actually say out loud (different
word choices, more/less formal, with/without filler words) — this is what live speech gets matched
against, so cover realistic variety, not just one phrasing repeated with tiny tweaks.

Answers must follow the EXACT same terse, closed-form style as live roleplay: one short sentence
(well under 15 words) for a closed question, never a paragraph, never volunteering more than asked.
Do not include stage directions, brackets, or media tokens — plain spoken dialogue only.

You must respond by calling the `submit_qa_cache` tool exactly once."""


def generate_qa_pairs(case: dict) -> list[dict]:
    persona = case.get("persona") or "No specific persona notes."
    facts = case.get("hidden_brief", {}).get("patient_facts", [])
    facts_block = "\n".join(f"- {f}" for f in facts) or "- (none specified)"

    user_content = (
        f"Door stem: {case['door_stem']}\n\n"
        f"Persona: {persona}\n\n"
        f"Hidden patient facts (one QA pair per fact):\n{facts_block}"
    )

    resp = client().messages.create(
        model=ROLEPLAY_MODEL,
        max_tokens=2000,
        system=SYSTEM_PROMPT,
        tools=[QA_CACHE_TOOL],
        tool_choice={"type": "tool", "name": "submit_qa_cache"},
        messages=[{"role": "user", "content": user_content}],
    )

    for block in resp.content:
        if block.type == "tool_use" and block.name == "submit_qa_cache":
            return block.input.get("qa_pairs", [])
    return []


_STOPWORDS = {
    "have", "has", "had", "you", "your", "yours", "i", "my", "me", "is", "are", "was", "were",
    "do", "does", "did", "the", "a", "an", "of", "to", "in", "on", "at", "for", "and", "or",
    "but", "how", "what", "when", "where", "why", "who", "which", "can", "could", "would",
    "will", "shall", "should", "about", "with", "that", "this", "these", "those", "been",
    "being", "be", "any", "all", "some", "there", "here", "then", "than", "just", "get", "got",
}


def _stem(word: str) -> str:
    # Crude suffix stripping (no real morphology) — good enough to fold "smoke"/"smoker"/
    # "smoking" or "period"/"periods" together for matching purposes, not linguistically exact.
    for suffix in ("ing", "ers", "er", "es", "ed", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)]
    return word


def _keywords(text: str) -> set[str]:
    words = re.findall(r"[a-z]{3,}", text.lower())
    return {_stem(w) for w in words if w not in _STOPWORDS}


def _similarity(a_words: set[str], b_words: set[str]) -> float:
    if not a_words or not b_words:
        return 0.0
    return len(a_words & b_words) / len(a_words | b_words)


def match_question(user_text: str, qa_cache: list[dict]) -> dict | None:
    """Returns the best-matching cache entry if it clears MATCH_THRESHOLD, else None."""
    if not qa_cache:
        return None
    query_words = _keywords(user_text)
    if not query_words:
        return None

    best_score = 0.0
    best_entry = None
    for entry in qa_cache:
        for variant in entry.get("question_variants", []):
            score = _similarity(query_words, _keywords(variant))
            if score > best_score:
                best_score = score
                best_entry = entry

    if best_entry and best_score >= MATCH_THRESHOLD:
        return best_entry
    return None


async def ensure_qa_cache(case: dict, voice_id: str, synthesize_audio: bool = True) -> list[dict]:
    """Returns the case's QA cache, generating + synthesizing audio for it if this is the first
    time this case has been used. Safe to call every session start — cheap no-op after the first
    time for a given case.

    synthesize_audio=False (text-only/voice-disabled sessions) still builds and caches the text
    Q&A pairs — that's what lets a cache hit skip the live roleplay LLM call entirely, which
    matters for latency regardless of voice — it just skips the ElevenLabs TTS spend, since that
    audio would never be played."""
    cached = get_case_qa_cache(case["id"])
    if cached is not None:
        return cached

    from app import voice as voice_module
    import base64

    try:
        qa_pairs = generate_qa_pairs(case)
    except Exception:
        logger.exception("QA cache generation failed for case %s", case["id"])
        return []

    entries = []
    for pair in qa_pairs:
        answer = pair.get("answer", "").strip()
        variants = pair.get("question_variants", [])
        if not answer or not variants:
            continue
        entry = {"question_variants": variants, "answer": answer}
        if synthesize_audio:
            try:
                audio_bytes = await voice_module.text_to_speech(answer, voice_id=voice_id)
                entry["audio_b64"] = base64.b64encode(audio_bytes).decode("ascii")
                entry["mime"] = "audio/mpeg"
            except Exception:
                logger.exception("QA cache TTS pre-synthesis failed for one entry; leaving text-only")
        entries.append(entry)

    try:
        set_case_qa_cache(case["id"], entries)
    except Exception:
        logger.exception("Failed to persist QA cache for case %s", case["id"])

    logger.info("Built QA cache for case %s: %d entries", case["id"], len(entries))
    return entries
