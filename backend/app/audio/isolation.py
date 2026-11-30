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
from app.audio.dsp import level_db, resample, speech_level_db
from app.audio.types import StageResult
from app.env import env

log = logging.getLogger("callmind.audio.isolation")

RATE = nearfield.SR
CALL_TTL_S = 30 * 60
MAX_CALLS = 2000
MIN_PRIME_SPEECH_DB = -50.0  # a first turn quieter than this teaches the model nothing
# A phrase whose voice, after isolation, is this far below the caller's own voice in the call is
# the room (a colleague further away, turned down but not to nothing), not the caller.
BACKGROUND_BELOW_CALLER_DB = 15.0

_calls: OrderedDict[str, tuple[nearfield.Snapshot, float]] = OrderedDict()
_calls_lock = threading.Lock()
_last: OrderedDict[str, dict] = OrderedDict()  # what isolation did on each call's last phrase
# The caller's voice level after isolation, per call and per source: "clip" (the uploaded phrase,
# which the browser levels up to 8x) and "stream" (the raw microphone, isolated while they speak)
# are not comparable with each other.
_caller_db: dict[tuple[str, str], float] = {}


def background_below_db() -> float | None:
    """VOICE_ISOLATION_BACKGROUND_DB (default 15; 0 or off: never call a phrase background)."""
    raw = env("VOICE_ISOLATION_BACKGROUND_DB", str(BACKGROUND_BELOW_CALLER_DB)).strip().lower()
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def is_background(stage: StageResult) -> bool:
    limit = background_below_db()
    return limit is not None and stage.below_caller_db is not None and stage.below_caller_db >= limit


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


def _drop_levels(call_id: str) -> None:
    for key in [k for k in _caller_db if k[0] == call_id]:
        _caller_db.pop(key, None)


def _remember(call_id: str, snap: nearfield.Snapshot, voice_db: float, source: str = "clip") -> None:
    now = time.time()
    with _calls_lock:
        if call_id in _calls:
            return
        _calls[call_id] = (snap, now)
        _caller_db[(call_id, source)] = voice_db
        for cid in [c for c, (_, at) in _calls.items() if now - at > CALL_TTL_S]:
            _calls.pop(cid, None)
            _drop_levels(cid)
        while len(_calls) > MAX_CALLS:
            cid, _ = _calls.popitem(last=False)
            _drop_levels(cid)


def _set_level(call_id: str, source: str, voice_db: float) -> None:
    with _calls_lock:
        if call_id in _calls:
            _caller_db.setdefault((call_id, source), voice_db)


def call_state(
    stage: StageResult,
    call_id: str | None,
    x: np.ndarray,
    out: np.ndarray,
    start: nearfield.Snapshot | None,
    end: nearfield.Snapshot,
    source: str = "clip",
) -> None:
    """
    After a call's phrase was isolated: the first phrase primes the call (model state and the
    caller's voice level); a later one is measured against that level (`below_caller_db`). Changes
    are held during a prefetch (app/audio/callstate.py): only the phrase the turn uses counts.
    """
    if not call_id:
        return
    voice_db = speech_level_db(out, RATE)
    if start is None:
        if level_db(x) > MIN_PRIME_SPEECH_DB:
            callstate.change(lambda: _remember(call_id, end, voice_db, source))
    else:
        with _calls_lock:
            caller_db = _caller_db.get((call_id, source))
        if caller_db is None:
            # Primed from the other source: this phrase sets this source's level.
            callstate.change(lambda: _set_level(call_id, source, voice_db))
        else:
            stage.below_caller_db = max(0.0, caller_db - voice_db)
            stage.notes.append(f"voice {voice_db:.0f} dB, caller {caller_db:.0f} dB")
    stage.notes.append("call state: continued" if start is not None else "call state: first turn")


def forget(call_id: str) -> None:
    with _calls_lock:
        _calls.pop(call_id, None)
        _last.pop(call_id, None)
        _drop_levels(call_id)


def unprime(call_id: str) -> None:
    """Forget the call's learned state and caller level (not its report): the next phrase primes it again."""
    with _calls_lock:
        _calls.pop(call_id, None)
        _drop_levels(call_id)


def reset() -> None:
    with _calls_lock:
        _calls.clear()
        _last.clear()
        _caller_db.clear()


def note(call_id: str, stage: StageResult) -> None:
    """Remember what isolation did on this call's phrase, for the page (held during a prefetch)."""
    info = {
        "status": stage.status,
        "model": stage.model,
        "ms": round(stage.ms),
        "levelInDb": None if stage.level_in_db is None else round(stage.level_in_db, 1),
        "levelOutDb": None if stage.level_out_db is None else round(stage.level_out_db, 1),
        "continued": "call state: continued" in stage.notes,
        "streamed": any(n.startswith("streamed while spoken") for n in stage.notes),
        "belowCallerDb": None if stage.below_caller_db is None else round(stage.below_caller_db, 1),
        "background": is_background(stage),
        "error": stage.error,
    }

    def remember() -> None:
        with _calls_lock:
            _last[call_id] = info
            _last.move_to_end(call_id)
            while len(_last) > MAX_CALLS:
                _last.popitem(last=False)

    callstate.report(remember)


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
        call_state(stage, call_id, x, out, start, end, "clip")
        stage.status = "ran"
        stage.sample_rate_out = RATE
        stage.level_out_db = level_db(out)
        stage.notes.append(f"post: {post}")
        if sample_rate > RATE:
            stage.notes.append(f"{sample_rate} → 16000 Hz (the model's rate; output stays 16 kHz)")
        elif sample_rate < RATE:
            stage.notes.append(f"{sample_rate} Hz input: no band above {sample_rate // 2} Hz to work with")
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
