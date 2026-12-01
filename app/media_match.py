"""
Post-generation media matching: runs AFTER a case's clinical content is fully generated, so
content generation stays voice/communication-first and never contorts a case to fit available
media. This searches both the small hand-curated manifest (media/manifest.json) and the large
personal vault index (app.vault_media) for keyword candidates, then asks a cheap model call to
confirm whether any candidate is a genuinely specific, confident match — erring toward "none".

Returns case["media"] entries using the same {"id", "reveal_condition"} shape either way; ids
from the vault are prefixed "vault_" (see app.vault_media._slugify) so app.media_library and
app.main can tell the two sources apart when resolving to a URL.
"""
from anthropic import Anthropic

from app.media_library import load_manifest
from app.vault_media import search as vault_search
from pipeline.pipeline_config import ANTHROPIC_API_KEY, GENERATION_MODEL

_client = None


def client() -> Anthropic:
    global _client
    if _client is None:
        _client = Anthropic(api_key=ANTHROPIC_API_KEY)
    return _client


MATCH_TOOL = {
    "name": "submit_media_match",
    "description": "Decide whether a candidate media item is a genuinely relevant match for this case.",
    "input_schema": {
        "type": "object",
        "properties": {
            "match_found": {"type": "boolean"},
            "id": {"type": "string", "description": "the matching candidate's id, if match_found"},
            "reveal_condition": {
                "type": "string",
                "description": "plain-language condition for when the roleplay model should reveal it, e.g. 'candidate asks to inspect the rash'",
            },
        },
        "required": ["match_found"],
    },
}

SYSTEM_PROMPT = """You decide whether a candidate reference image is a genuinely relevant, clinically
specific match for an OSCE case — to be shown to the candidate mid-station if they perform the
right examination/question. Only confirm a match if a candidate's label clearly and specifically
corresponds to a finding this case's presentation would classically show (e.g. the case involves
a rash and a candidate is literally that rash; the case involves a murmur and a candidate is
literally that murmur/heart sound). Err strongly toward match_found=false — a generic anatomy
diagram, a loosely related topic, or an uncertain guess should all be rejected. Most cases should
have no match at all; that is the expected, correct outcome most of the time.

You must respond by calling the `submit_media_match` tool exactly once.
"""


def find_media_for_case(case: dict, limit: int = 20) -> list[dict]:
    query_parts = [case.get("domain", ""), case.get("door_stem", "")]
    for section in case.get("checklist", []):
        for item in section.get("items", []):
            query_parts.append(item.get("item", ""))
    query = " ".join(query_parts)

    manifest = load_manifest()
    manifest_candidates = [
        {"id": mid, "label": entry["caption"]} for mid, entry in manifest.items()
    ]
    vault_candidates = [{"id": e["id"], "label": e["label"]} for e in vault_search(query, limit=limit)]
    candidates = manifest_candidates + vault_candidates
    if not candidates:
        return []

    candidate_lines = "\n".join(f"- {c['id']}: {c['label']}" for c in candidates)
    user_content = (
        f"CASE DOMAIN: {case.get('domain')}\n"
        f"CASE DOOR STEM: {case.get('door_stem')}\n\n"
        f"CANDIDATE IMAGES/AUDIO (id: label):\n{candidate_lines}\n\n"
        "Is any of these a genuinely specific, confident match for a finding this case could show?"
    )

    resp = client().messages.create(
        model=GENERATION_MODEL,
        max_tokens=300,
        system=SYSTEM_PROMPT,
        tools=[MATCH_TOOL],
        tool_choice={"type": "tool", "name": "submit_media_match"},
        messages=[{"role": "user", "content": user_content}],
    )

    for block in resp.content:
        if block.type == "tool_use" and block.name == "submit_media_match":
            result = block.input
            if not result.get("match_found"):
                return []
            matched_id = result.get("id")
            if matched_id not in {c["id"] for c in candidates}:
                return []
            return [
                {
                    "id": matched_id,
                    "reveal_condition": result.get(
                        "reveal_condition", "candidate asks to see/examine the relevant finding"
                    ),
                }
            ]

    return []
