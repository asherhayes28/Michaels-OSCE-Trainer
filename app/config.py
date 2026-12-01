import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
ELEVENLABS_API_KEY = os.environ.get("ELEVENLABS_API_KEY", "")

ROLEPLAY_MODEL = os.environ.get("ROLEPLAY_MODEL", "claude-sonnet-5")
GRADING_MODEL = os.environ.get("GRADING_MODEL", "claude-sonnet-5")

ELEVENLABS_VOICE_ID = os.environ.get("ELEVENLABS_VOICE_ID", "21m00Tcm4TlvDq8ikWAM")

DB_PATH = BASE_DIR / os.environ.get("DB_PATH", "data/osce.db")
CASES_DIR = BASE_DIR / "cases"
CHECKLISTS_DIR = BASE_DIR / "checklists"
MEDIA_DIR = BASE_DIR / "media"
# Optional: an Obsidian vault's image folder (served read-only). Unset = no vault images.
VAULT_MEDIA_DIR = Path(os.environ.get("VAULT_MEDIA_DIR") or BASE_DIR / "vault" / "Media" / "Images")

WRAP_UP_PHRASES = [
    "that concludes my assessment",
    "that concludes the assessment",
    "that concludes my history",
    "that's the end of my assessment",
    "i've concluded my assessment",
]
