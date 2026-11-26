"""
Speech enhancement (noise, not voices): DeepFilterNet3, through its official command-line build
(`deep-filter`, v0.5.6, MIT or Apache-2.0, https://github.com/Rikorose/DeepFilterNet). Lab only.

DEEPFILTER_BIN points at the executable; unset → the stage reports "unavailable". The model works
at 48 kHz: other rates are converted to 48 kHz for it and the result is returned at 48 kHz (a
16 kHz input stays limited to 8 kHz of sound; the stage notes say so).
DEEPFILTER_ATTEN_DB (default 18) caps how far the noise is pushed down; 100 = no cap. A cap keeps
some room sound and avoids the "underwater" sound of full suppression.

Why lab only: measured 26 Nov on benchmarks/stt-uz with the local Zipformer
(docs/audio-resource-requirements.md), word errors went UP with fan noise (29.5% → 45.5%; 31.8%
with the 18 dB cap) and babble (52.3% → 81.8%; 59.1% capped), down only for hiss with the cap
(22.7% → 15.9%); after Nearfield it made things worse too. It does not remove other voices.
"""

import asyncio
import logging
import subprocess
import tempfile
import time
from pathlib import Path

import numpy as np

from app.audio.dsp import level_db, resample, to_wav
from app.audio.types import StageResult
from app.env import env
from app.speech.wav import decode_wav

log = logging.getLogger("callmind.audio.enhancement")

RATE = 48000
TIMEOUT_S = 120


def binary() -> Path | None:
    raw = env("DEEPFILTER_BIN").strip()
    if not raw:
        return None
    p = Path(raw)
    return p if p.is_file() else None


def atten_db() -> float:
    try:
        return min(100.0, max(0.0, float(env("DEEPFILTER_ATTEN_DB", "18"))))
    except ValueError:
        return 18.0


def describe() -> dict:
    return {
        "id": "deepfilternet3",
        "model": "DeepFilterNet3 (deep-filter 0.5.6)",
        "nativeRates": [RATE],
        "available": binary() is not None,
        "attenDb": atten_db(),
    }


async def enhance(samples: np.ndarray, sample_rate: int) -> tuple[np.ndarray, StageResult]:
    stage = StageResult(
        "enhancement",
        "unavailable",
        provider="deepfilternet3",
        model="DeepFilterNet3",
        sample_rate_in=sample_rate,
        sample_rate_out=sample_rate,
        level_in_db=level_db(samples),
    )
    exe = binary()
    if exe is None:
        stage.error = "not_configured"
        return samples, stage
    t = time.perf_counter()
    try:
        x = samples if sample_rate == RATE else resample(samples, sample_rate, RATE)
        # A worker thread, not asyncio's subprocess API: that needs a loop that supports
        # subprocesses, which uvicorn's reload mode on Windows does not.
        out, rate = await asyncio.to_thread(_run, exe, x)
        out = np.concatenate([out[: len(x)], np.zeros(max(0, len(x) - len(out)), np.float32)])  # time-aligned
        stage.notes.append(f"noise cap {atten_db():.0f} dB")
        if sample_rate < rate:
            # A narrower input has no band up there to restore: hand it back at its own rate.
            out = resample(out, rate, sample_rate)[: len(samples)]
            stage.notes.append(f"run at {rate} Hz, returned at {sample_rate} Hz (no band added)")
            rate = sample_rate
        stage.status = "ran"
        stage.sample_rate_out = rate
        stage.level_out_db = level_db(out)
        stage.ms = (time.perf_counter() - t) * 1000
        return out.astype(np.float32), stage
    except Exception as err:  # noqa: BLE001
        stage.status, stage.error = "failed", (str(err) or type(err).__name__)[:200]
        stage.ms = (time.perf_counter() - t) * 1000
        log.warning("[enhancement] deep-filter failed: %r", err)
        return samples, stage


def _run(exe: Path, x: np.ndarray) -> tuple[np.ndarray, int]:
    with tempfile.TemporaryDirectory(prefix="callmind-dfn-") as tmp:
        src = Path(tmp) / "in.wav"
        src.write_bytes(to_wav(x, RATE))
        proc = subprocess.run(
            [str(exe), "-D", "-a", str(atten_db()), "-o", str(Path(tmp) / "out"), str(src)],
            capture_output=True,
            timeout=TIMEOUT_S,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.decode(errors="replace")[-200:] or f"exit {proc.returncode}")
        return decode_wav((Path(tmp) / "out" / "in.wav").read_bytes())
