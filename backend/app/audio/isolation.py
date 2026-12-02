"""
Voice isolation: keep the primary speaker, suppress competing voices. Pluggable providers.

Provider "nearfield" (the default since 1 Dec 2026) — Nearfield v2.3 `best` on onnxruntime, in this
process, 16 kHz, one CPU thread (app/audio/nearfield.py; ported from Sardorbek's develop branch).
It keeps the voice NEAREST the microphone and turns the people further away down (~16 dB, not to
nothing). Measured on the production server (i7-14700K, 1 Dec 2026): ~0.1 s of CPU per second of
speech; streamed while the caller speaks (app/audio/live_isolation.py) the turn waits ~12 ms for it.

Live calls (the Playground's "voice isolation" switch): the model decides "the caller is the nearest
voice heard so far in the call", so each call keeps the model's state from the end of its FIRST
phrase (`nearfield.Snapshot`, ~130 KB) and starts every later phrase from it: a colleague who talks
before the caller in a later phrase is then not taken for the caller. Same clip, same start, same
output, so a prefetch and its turn agree. A prefetch's changes are held (app/audio/callstate.py) and
applied only when the turn uses that very prefetch. Memory only, per call, dropped after CALL_TTL_S
or at hang-up.

Provider "inworld" — Inworld voice-isolator (Apache-2.0 code and weights, 48 kHz mono, PyTorch,
offline 64M / realtime 58M parameters). It needs torch and downloads its weights from Hugging Face,
so it runs as a separate sidecar (`tools/voice_isolator_sidecar.py`) instead of inside this process;
this provider posts the clip to it. Its own model card: it keeps the LOUDER voice and is "not a
speaker selector" — dominant-speaker isolation, not identification of the caller.

Other candidates checked (Nov 2026), not wired up:
  - Krisp VIVA (voice isolation incl. background voices, CPU, ~20 ms): SDK and .kef models by
    request through the Krisp developer portal.
  - NVIDIA Maxine AFX Speaker Focus (removes other speakers, 16/48 kHz): early access, NVIDIA GPU,
    C++ SDK.
A new provider implements `VoiceIsolationProcessor` (app/audio/types.py) and joins PROVIDERS.

Model rates: a 48 kHz model given 16 kHz audio gets it upsampled, which restores no high band, and
8 kHz phone audio even less; the stage says so in its notes. Nearfield works at 16 kHz: in the lab
its output is put back at the clip's own rate (same length, aligned) but carries nothing above 8 kHz.
"""

import asyncio
import logging
import threading
import time
from collections import OrderedDict
from urllib.parse import urljoin

import numpy as np

from app import http
from app.audio import callstate, nearfield
from app.audio.dsp import level_db, resample, speech_level_db, to_wav
from app.audio.types import StageResult
from app.env import env
from app.speech.wav import decode_wav

log = logging.getLogger("callmind.audio.isolation")


def timeout_s() -> float:
    try:
        return max(0.2, int(env("VOICE_ISOLATION_TIMEOUT_MS", "1500")) / 1000)
    except ValueError:
        return 1.5


class InworldSidecar:
    """POST /isolate (multipart `file`, a WAV) → the isolated WAV, at VOICE_ISOLATION_URL."""

    name = "inworld"
    native_rates = (48000,)

    @property
    def model(self) -> str:
        return env("VOICE_ISOLATION_MODEL", "inworld/voice-isolator")

    def available(self) -> bool:
        return bool(env("VOICE_ISOLATION_URL"))

    async def process_clip(self, samples: np.ndarray, sample_rate: int) -> tuple[np.ndarray, StageResult]:
        stage = StageResult(
            "voice_isolation",
            "failed",
            provider=self.name,
            model=self.model,
            sample_rate_in=sample_rate,
            level_in_db=level_db(samples),
        )
        rate = self.native_rates[0]
        if sample_rate < rate:
            stage.notes.append(
                f"input is {sample_rate} Hz; the model runs at {rate} Hz: upsampled, the missing band is not restored"
            )
        if sample_rate <= 8000:
            stage.notes.append("telephone audio: no telephony-specific isolation model is configured")
        started = time.perf_counter()
        try:
            audio = resample(samples, sample_rate, rate)
            url = urljoin(env("VOICE_ISOLATION_URL"), "/isolate")
            res = await http.client().post(
                url,
                files=[("file", ("speech.wav", to_wav(audio, rate), "audio/wav"))],
                data={"model": self.model},
                timeout=timeout_s(),
            )
            if not res.is_success:
                raise RuntimeError(f"isolator_{res.status_code}")
            out, out_rate = decode_wav(res.content)
            out = resample(out, out_rate, sample_rate)
            # Same length as the input, so the original and isolated waveforms line up.
            if len(out) >= len(samples):
                out = out[: len(samples)]
            else:
                out = np.concatenate([out, np.zeros(len(samples) - len(out), dtype=np.float32)])
            stage.status = "ran"
            stage.sample_rate_out = sample_rate
            stage.level_out_db = level_db(out)
            return out.astype(np.float32), stage
        except Exception as err:  # noqa: BLE001
            stage.error = str(err) or type(err).__name__
            stage.sample_rate_out = sample_rate
            log.warning("[isolation] %s failed: %s", self.name, stage.error)
            return samples, stage
        finally:
            stage.ms = (time.perf_counter() - started) * 1000


