"""
Media resolution: two sources merged behind one lookup.

1. media/manifest.json — a small, hand-curated, openly-licensed set (Wikimedia Commons, CDC
   PHIL) with full attribution, small enough to reference directly by id.
2. The user's personal Obsidian clinical vault (app.vault_media) — thousands of well-named
   images, too large to enumerate in a prompt, so it's matched via keyword search + a
   confirmation model call (see app.media_match) rather than referenced by id directly.

Both are revealed the same way: conditionally, by the roleplay model, mirroring how
hidden_brief facts are only revealed when asked.
"""
import json
from urllib.parse import quote

from app.config import MEDIA_DIR

_manifest_cache: dict | None = None


def load_manifest() -> dict:
    global _manifest_cache
    if _manifest_cache is None:
        manifest_path = MEDIA_DIR / "manifest.json"
        if manifest_path.exists():
            _manifest_cache = json.loads(manifest_path.read_text())
        else:
            _manifest_cache = {}
    return _manifest_cache


def resolve_media(media_id: str) -> dict | None:
    """Returns {"type", "url", "caption"} regardless of which source the id came from, or None
    if the id isn't found in either source."""
    manifest_entry = load_manifest().get(media_id)
    if manifest_entry is not None:
        return {
            "type": manifest_entry["type"],
            "url": f"/media/{manifest_entry['file']}",
            "caption": manifest_entry["caption"],
        }

    if media_id.startswith("vault_"):
        from app.vault_media import get_entry_by_id  # local import avoids a hard dependency for callers that only need the manifest

        vault_entry = get_entry_by_id(media_id)
        if vault_entry is not None:
            return {
                "type": "image",
                "url": f"/vault-media/{quote(vault_entry['filename'])}",
                "caption": vault_entry["label"],
            }

    return None
