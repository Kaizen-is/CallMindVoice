"""
Voice isolation while the caller speaks (the Playground's voice isolation switch; from Sardorbek's
develop branch, 27 Nov 2026, with the page's switch in place of VOICE_ISOLATION_BROWSER).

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

Caller activity (the page's end of turn): each piece's answer says whether the caller is speaking,
from Silero VAD on Nearfield's output (`CallerActivity`). The browser hears the raw microphone, so
colleagues talking nearby keep its loudness up; the isolated voice is what tells it the caller has
stopped. Times are audio time in the phrase (ms from its first streamed sample), never arrival
time. It reads the call's learned level and learns nothing (the speaker check and the call state
are untouched by it).
"""

import asyncio
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field

import numpy as np

from app.audio import isolation as iso
from app.audio import nearfield
from app.audio.dsp import level_db
from app.audio.types import StageResult
from app.audio.vad import SileroStream, silero_session

log = logging.getLogger("callmind.audio.live")

RATE = nearfield.SR
MAX_PHRASE_S = 40.0  # the page ends a phrase at 30 s
WAIT_S = 1.5  # how long a turn waits for the phrase's last pieces before using the WAV
IDLE_DROP_S = 120.0
MAX_CALLS = 500

# ── Caller activity ─────────────────────────────────────────────────

WINDOW = 512  # Silero VAD at 16 kHz: 32 ms
WINDOW_MS = WINDOW / RATE * 1000
SPEECH_ON, SPEECH_OFF = 0.5, 0.35  # Silero's own hysteresis (app/audio/vad.py VadSettings)
# When the isolated level makes the caller unlikely (quieter than -50 dBFS and 15 dB under the
# caller's own voice in this call), Silero must be surer: supporting evidence, never a veto.
DOUBT_ON, DOUBT_OFF = 0.8, 0.6
ONSET_WINDOWS = 3  # 96 ms: one misheard window is never the caller speaking
LEVEL_SPAN = 3  # the level is the loudest of the last 96 ms (syllables dip between)


class CallerActivity:
    """
    Whether the caller is speaking in the isolated phrase, window by window: Silero on Nearfield's
    output, with hysteresis (speech starts after ONSET_WINDOWS windows at the start threshold and
    lasts while the probability stays above the end threshold). Times are audio ms in the phrase.
    """

    def __init__(self, session, call_id: str):  # noqa: ANN001
        self.vad = SileroStream(session, RATE)
        self.call_id = call_id
        self.rest = np.zeros(0, dtype=np.float32)
        self.windows = 0
        self.levels: deque[float] = deque(maxlen=LEVEL_SPAN)
        self.speaking = False
        self.run = 0
        self.run_start = 0.0
        self.first_ms: float | None = None
        self.last_end_ms: float | None = None
        self.speech_ms = 0.0
        self.piece: dict = {}

    @property
    def processed_ms(self) -> float:
        return self.windows * WINDOW_MS

    def feed(self, out: np.ndarray) -> None:
        """Nearfield's newest output (aligned with the phrase's input samples, a lookahead behind)."""
        caller_db = iso.caller_level_db(self.call_id, "stream")
        limit = iso.background_below_db()
        x = np.concatenate([self.rest, out.astype(np.float32)])
        n = len(x) // WINDOW
        top_p, top_level, least_below = 0.0, -120.0, None
        for i in range(n):
            w = x[i * WINDOW : (i + 1) * WINDOW]
            p = self.vad.prob(w)
            self.levels.append(level_db(w))
            level = max(self.levels)
            below = None if caller_db is None else max(0.0, caller_db - level)
            # Both must point away from the caller (a quiet caller is often 15 dB under their own level).
            far = limit is not None and below is not None and below >= limit
            doubt = level < iso.MIN_PRIME_SPEECH_DB and (far or below is None)
            on, off = (DOUBT_ON, DOUBT_OFF) if doubt else (SPEECH_ON, SPEECH_OFF)
            start = self.windows * WINDOW_MS
            if self.speaking:
                if p >= off:
                    self.last_end_ms = start + WINDOW_MS
                    self.speech_ms += WINDOW_MS
                else:
                    self.speaking = False
            elif p >= on:
                if self.run == 0:
                    self.run_start = start
                self.run += 1
                if self.run >= ONSET_WINDOWS:
                    self.speaking = True
                    self.first_ms = self.run_start if self.first_ms is None else self.first_ms
                    self.last_end_ms = start + WINDOW_MS
                    self.speech_ms += self.run * WINDOW_MS
                    self.run = 0
            else:
                self.run = 0
            self.windows += 1
            top_p, top_level = max(top_p, p), max(top_level, level)
            if below is not None:
                least_below = below if least_below is None else min(least_below, below)
        self.rest = x[n * WINDOW :]
        self.piece = {"prob": top_p, "levelDb": top_level, "belowCallerDb": least_below}

    def spoke_after(self, ms: float) -> bool:
        """The caller was heard after audio time `ms` (in what has been processed)."""
        return self.last_end_ms is not None and self.last_end_ms > ms

    def report(self) -> dict:
        def r(v: float | None, digits: int = 0) -> float | None:
            return None if v is None else round(v, digits)

        return {
            "processedMs": r(self.processed_ms),
            "speech": self.speaking,
            "speechMs": r(self.speech_ms),
            "firstSpeechMs": r(self.first_ms),
            "lastSpeechEndMs": r(self.last_end_ms),
            "prob": r(self.piece.get("prob"), 3),
            "levelDb": r(self.piece.get("levelDb"), 1),
            "belowCallerDb": r(self.piece.get("belowCallerDb"), 1),
        }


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
    activity: CallerActivity | None = None  # None: no Silero here, the page cannot rely on it
    last: dict | None = None  # the newest piece's answer (`report`)