# ── Nearfield: per-call state (live calls) ──────────────────────────

RATE = nearfield.SR
CALL_TTL_S = 30 * 60
MAX_CALLS = 2000
MIN_PRIME_SPEECH_DB = -50.0  # a first phrase quieter than this teaches the model nothing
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


def isolation_model() -> str:
    """NEARFIELD_QUALITY (default best; fast only with its own weights, see nearfield.py)."""
    model = env("NEARFIELD_QUALITY", nearfield.DEFAULT_MODEL).strip().lower()
    return model if model in nearfield.LOOKAHEAD else nearfield.DEFAULT_MODEL


def isolation_post() -> str:
    """NEARFIELD_POST (default none: the network output as it is)."""
    post = env("NEARFIELD_POST", nearfield.DEFAULT_POST).strip().lower()
    return post if post in nearfield.POSTS else nearfield.DEFAULT_POST


def nearfield_ready() -> bool:
    return nearfield.available(isolation_model())


def _start_for(call_id: str | None) -> nearfield.Snapshot | None:
    if not call_id:
        return None
    with _calls_lock:
        hit = _calls.get(call_id)
        if hit is None:
            return None
        # In use: a long call keeps its state (CALL_TTL_S counts from the last phrase, not the first).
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


def caller_level_db(call_id: str, source: str = "clip") -> float | None:
    """The caller's voice level learned in this call (None until a phrase has set it). Read only."""
    with _calls_lock:
        return _caller_db.get((call_id, source))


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
    caller's voice level); a later one is measured against that level (`below_caller_db`: far
    below it, the phrase is the room, `is_background`). Changes are held during a prefetch and
    until the phrase is accepted (app/audio/callstate.py).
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
    stage.notes.append("call state: continued" if start is not None else "call state: first phrase")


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
            stage.notes.append(f"{sample_rate} → 16000 Hz (the model's rate)")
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


class NearfieldIsolator:
    """Nearfield as a provider of the clip pipeline (the lab): no call state, the clip's own rate out."""

    name = "nearfield"
    native_rates = (RATE,)

    @property
    def model(self) -> str:
        return f"nearfield-v2.3-{isolation_model()}"

    def available(self) -> bool:
        return nearfield_ready()

    async def process_clip(self, samples: np.ndarray, sample_rate: int) -> tuple[np.ndarray, StageResult]:
        out, stage = await isolate(samples, sample_rate, isolation_model(), isolation_post())
        if stage.status != "ran":
            stage.sample_rate_out = sample_rate
            return samples, stage
        if sample_rate != RATE:
            # Back at the clip's rate, so the pipeline and the waveforms line up (no band above 8 kHz).
            out = resample(out, RATE, sample_rate)
            stage.sample_rate_out = sample_rate
        if len(out) >= len(samples):
            out = out[: len(samples)]
        else:
            out = np.concatenate([out, np.zeros(len(samples) - len(out), dtype=np.float32)])
        stage.level_out_db = level_db(out)
        return out.astype(np.float32), stage


PROVIDERS = {"nearfield": NearfieldIsolator(), "inworld": InworldSidecar()}
DEFAULT_PROVIDER = "nearfield"


def provider(name: str | None = None):  # noqa: ANN201
    """The configured provider (VOICE_ISOLATION_PROVIDER, default nearfield), or None if unknown."""
    return PROVIDERS.get(name or env("VOICE_ISOLATION_PROVIDER", DEFAULT_PROVIDER))
