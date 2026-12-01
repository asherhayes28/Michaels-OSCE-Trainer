from pathlib import Path

from pypdf import PdfReader


def extract_text(path: Path) -> str:
    if path.suffix.lower() == ".pdf":
        reader = PdfReader(str(path))
        return "\n".join(page.extract_text() or "" for page in reader.pages)
    return path.read_text(errors="ignore")


def load_all_texts(directory: Path, suffixes=(".pdf", ".txt", ".md")) -> list[tuple[str, str]]:
    """Returns list of (filename, text) for every matching file in directory."""
    out = []
    if not directory.exists():
        return out
    for path in sorted(directory.iterdir()):
        if path.suffix.lower() in suffixes:
            try:
                out.append((path.name, extract_text(path)))
            except Exception as e:
                print(f"WARNING: failed to read {path.name}: {e}")
    return out
