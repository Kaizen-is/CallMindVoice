"""
Voice isolation: keep the caller, turn down the other people talking. One provider: Nearfield v2.3
(app/audio/nearfield.py), in this process on onnxruntime, 16 kHz, one CPU thread.

Clips at another rate are converted to 16 kHz for the model and the result STAYS at 16 kHz: the
model's output carries sound up to 8 kHz only, and converting it back up to 48 kHz would add no
high band, so the stage reports 16 kHz out instead of pretending.

Live calls: the model decides "the caller is the nearest voice heard so far in the call". Browser
turns arrive one by one as separate clips, so each call keeps the model's state from the end of its
FIRST turn (`Snapshot`, ~130 KB) and starts every later turn from it: a colleague who talks before
the caller in a later turn is then not mistaken for the caller. Same clip, same start, same output,
so the prefetch and the turn agree. Memory only, per call, dropped after CALL_TTL_S.

Replaced 26 Nov 2026: the Inworld voice-isolator sidecar (PyTorch, ~490 MB of weights, 6.6x slower
than real time on a CPU), removed with its tools; see docs/audio-resource-requirements.md.
"""

import asyncio
import logging
import threading
import time
from collections import OrderedDict

import numpy as np

from app.audio import callstate, nearfield
from app.audio.dsp import level_db, resample
from app.audio.types import StageResult

log = logging.getLogger("callmind.audio.isolation")

RATE = nearfield.SR
CALL_TTL_S = 30 * 60
MAX_CALLS = 2000
MIN_PRIME_SPEECH_DB = -50.0  # a first turn quieter than this teaches the model nothing

_calls: OrderedDict[str, tuple[nearfield.Snapshot, float]] = OrderedDict()
_calls_lock = threading.Lock()
_last: OrderedDict[str, dict] = OrderedDict()  # what isolation did on each call's last phrase


def describe() -> dict:
    """What the lab's capabilities endpoint reports."""
    models = nearfield.installed_models()
    return {
        "id": "nearfield",
        "model": f"nearfield-v2.3-{nearfield.DEFAULT_MODEL}",
        "models": models,
        "posts": list(nearfield.POSTS),
        "nativeRates": [RATE],
        "available": nearfield.available(models[0]) if models else False,
        "kind": "near_voice",
    }


def _start_for(call_id: str | None) -> nearfield.Snapshot | None:
    if not call_id:
        return None
    with _calls_lock:
        hit = _calls.get(call_id)
        if hit is None:
            return None
        # In use: a long call keeps its state (CALL_TTL_S counts from the last turn, not the first).
        _calls[call_id] = (hit[0], time.time())
        _calls.move_to_end(call_id)
        return hit[0]


def _remember(call_id: str, snap: nearfield.Snapshot) -> None:
    now = time.time()
    with _calls_lock:
        if call_id in _calls:
            return
        _calls[call_id] = (snap, now)
        for cid in [c for c, (_, at) in _calls.items() if now - at > CALL_TTL_S]:
            _calls.pop(cid, None)
        while len(_calls) > MAX_CALLS:
            _calls.popitem(last=False)


def forget(call_id: str) -> None:
    with _calls_lock:
        _calls.pop(call_id, None)
        _last.pop(call_id, None)


def reset() -> None:
    with _calls_lock:
        _calls.clear()
        _last.clear()


def note(call_id: str, stage: StageResult) -> None:
    """Remember what isolation did on this call's phrase, for the page (held during a prefetch)."""
    info = {
        "status": stage.status,
        "model": stage.model,
        "ms": round(stage.ms),
        "levelInDb": None if stage.level_in_db is None else round(stage.level_in_db, 1),
        "levelOutDb": None if stage.level_out_db is None else round(stage.level_out_db, 1),
        "continued": "call state: continued" in stage.notes,
        "error": stage.error,
    }

    def remember() -> None:
        with _calls_lock:
            _last[call_id] = info
            _last.move_to_end(call_id)
            while len(_last) > MAX_CALLS:
                _last.popitem(last=False)

    callstate.change(remember)


def last_turn(call_id: str) -> dict | None:
    with _calls_lock:
        return _last.get(call_id)


def primed(call_id: str) -> bool:
    with _calls_lock:
        return call_id in _calls


def isolate_sync(
    samples: np.ndarray, sample_rate: int, model: str, post: str, call_id: str | None = None
) -> tuple[np.ndarray, StageResult]:
    """The isolated clip at 16 kHz and the stage. Never raises: a failure returns the input unchanged."""
    stage = StageResult(
        "voice_isolation",
        "unavailable",
        provider="nearfield",
        model=f"nearfield-v2.3-{model}",
        sample_rate_in=sample_rate,
        sample_rate_out=sample_rate,
        level_in_db=level_db(samples),
    )
    if not nearfield.available(model):
        stage.error = "model_not_installed"
        return samples, stage
    t = time.perf_counter()
    try:
        x = samples if sample_rate == RATE else resample(samples, sample_rate, RATE)
        start = _start_for(call_id)
        out, end = nearfield.clean(x, model=model, post=post, start=start)
        if call_id and start is None and level_db(x) > MIN_PRIME_SPEECH_DB:
            # Held during a prefetch (app/audio/callstate.py): only the phrase the turn uses primes.
            callstate.change(lambda: _remember(call_id, end))
        stage.status = "ran"
        stage.sample_rate_out = RATE
        stage.level_out_db = level_db(out)
        stage.notes.append(f"post: {post}")
        if sample_rate > RATE:
            stage.notes.append(f"{sample_rate} → 16000 Hz (the model's rate; output stays 16 kHz)")
        elif sample_rate < RATE:
            stage.notes.append(f"{sample_rate} Hz input: no band above {sample_rate // 2} Hz to work with")
        if call_id:
            stage.notes.append("call state: continued" if start is not None else "call state: first turn")
        stage.ms = (time.perf_counter() - t) * 1000
        secs = len(x) / RATE
        if secs:
            stage.notes.append(f"RTF {stage.ms / 1000 / secs:.2f}")
        return out, stage
    except Exception as err:  # noqa: BLE001
        stage.status, stage.error = "failed", str(err)[:200]
        stage.ms = (time.perf_counter() - t) * 1000
        log.warning("[isolation] nearfield failed: %s", err)
        return samples, stage


async def isolate(
    samples: np.ndarray, sample_rate: int, model: str, post: str, call_id: str | None = None
) -> tuple[np.ndarray, StageResult]:
    """`isolate_sync` off the event loop (the model is CPU work)."""
    return await asyncio.to_thread(isolate_sync, samples, sample_rate, model, post, call_id)
