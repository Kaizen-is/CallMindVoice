"""
Voice-isolation sidecar: Inworld Voice Isolator (inworld-voice-isolation, Apache-2.0) behind a small
HTTP API, for VOICE_ISOLATION_URL.

    POST /isolate   multipart `file` (a 16-bit or float mono/stereo WAV, any rate) → the isolated voice,
                    a 16-bit mono WAV at the input's rate and length.
                    Headers: x-processing-ms, x-rtf (processing time / audio length), x-model.
    GET  /health    {"ok": true, "model", "mode", "device", "threads"}

It runs apart from the backend because it needs PyTorch. The model is loaded once at start and
shared by all requests (one at a time: PyTorch on the CPU is not made faster by parallel calls).

Setup (docs/audio-technologies.md), from the repository root:

    py -3.12 -m venv .voice-isolator/venv
    .voice-isolator/venv/Scripts/python -m pip install torch torchaudio --index-url https://download.pytorch.org/whl/cpu
    .voice-isolator/venv/Scripts/python -m pip install inworld-voice-isolation fastapi uvicorn python-multipart
    .voice-isolator/venv/Scripts/python backend/tools/voice_isolator_sidecar.py     # 127.0.0.1:8095

The weights (inworld/voice-isolator on Hugging Face) download on first start and are checksum-checked.
Env: VOICE_ISOLATOR_PORT (8095), VOICE_ISOLATION_MODE (offline | streaming), VOICE_ISOLATION_DEVICE
(cpu), VOICE_ISOLATOR_THREADS (torch threads, default 4).

The model keeps the foreground (dominant) voice; it is not a speaker selector.
"""

import asyncio
import io
import os
import time

import numpy as np
import soundfile as sf
import torch
import uvicorn
from fastapi import FastAPI, File, UploadFile
from fastapi.responses import JSONResponse, Response
from inworld import voice_isolation

MODE = os.environ.get("VOICE_ISOLATION_MODE", "offline")
DEVICE = os.environ.get("VOICE_ISOLATION_DEVICE", "cpu")
THREADS = int(os.environ.get("VOICE_ISOLATOR_THREADS", "4"))
MAX_SECONDS = 120

torch.set_num_threads(THREADS)
app = FastAPI()
_lock = asyncio.Lock()
_isolator: voice_isolation.VoiceIsolator | None = None


def isolator() -> voice_isolation.VoiceIsolator:
    global _isolator
    if _isolator is None:
        kwargs = {"lookahead_frames": 2} if MODE == "streaming" else {}
        _isolator = voice_isolation.VoiceIsolator("inworld/voice-isolator", device=DEVICE, mode=MODE, **kwargs)
    return _isolator


def model_name() -> str:
    return "voice-isolator-v1-realtime" if MODE == "streaming" else "voice-isolator-v1"


@app.get("/health")
async def health() -> JSONResponse:
    return JSONResponse(
        {"ok": True, "model": model_name(), "mode": MODE, "device": DEVICE, "threads": THREADS,
         "loaded": _isolator is not None}
    )  # fmt: skip


@app.post("/isolate")
async def isolate(file: UploadFile = File(...)) -> Response:  # noqa: B008
    try:
        samples, rate = sf.read(io.BytesIO(await file.read()), dtype="float32", always_2d=True)
    except Exception as err:  # noqa: BLE001
        return JSONResponse({"error": f"unreadable_audio: {err}"}, status_code=415)
    mono = samples.mean(axis=1)
    if not len(mono):
        return JSONResponse({"error": "empty_audio"}, status_code=400)
    if len(mono) / rate > MAX_SECONDS:
        return JSONResponse({"error": "too_long"}, status_code=413)
    async with _lock:
        started = time.perf_counter()
        voice = await asyncio.to_thread(isolator().isolate, mono, rate)
        ms = (time.perf_counter() - started) * 1000
    out = io.BytesIO()
    sf.write(out, np.clip(np.asarray(voice, dtype=np.float32), -1, 1), rate, format="WAV", subtype="PCM_16")
    return Response(
        out.getvalue(),
        media_type="audio/wav",
        headers={
            "x-processing-ms": f"{ms:.0f}",
            "x-rtf": f"{ms / 1000 / (len(mono) / rate):.3f}",
            "x-model": model_name(),
        },
    )


if __name__ == "__main__":
    isolator()  # load (and on first run download) the model before the first request
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("VOICE_ISOLATOR_PORT", "8095")))
