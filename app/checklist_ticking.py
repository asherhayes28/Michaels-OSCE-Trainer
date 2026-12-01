"""
LLM-verified Checklist Helper ticking — runs once after every candidate utterance, in the
background, so it never adds latency to the roleplay reply loop (same pattern as the QA cache
build and the checklist re-match: fire-and-forget, push the result over the websocket when done).

Replaces the earlier approach once the first verification lands: a client-side keyword-substring
match against the running transcript, which could never un-tick a false positive (it only ever
accumulated) and ticked on any incidental word overlap regardless of context — e.g. the patient
saying "no" to a symptom still ticked that item. Re-verifying the FULL transcript fresh each turn
(rather than incrementally) fixes both: a stale/incorrect tick can be corrected, and context
(who said what, in response to what) actually gets weighed.
"""
import logging

from anthropic import Anthropic

from app.config import ANTHROPIC_API_KEY, ROLEPLAY_MODEL

logger = logging.getLogger("osce.checklist_ticking")

_client = None


def client() -> Anthropic:
    global _client
    if _client is None:
        _client = Anthropic(api_key=ANTHROPIC_API_KEY)
    return _client


TICK_TOOL = {
    "name": "submit_ticked_items",
    "description": "Report which checklist items have been genuinely addressed so far in the transcript.",
    "input_schema": {
        "type": "object",
        "properties": {
            "ticked_items": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Exact verbatim text of each item that has been clearly and specifically addressed so far — copied character-for-character from the input list.",
            }
        },
        "required": ["ticked_items"],
    },
}

SYSTEM_PROMPT = """You verify which items from an OSCE checklist have genuinely been addressed by
the candidate so far, based on the transcript of a live spoken station.

Rules:
- An item is "ticked" only if the candidate has CLEARLY and SPECIFICALLY covered it — asking the
  relevant question, performing/naming the relevant action, or the matter having been established
  in the conversation. A patient answering "no" to a direct question still counts as the candidate
  having asked it — ticking reflects whether the ground was covered, not whether the finding was
  positive.
- Do not tick an item on vague, generic, or coincidental word overlap with the transcript. The
  candidate must have actually engaged with that specific item's substance.
- Leave unaddressed items out of your response entirely — never guess or assume completion.
- Copy each ticked item's text back EXACTLY as given in the list, character-for-character (this
  drives exact string matching on the other end, not fuzzy matching).

You must respond by calling the `submit_ticked_items` tool exactly once. Return an empty list if
nothing has been clearly addressed yet.
"""


def flatten_leaf_items(items: list) -> list[str]:
    """Walks the recursive Item = str | {label, letter?, items?} schema and returns only the
    leaf text — intermediate section labels (e.g. "Symptom review") aren't independently
    checkable actions, they're just groupings; the frontend already ticks a parent when any of
    its children are ticked, so sending only leaves avoids asking the model to judge something
    that isn't really a discrete checklist action."""
    out = []
    for node in items:
        if isinstance(node, str):
            out.append(node)
            continue
        children = node.get("items") or []
        if children:
            out.extend(flatten_leaf_items(children))
        else:
            label = node.get("label")
            if label:
                out.append(label)
    return out


def verify_ticked_items(item_texts: list[str], transcript_text: str) -> list[str]:
    if not item_texts or not transcript_text.strip():
        return []

    items_block = "\n".join(f"- {t}" for t in item_texts)
    user_content = (
        f"CHECKLIST ITEMS:\n{items_block}\n\n"
        f"TRANSCRIPT SO FAR:\n{transcript_text}\n\n"
        "Which items have been clearly addressed?"
    )

    try:
        resp = client().messages.create(
            model=ROLEPLAY_MODEL,
            max_tokens=600,
            system=SYSTEM_PROMPT,
            tools=[TICK_TOOL],
            tool_choice={"type": "tool", "name": "submit_ticked_items"},
            messages=[{"role": "user", "content": user_content}],
        )
    except Exception:
        logger.exception("Checklist tick verification call failed")
        return []

    valid = set(item_texts)
    for block in resp.content:
        if block.type == "tool_use" and block.name == "submit_ticked_items":
            ticked = block.input.get("ticked_items", [])
            return [t for t in ticked if t in valid]
    return []