_phrases: dict[str, _Phrase] = {}
_phrases_lock = threading.Lock()
_arrived = threading.Condition(_phrases_lock)


def enabled() -> bool:
    """Whether a phrase can be isolated while spoken here (the Nearfield model is installed)."""
    return iso.nearfield_ready()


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
    model, post = iso.isolation_model(), iso.isolation_post()
    if not nearfield.available(model):
        return "isolation_unavailable"
    start = iso._start_for(call_id)  # noqa: SLF001 - the same state a clip of this call starts from
    stream = nearfield.NearfieldStream(model, post)
    stream.reset(start)
    session = silero_session()
    activity = CallerActivity(session, call_id) if session is not None else None
    return _Phrase(call_id, seq, tenant_id, model, post, stream, start, activity=activity)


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
        isolated = time.perf_counter()
        phrase.model_ms += (isolated - t) * 1000
        phrase.raw.append(pcm)
        phrase.out.append(y)
        phrase.out_n += len(y)
        phrase.received += len(pcm)
        phrase.at = time.time()
        status = "ok"
        if phrase.activity is None:
            status = "vad_unavailable"
        else:
            try:
                phrase.activity.feed(y)
            except Exception as err:  # noqa: BLE001 - the page falls back to its own VAD
                log.warning("[live-isolation] caller activity failed: %s", err)
                phrase.activity = None
                status = "vad_failed"
        done = time.perf_counter()
        phrase.last = {
            "startMs": round(offset / RATE * 1000),
            "endMs": round(phrase.received / RATE * 1000),
            "status": status,
            "isolationMs": round((isolated - t) * 1000, 1),
            "vadMs": round((done - isolated) * 1000, 1),
            **(phrase.activity.report() if phrase.activity is not None else {}),
        }
    with _phrases_lock:
        _arrived.notify_all()
    return None


def report(call_id: str, seq: int) -> dict | None:
    """What the newest piece of this phrase showed (the answer to POST /playground/listen)."""
    with _phrases_lock:
        phrase = _phrases.get(call_id)
    if phrase is None or phrase.seq != seq:
        return None
    with phrase.lock:
        return None if phrase.last is None else dict(phrase.last)


def spoke_after_sync(call_id: str, seq: int, after: int, until: int, wait_s: float = WAIT_S) -> bool | None:
    """
    Whether the caller was heard in this phrase between sample `after` and sample `until` (waiting,
    like `take`, for those pieces to arrive). None when it cannot be told: no caller activity here,
    another phrase, a broken stream, or the pieces (less Nearfield's lookahead) not in time.
    """
    deadline = time.monotonic() + wait_s
    with _phrases_lock:
        while True:
            phrase = _phrases.get(call_id)
            if phrase is None or phrase.seq != seq or phrase.broken or phrase.activity is None:
                return None
            if phrase.received >= until:
                break
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            _arrived.wait(left)
    with phrase.lock:
        activity = phrase.activity
        if activity is None:
            return None
        # What is left unprocessed is the model's lookahead and a part window (~110 ms).
        if activity.processed_ms < until / RATE * 1000 - 150:
            return None
        return activity.spoke_after(after / RATE * 1000)


async def spoke_after(call_id: str, seq: int, after: int, until: int) -> bool | None:
    return await asyncio.to_thread(spoke_after_sync, call_id, seq, after, until)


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
