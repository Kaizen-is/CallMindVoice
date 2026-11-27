"""
Voice isolation while the caller speaks (browser calls, VOICE_ISOLATION_BROWSER).

Without this, a phrase is isolated only once it has ended: 6 s of speech is 0.9-2.5 s of model
time on a hybrid CPU, all of it added to the reply. Here the browser streams the microphone
(16 kHz PCM, quarter-second pieces, from a little before the phrase starts) to POST
/playground/listen while the caller speaks, and each piece is isolated as it arrives. When the
phrase ends (or the caller pauses and the page sends it ahead), the turn names the streamed
phrase and how many samples of it count; only the model's last ~50 ms remain to be computed.

One phrase per call at a time (a new one replaces the old), started from the call's learned
state (app/audio/isolation.py: the snapshot after the first phrase), so a streamed phrase is
isolated as the same phrase uploaded would be. Anything missing (a lost piece, a gap, the model
unavailable, a phrase too long) makes `take` return None, and the turn uses the uploaded WAV.
Memory only; a phrase is dropped when replaced, at hang-up, or after IDLE_DROP_S.
"""

import asyncio
import logging
import threading
import time
from dataclasses import dataclass, field

import numpy as np

from app.audio import isolation as iso
from app.audio import nearfield
from app.audio.dsp import level_db
from app.audio.types import StageResult

log = logging.getLogger("callmind.audio.live")

RATE = nearfield.SR
MAX_PHRASE_S = 40.0  # the page ends a phrase at 30 s
WAIT_S = 1.5  # how long a turn waits for the phrase's last pieces before using the WAV
IDLE_DROP_S = 120.0
MAX_CALLS = 500


@dataclass
class _Phrase:
    call_id: str
    seq: int
    tenant_id: str
    model: str
    post: str
    stream: nearfield.NearfieldStream
    start: nearfield.Snapshot | None  # the call's state the phrase started from (None: first)
    raw: list[np.ndarray] = field(default_factory=list)
    out: list[np.ndarray] = field(default_factory=list)
    received: int = 0
    out_n: int = 0
    model_ms: float = 0.0
    broken: str = ""
    at: float = field(default_factory=time.time)
    lock: threading.Lock = field(default_factory=threading.Lock)


_phrases: dict[str, _Phrase] = {}
_phrases_lock = threading.Lock()
_arrived = threading.Condition(_phrases_lock)


def enabled() -> bool:
    from app.audio.pipeline import live_options  # noqa: PLC0415 - pipeline imports this module

    opts = live_options("browser")
    return bool(opts and opts.voice_isolation)


def forget(call_id: str) -> None:
    with _phrases_lock:
        _phrases.pop(call_id, None)


def reset() -> None:
    with _phrases_lock:
        _phrases.clear()


def _purge(now: float) -> None:
    for cid in [c for c, p in _phrases.items() if now - p.at > IDLE_DROP_S]:
        _phrases.pop(cid, None)
    while len(_phrases) > MAX_CALLS:
        _phrases.pop(next(iter(_phrases)))


def _open(call_id: str, seq: int, tenant_id: str) -> _Phrase | str:
    from app.audio.pipeline import live_options  # noqa: PLC0415

    opts = live_options("browser")
    if not opts or not opts.voice_isolation:
        return "isolation_off"
    if not nearfield.available(opts.isolation_model):
        return "isolation_unavailable"
    start = iso._start_for(call_id)  # noqa: SLF001 - the same state a clip of this call starts from
    stream = nearfield.NearfieldStream(opts.isolation_model, opts.isolation_post)
    stream.reset(start)
    return _Phrase(call_id, seq, tenant_id, opts.isolation_model, opts.isolation_post, stream, start)


def feed_sync(call_id: str, tenant_id: str, seq: int, offset: int, pcm: np.ndarray) -> str | None:
    """Isolate one piece of the phrase (offset 0 starts it). Returns an error code, or None."""
    with _phrases_lock:
        phrase = _phrases.get(call_id)
        if offset == 0 and (phrase is None or phrase.seq != seq):
            opened = _open(call_id, seq, tenant_id)
            if isinstance(opened, str):
                return opened
            phrase = _phrases[call_id] = opened
            _purge(time.time())
        if phrase is None or phrase.seq != seq:
            return "unknown_phrase"
        if phrase.tenant_id != tenant_id:
            return "unknown_phrase"
    with phrase.lock:
        if phrase.broken:
            return phrase.broken
        if offset != phrase.received:
            phrase.broken = "gap"
            return "gap"
        if phrase.received + len(pcm) > MAX_PHRASE_S * RATE:
            phrase.broken = "too_long"
            return "too_long"
        t = time.perf_counter()
        try:
            y = phrase.stream.process(pcm)
        except Exception as err:  # noqa: BLE001
            phrase.broken = "failed"
            log.warning("[live-isolation] model failed: %s", err)
            return "failed"
        phrase.model_ms += (time.perf_counter() - t) * 1000
        phrase.raw.append(pcm)
        phrase.out.append(y)
        phrase.out_n += len(y)
        phrase.received += len(pcm)
        phrase.at = time.time()
    with _phrases_lock:
        _arrived.notify_all()
    return None


async def feed(call_id: str, tenant_id: str, seq: int, offset: int, pcm: np.ndarray) -> str | None:
    return await asyncio.to_thread(feed_sync, call_id, tenant_id, seq, offset, pcm)


def take_sync(call_id: str, seq: int, samples: int, wait_s: float = WAIT_S) -> tuple[np.ndarray, StageResult] | None:
    """
    The first `samples` of the streamed phrase, isolated, and its stage (the call state applied as
    for a clip: priming, the caller's level). None when the stream cannot stand in for the WAV.
    Does not end the phrase: a phrase taken at a pause may go on and be taken again.
    """
    waited = time.perf_counter()
    deadline = time.monotonic() + wait_s
    with _phrases_lock:
        while True:
            phrase = _phrases.get(call_id)
            if phrase is None or phrase.seq != seq or phrase.broken or samples <= 0:
                return None
            if phrase.received >= samples:
                break
            left = deadline - time.monotonic()
            if left <= 0:
                log.info("[live-isolation] phrase %s: %s of %s samples arrived in time", seq, phrase.received, samples)
                return None
            _arrived.wait(left)
    with phrase.lock:
        if phrase.broken:
            return None
        t = time.perf_counter()
        twin = phrase.stream.fork()
        tail = twin.flush()  # the model's lookahead: what came in has all come out
        out = np.concatenate([*phrase.out, tail])[:samples].astype(np.float32)
        x = np.concatenate(phrase.raw)[:samples].astype(np.float32)
        end = twin.snapshot()
        finish_ms = (time.perf_counter() - t) * 1000
        model_ms = phrase.model_ms
    stage = StageResult(
        "voice_isolation",
        "ran",
        provider="nearfield",
        model=f"nearfield-v2.3-{phrase.model}",
        sample_rate_in=RATE,
        sample_rate_out=RATE,
        level_in_db=level_db(x),
        level_out_db=level_db(out),
    )
    iso.call_state(stage, call_id, x, out, phrase.start, end, "stream")
    stage.notes.append(f"post: {phrase.post}")
    stage.notes.append(f"streamed while spoken: {model_ms:.0f} ms of model time, {finish_ms:.0f} ms at the end")
    # What the turn waited for: the last pieces to arrive and the model's lookahead.
    stage.ms = (time.perf_counter() - waited) * 1000
    return out, stage


async def take(call_id: str, seq: int, samples: int) -> tuple[np.ndarray, StageResult] | None:
    return await asyncio.to_thread(take_sync, call_id, seq, samples)
