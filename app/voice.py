import re

import httpx

from app.config import ELEVENLABS_API_KEY, ELEVENLABS_VOICE_ID

STT_URL = "https://api.elevenlabs.io/v1/speech-to-text"
TTS_URL = "https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
REALTIME_TOKEN_URL = "https://api.elevenlabs.io/v1/single-use-token/realtime_scribe"

# Pool of this account's premade ElevenLabs voices, picked for natural conversational tone.
# Falls back to ELEVENLABS_VOICE_ID (.env) when a persona's age/gender can't be parsed, or a
# combination (e.g. elderly female) has no dedicated entry here.
VOICE_POOL = {
    ("child", "male"): "TX3LPaxmHKxFdv7VOQHJ",       # Liam
    ("child", "female"): "cgSgspJ2msm6clMCkdW9",      # Jessica
    ("young", "male"): "TX3LPaxmHKxFdv7VOQHJ",        # Liam
    ("young", "female"): "EXAVITQu4vr4xnSDxMaL",      # Sarah
    ("middle_aged", "male"): "nPczCjzI2devNBz1zQrb",  # Brian
    ("middle_aged", "female"): "XrExE9yKIg1WjnnlVkGX",  # Matilda
    ("old", "male"): "pqHfZKP75CvOlQylNhV4",          # Bill
    ("old", "female"): "Xb7hH8MSUJpSbSDYk0k2",        # Alice (closest available; no elderly-female voice in this account)
    ("unknown", "neutral"): "SAz9YHcvj6GT2YYXdXww",   # River
}

_AGE_WORD_RE = re.compile(r"\b(\d{1,3})\s*[-]?\s*(?:year|yo\b|y/?o\b|yrs?\b)", re.IGNORECASE)
_FEMALE_WORDS = re.compile(r"\b(woman|female|girl|she|her|mother|mrs\.?|ms\.?|miss)\b", re.IGNORECASE)
_MALE_WORDS = re.compile(r"\b(man|male|boy|he|him|his|father|mr\.?)\b", re.IGNORECASE)
_CHILD_WORDS = re.compile(r"\b(infant|toddler|child|newborn|neonate)\b", re.IGNORECASE)


def _age_bucket(age: int | None, has_child_word: bool) -> str:
    if has_child_word or (age is not None and age < 13):
        return "child"
    if age is None:
        return "young"
    if age < 40:
        return "young"
    if age < 65:
        return "middle_aged"
    return "old"


def pick_voice_id(persona: str, door_stem: str) -> str:
    """Best-effort match of the case's patient age/gender to an available voice. Parses the
    persona note first (more reliable, written specifically to describe the patient), falling
    back to the door stem if the persona doesn't mention age/gender."""
    text = f"{persona or ''} {door_stem or ''}"

    age_match = _AGE_WORD_RE.search(text)
    age = int(age_match.group(1)) if age_match else None
    has_child_word = bool(_CHILD_WORDS.search(text))

    is_female = bool(_FEMALE_WORDS.search(text))
    is_male = bool(_MALE_WORDS.search(text))
    if is_female and not is_male:
        gender = "female"
    elif is_male and not is_female:
        gender = "male"
    else:
        gender = None

    if gender is None:
        return ELEVENLABS_VOICE_ID

    bucket = _age_bucket(age, has_child_word)
    return VOICE_POOL.get((bucket, gender), ELEVENLABS_VOICE_ID)


NON_SPEECH_TAG_RE = re.compile(r"[\[(][^\])]{0,60}[\])]")


def _strip_non_speech_tags(text: str) -> str:
    """Scribe (like most ASR) tags background/non-speech audio events in brackets or parens —
    "[clicking]", "(background noise)", "[silence]", "(inaudible)" — rather than transcribing
    them as spoken words. Real spoken dialogue is never naturally bracketed, so it's safe to strip
    every such tag outright rather than trying to allow-list specific ones."""
    cleaned = NON_SPEECH_TAG_RE.sub(" ", text)
    return re.sub(r"\s{2,}", " ", cleaned).strip()


async def speech_to_text(audio_bytes: bytes, mime_type: str = "audio/webm",
                         model_id: str = "scribe_v1", keyterms: list[str] | None = None) -> str:
    """Send an audio blob to ElevenLabs Scribe STT, return transcribed text (non-speech event
    tags stripped — see _strip_non_speech_tags). `keyterms` (vocabulary biasing) needs a
    scribe_v2 model."""
    headers = {"xi-api-key": ELEVENLABS_API_KEY}
    ext = {"audio/mp4": "mp4", "audio/ogg": "ogg", "audio/wav": "wav", "audio/mpeg": "mp3"}.get(mime_type, "webm")
    files = {"file": (f"utterance.{ext}", audio_bytes, mime_type)}
    data = {"model_id": model_id}
    if keyterms:
        data["keyterms"] = keyterms  # httpx sends a list as a repeated form field
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(STT_URL, headers=headers, files=files, data=data)
        resp.raise_for_status()
        payload = resp.json()
        return _strip_non_speech_tags(payload.get("text", "").strip())


async def realtime_stt_token() -> str:
    """Single-use token (15 min, consumed on connect) letting the browser stream audio straight
    to ElevenLabs realtime STT without ever seeing the API key."""
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(REALTIME_TOKEN_URL, headers={"xi-api-key": ELEVENLABS_API_KEY})
        resp.raise_for_status()
        return resp.json()["token"]


async def text_to_speech(text: str, voice_id: str | None = None) -> bytes:
    """Return MP3 audio bytes for the given text via ElevenLabs TTS."""
    url = TTS_URL.format(voice_id=voice_id or ELEVENLABS_VOICE_ID)
    headers = {
        "xi-api-key": ELEVENLABS_API_KEY,
        "Content-Type": "application/json",
        "Accept": "audio/mpeg",
    }
    body = {
        "text": text,
        "model_id": "eleven_turbo_v2_5",  # noticeably better audio quality than flash; still low-latency
        "voice_settings": {"stability": 0.4, "similarity_boost": 0.75},
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(url, headers=headers, json=body)
        resp.raise_for_status()
        return resp.content
