"""
A short spoken sample for each speech-to-speech voice (Models › STS), as the Voices page has for the
TTS voices. gemini-4-live itself says the line (a text turn, reply language pinned to uz-UZ), so the
sample sounds as the voice will in a Playground call. Made once per voice, kept in
data/sts-samples/<voice>.wav with what the model said (<voice>.json); a sample whose words wander from
the line is made again once (when Google sends its transcript;
it usually does not for a reply to a text turn).

The lines are the Voices page's (src/app/app/models/voices/voices.tsx `SAMPLES`), a different one per voice.
"""

import asyncio
import base64
import contextlib
import difflib
import json
import logging
import re
import time
from pathlib import Path
from typing import Any

import websockets

from app.config import get_settings
from app.speech.sts_voices import STS_VOICES
from app.speech.tts import pcm_to_wav
from app.sts import MODEL, StsError, live_connect
from app.usage_log import UsageEntry, record_usage

log = logging.getLogger("callmind.sts.samples")

SAMPLES = (
    "Assalomu alaykum! Sizga qanday yordam bera olaman?",
    "Buyurtmangiz ertaga soat o‘n birda yetkaziladi.",
    "Shifokor qabuliga yozilish uchun ismingiz va telefon raqamingizni ayting.",
    "To‘lov muddati yigirma beshinchi noyabr kuni tugaydi.",
    "Kechirasiz, operatorimiz hozir band, birozdan so‘ng sizga qo‘ng‘iroq qilamiz.",
    "Biz dushanbadan jumagacha, ertalab to‘qqizdan kechki oltigacha ishlaymiz.",
    "Hisobingizda o‘n ikki ming so‘m mablag‘ qoldi.",
    "Qo‘ng‘irog‘ingiz uchun rahmat, kuningiz xayrli o‘tsin!",
)
OUT_RATE = 24000
SAMPLE_TIMEOUT_S = 30.0
CLOSE_ENOUGH = 0.7  # word similarity between the line and what the model said
READER = (
    "You are recording a short voice sample. Read the user's text aloud exactly as written, word for word, "
    "in Uzbek, in a warm, clear call-centre voice. Do not add, answer, translate or comment on anything."
)

_locks: dict[str, asyncio.Lock] = {}


def sample_dir() -> Path:
    return get_settings().callmind_data_dir / "sts-samples"


def sample_text(voice_id: str) -> str:
    ids = [v["id"] for v in STS_VOICES]
    return SAMPLES[ids.index(voice_id) % len(SAMPLES)] if voice_id in ids else SAMPLES[0]


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower().replace("‘", "").replace("'", "").replace("ʻ", ""))


def close_enough(line: str, said: str) -> bool:
    """The words match the line, and nothing much was added (one sample once opened with a phrase of its own)."""
    a, b = _words(line), _words(said)
    return difflib.SequenceMatcher(None, a, b).ratio() >= CLOSE_ENOUGH and len(b) <= len(a) * 1.25 + 1


def _setup(voice: str) -> dict[str, Any]:
    return {
        "setup": {
            "model": f"models/{MODEL}",
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}, "languageCode": "uz-UZ"},
            },
            "systemInstruction": {"parts": [{"text": READER}]},
            "outputAudioTranscription": {},
        }
    }


async def _speak(voice: str, text: str) -> tuple[bytes, str]:
    """The voice saying `text`: 24 kHz PCM and the model's own transcript of it."""
    ws = await live_connect(_setup(voice))
    pcm, said = bytearray(), ""
    try:
        await ws.send(
            json.dumps(
                {
                    "clientContent": {
                        "turns": [{"role": "user", "parts": [{"text": f"Read aloud: {text}"}]}],
                        "turnComplete": True,
                    }
                }
            )
        )
        deadline = time.monotonic() + SAMPLE_TIMEOUT_S
        while time.monotonic() < deadline:
            message = json.loads(await asyncio.wait_for(ws.recv(), max(0.1, deadline - time.monotonic())))
            content = message.get("serverContent") or {}
            said += (content.get("outputTranscription") or {}).get("text") or ""
            for part in (content.get("modelTurn") or {}).get("parts") or []:
                data = (part.get("inlineData") or {}).get("data")
                if data:
                    pcm += base64.b64decode(data)
            if content.get("turnComplete"):
                break
    except (TimeoutError, websockets.ConnectionClosed) as err:
        raise StsError("sts_sample_failed", str(err)[:200]) from err
    finally:
        with contextlib.suppress(Exception):
            await ws.close()
    if not pcm:
        raise StsError("sts_sample_failed", "no audio")
    return bytes(pcm), said.strip()


async def sample(voice: str, tenant_id: str | None = None) -> bytes:
    """The voice's sample as WAV, made the first time it is asked for."""
    folder = sample_dir()
    wav_path = folder / f"{voice}.wav"
    if wav_path.exists():
        return wav_path.read_bytes()
    lock = _locks.setdefault(voice, asyncio.Lock())
    async with lock:
        if wav_path.exists():
            return wav_path.read_bytes()
        text = sample_text(voice)
        t0 = time.perf_counter()
        pcm, said = await _speak(voice, text)
        tries = 1
        # Google sends no transcript for a reply to a text turn; when it does, a wandering sample is made again.
        if said and not close_enough(text, said):
            log.info("[sts] sample for %s wandered (%r); once more", voice, said[:120])
            pcm, said = await _speak(voice, text)
            tries = 2
        folder.mkdir(parents=True, exist_ok=True)
        tmp = folder / f"{voice}.wav.tmp"
        tmp.write_bytes(pcm_to_wav(pcm, OUT_RATE))
        tmp.replace(wav_path)
        (folder / f"{voice}.json").write_text(
            json.dumps({"text": text, "said": said, "tries": tries, "model": MODEL}, ensure_ascii=False),
            encoding="utf-8",
        )
        record_usage(
            UsageEntry(
                kind="sts",
                engine="gemini_live_sts",
                model=MODEL,
                ms=(time.perf_counter() - t0) * 1000,
                ok=True,
                audio_ms=len(pcm) / (OUT_RATE * 2) * 1000,
                cost_usd=None,
                tenant_id=tenant_id,
            )
        )
        return wav_path.read_bytes()


def made(voice: str) -> dict[str, Any] | None:
    """What the model said in the voice's sample, once it exists."""
    path = sample_dir() / f"{voice}.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None
