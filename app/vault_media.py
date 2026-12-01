"""
Indexes the user's personal Obsidian clinical vault (a large, well-named collection of
anatomy/pathology/clinical images from years of med school study) as a second, much larger
media source alongside the small hand-curated media/manifest.json set.

Unlike the curated manifest, this is never inlined into a generation prompt (2500+ filenames
would dominate every request) — instead `search()` does simple keyword matching to produce a
short candidate list, and app.media_match asks a cheap model call to confirm a real match.
Served read-only, directly from the vault directory — never copied.
"""
import math
import re
from collections import Counter
from pathlib import Path

from app.config import VAULT_MEDIA_DIR

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".avif"}

# Filenames starting with a 4-digit year are exam/question-bank screenshots (e.g.
# "2021GITBTQ10.PNG"), not standalone clinical reference images — exclude them.
YEAR_PREFIX_RE = re.compile(r"^\d{4}")

_index_cache: list[dict] | None = None
_doc_freq_cache: Counter | None = None


def _slugify(stem: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "_", stem).strip("_").lower()
    return f"vault_{s}"


def _humanize(stem: str) -> str:
    # De-camelcase ("ErythemaMarginatum1" -> "Erythema Marginatum 1") and clean separators.
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", stem)
    s = re.sub(r"(?<=[A-Za-z])(?=[0-9])", " ", s)
    s = re.sub(r"[_\-]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def build_index() -> list[dict]:
    global _index_cache, _doc_freq_cache
    if _index_cache is not None:
        return _index_cache

    entries = []
    if VAULT_MEDIA_DIR.exists():
        for path in sorted(VAULT_MEDIA_DIR.iterdir()):
            if path.suffix.lower() not in IMAGE_EXTENSIONS:
                continue
            if YEAR_PREFIX_RE.match(path.stem):
                continue
            label = _humanize(path.stem)
            label_words = _keywords(label)
            entries.append(
                {
                    "id": _slugify(path.stem),
                    "label": label,
                    "label_words": label_words,
                    "filename": path.name,
                }
            )
    _index_cache = entries
    _doc_freq_cache = Counter()
    for entry in entries:
        _doc_freq_cache.update(entry["label_words"])
    return entries


_STOPWORDS = {
    "the", "and", "with", "for", "this", "that", "his", "her", "she", "him", "patient",
    "presents", "presenting", "year", "old", "man", "woman", "boy", "girl", "history", "of",
    "a", "an", "to", "in", "on", "at", "is", "are", "has", "have", "had", "you", "your",
}


def _keywords(text: str) -> set[str]:
    words = re.findall(r"[a-zA-Z]{4,}", text.lower())
    return {w for w in words if w not in _STOPWORDS}


def search(query: str, limit: int = 20) -> list[dict]:
    """Keyword-overlap ranking weighted by inverse document frequency, so a precise match on a
    rare/specific term (e.g. "goitre") outranks a diagram that only shares common anatomical
    words (e.g. several "Neck Dissection ... Thyroid ..." entries) — good enough for a shortlist
    a model then verifies, not meant to be a real search engine."""
    index = build_index()  # ensures _doc_freq_cache is populated
    query_words = _keywords(query)
    if not query_words:
        return []

    n_docs = max(len(index), 1)
    scored = []
    for entry in index:
        overlap = query_words & entry["label_words"]
        if not overlap:
            continue
        score = sum(math.log(n_docs / (1 + _doc_freq_cache[w])) for w in overlap)
        scored.append((score, entry))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [entry for _, entry in scored[:limit]]


def get_entry_by_id(media_id: str) -> dict | None:
    for entry in build_index():
        if entry["id"] == media_id:
            return entry
    return None
