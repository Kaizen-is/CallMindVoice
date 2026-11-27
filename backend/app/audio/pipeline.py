"""
The preprocessing pipeline over one clip, and its use in front of live STT.

Profiles (the Audio Processing Lab offers all five; live turns use "isolation" when switched on):

    original   nothing at all: the decoded recording at its own rate (true bypass)
    minimal    only what STT needs: mono, 16 kHz with a clean band-limit (+ the optional toggles)
    isolation  Nearfield voice isolation (16 kHz model): keeps the voice near the microphone
    enhance    DeepFilterNet3 noise reduction (48 kHz), when DEEPFILTER_BIN is set (lab only)
    combined   isolation, then enhancement

    decode → [high-pass] → [gain] → [CleanVoice] → [isolation 16 kHz] → [enhancement 48 kHz]
           → STT branch: 16 kHz → VAD → [trim edges]

High-pass, gain and trimming are OFF unless asked for: on a clean recording each of them only
changes the voice (26 Nov audit, docs/audio-pipeline.md). The audio is kept at its own rate until a
model needs another one; the only conversion every STT-bound version gets is the final 16 kHz
(the engines here take 16 kHz and some decimate without a filter). Every stage appends a
StageResult with its real status and timing; `keep(name, samples, rate)` receives each stage's
output (the lab stores them for listening).

Live flags (all off by default):
  VOICE_ISOLATION_BROWSER=1   Nearfield on browser turns (Playground, demos) before STT
  VOICE_ISOLATION_PHONE=1     the same for phone turns (not in scope; kept for the bridge)
  VOICE_ISOLATION_FALLBACK    original (default): isolation could not run → STT gets the original;
                              reject: the turn counts as "nothing heard"
  SERVER_VAD                  off (default) | energy | silero: also cut the silence before and
                              after the speech of live turns
"""

import asyncio
import logging
import time
from dataclasses import dataclass, replace

import numpy as np

from app.audio import enhancement as enh
from app.audio import isolation as iso
from app.audio import live_isolation, nearfield, speaker
from app.audio.dsp import conservative_gain, highpass, level_db, resample, to_wav, trim_edges
from app.audio.types import AudioProcessingResult, StageResult, VadResult
from app.audio.vad import VADS, VadSettings
from app.env import env
from app.speech.denoise import denoise_detailed
from app.speech.wav import decode_wav

log = logging.getLogger("callmind.audio")

STT_RATE = 16000
MAX_LAB_SECONDS = 120
PROFILES = ("original", "minimal", "isolation", "enhance", "combined")


def flag(name: str) -> bool:
    return env(name).strip().lower() in ("1", "true", "yes", "on")


@dataclass
class ProcessingOptions:
    profile: str = "minimal"
    highpass: bool = False
    highpass_hz: float = 75.0
    gain: bool = False
    noise_suppression: bool = False  # the CleanVoice service (noise only)
    voice_isolation: bool = False
    isolation_model: str = nearfield.DEFAULT_MODEL
    isolation_post: str = nearfield.DEFAULT_POST
    enhancement: bool = False
    vad: str = "silero"  # energy | silero | off
    trim: bool = False  # cut the silence before the first and after the last speech (never inside)
    min_speech_ms: float = 250.0
    end_silence_ms: float = 700.0
    pad_ms: float = 250.0

    @classmethod
    def from_json(cls, data: object) -> "ProcessingOptions":
        d = data if isinstance(data, dict) else {}
        o = cls()

        def num(key: str, lo: float, hi: float, default: float) -> float:
            v = d.get(key)
            return min(hi, max(lo, float(v))) if isinstance(v, int | float) and not isinstance(v, bool) else default

        if d.get("profile") in PROFILES:
            o.profile = d["profile"]
        for key in ("highpass", "gain", "trim"):
            if isinstance(d.get(key), bool):
                setattr(o, key, d[key])
        if isinstance(d.get("noiseSuppression"), bool):
            o.noise_suppression = d["noiseSuppression"]
        if d.get("isolationModel") in nearfield.LOOKAHEAD:
            o.isolation_model = d["isolationModel"]
        if d.get("isolationPost") in nearfield.POSTS:
            o.isolation_post = d["isolationPost"]
        if d.get("vad") in ("energy", "silero", "off"):
            o.vad = d["vad"]
        o.highpass_hz = num("highpassHz", 20, 200, o.highpass_hz)
        o.min_speech_ms = num("minSpeechMs", 50, 2000, o.min_speech_ms)
        o.end_silence_ms = num("endSilenceMs", 100, 3000, o.end_silence_ms)
        o.pad_ms = num("padMs", 0, 1000, o.pad_ms)
        return o.for_profile(o.profile)

    def for_profile(self, profile: str) -> "ProcessingOptions":
        """These options as `profile` runs them (the toggles apply to every profile but "original")."""
        o = replace(self, profile=profile)
        o.voice_isolation = profile in ("isolation", "combined")
        o.enhancement = profile in ("enhance", "combined")
        if profile == "original":
            o.highpass = o.gain = o.noise_suppression = o.trim = False
        return o

    def as_json(self) -> dict:
        return {
            "profile": self.profile,
            "highpass": self.highpass,
            "highpassHz": self.highpass_hz,
            "gain": self.gain,
            "noiseSuppression": self.noise_suppression,
            "voiceIsolation": self.voice_isolation,
            "isolationModel": self.isolation_model,
            "isolationPost": self.isolation_post,
            "enhancement": self.enhancement,
            "vad": self.vad,
            "trim": self.trim,
            "minSpeechMs": self.min_speech_ms,
            "endSilenceMs": self.end_silence_ms,
        }


class IsolationRejected(Exception):
    """VOICE_ISOLATION_FALLBACK=reject and isolation could not run: the audio is not trusted."""


@dataclass
class PipelineOutput(AudioProcessingResult):
    listen: np.ndarray | None = None  # the processed version at its own rate, before the STT branch
    listen_rate: int = 0


async def _once(shared: dict | None, key: str, make) -> tuple[np.ndarray, StageResult]:  # noqa: ANN001
    """
    Run a model stage once per `shared` dict: profiles of one lab request that feed it the same audio
    (isolation for "isolation" and "combined", say) await the same task instead of running it again.
    """
    if shared is None:
        return await make()
    task = shared.get(key)
    if task is None:
        task = shared[key] = asyncio.ensure_future(make())
    out, stage = await task
    return out, replace(stage, notes=list(stage.notes))


async def run_pipeline(
    samples: np.ndarray,
    sample_rate: int,
    opts: ProcessingOptions,
    *,
    keep=None,
    fallback: str = "original",
    lab: bool = False,
    call_id: str | None = None,
    shared: dict | None = None,
) -> PipelineOutput:
    """
    Run `opts.profile` on mono float samples. Never raises for a failing optional stage, except
    IsolationRejected under the "reject" fallback. `shared`: one dict for all profiles of the same
    clip and options, so each model stage runs once (they must agree on the stages before it).
    """
    started = time.perf_counter()
    stages: list[StageResult] = []
    input_rate = sample_rate
    input_ms = len(samples) / sample_rate * 1000 if sample_rate else 0.0
    x = samples.astype(np.float32)
    if keep:
        keep("raw", x, sample_rate)

    def timed(name: str, enabled: bool, fn) -> None:  # noqa: ANN001
        nonlocal x
        if not enabled:
            stages.append(StageResult(name, "disabled", sample_rate_in=sample_rate, sample_rate_out=sample_rate))
            return
        t = time.perf_counter()
        before = level_db(x)
        x, status, notes = fn(x)
        stages.append(
            StageResult(
                name,
                status,
                (time.perf_counter() - t) * 1000,
                sample_rate_in=sample_rate,
                sample_rate_out=sample_rate,
                level_in_db=before,
                level_out_db=level_db(x),
                notes=notes,
            )
        )
        if keep and status == "ran":
            keep(name, x, sample_rate)

    timed(
        "highpass",
        opts.highpass,
        lambda a: (highpass(a, sample_rate, opts.highpass_hz), "ran", [f"{opts.highpass_hz:.0f} Hz"]),
    )

    def _gain(a: np.ndarray) -> tuple[np.ndarray, str, list[str]]:
        out, g = conservative_gain(a)
        if g == 1.0:
            return a, "bypassed", ["loud enough: unchanged"]
        return out, "ran", [f"x{g:.2f} ({20 * np.log10(g):+.1f} dB)"]

    timed("gain", opts.gain, _gain)

    # Noise suppression (CleanVoice service): noise only, not other voices.
    if not opts.noise_suppression:
        stages.append(StageResult("noise_suppression", "disabled", provider="cleanvoice"))
    else:
        t = time.perf_counter()
        outcome = await denoise_detailed(to_wav(x, sample_rate), threshold_db=1000)
        stage = StageResult(
            "noise_suppression",
            "unavailable",
            provider="cleanvoice",
            sample_rate_in=sample_rate,
            sample_rate_out=sample_rate,
            level_in_db=level_db(x),
        )
        if outcome.status in ("cleaned", "skipped"):
            cleaned, rate = decode_wav(outcome.audio)
            x = resample(cleaned, rate, sample_rate)
            stage.status = "ran" if outcome.status == "cleaned" else "bypassed"
            if outcome.snr_db:
                stage.notes.append(f"SNR {outcome.snr_db} dB (service estimate)")
        elif outcome.status == "failed":
            stage.status, stage.error = "failed", outcome.error
        stage.level_out_db = level_db(x)
        stage.ms = (time.perf_counter() - t) * 1000
        stages.append(stage)
        if keep and stage.status == "ran":
            keep("noise_suppression", x, sample_rate)

    # Voice isolation (Nearfield, 16 kHz): suppress the voices further from the microphone.
    if not opts.voice_isolation:
        stages.append(StageResult("voice_isolation", "disabled", provider="nearfield"))
    else:
        x_in, rate_in = x, sample_rate
        x, stage = await _once(
            shared,
            f"isolation:{opts.isolation_model}:{opts.isolation_post}",
            lambda: iso.isolate(x_in, rate_in, opts.isolation_model, opts.isolation_post, call_id=call_id),
        )
        stages.append(stage)
        if stage.status != "ran" and fallback == "reject":
            raise IsolationRejected(stage.error or stage.status)
        sample_rate = stage.sample_rate_out or sample_rate
        if keep and stage.status == "ran":
            keep("voice_isolation", x, sample_rate)

    # Enhancement (DeepFilterNet3, 48 kHz): noise, not voices. Lab only.
    if not opts.enhancement:
        stages.append(StageResult("enhancement", "disabled", provider="deepfilternet3"))
    else:
        x_in, rate_in = x, sample_rate
        after = "isolation" if opts.voice_isolation else "conditioning"
        x, stage = await _once(shared, f"enhancement:{after}", lambda: enh.enhance(x_in, rate_in))
        stages.append(stage)
        sample_rate = stage.sample_rate_out or sample_rate
        if keep and stage.status == "ran":
            keep("enhancement", x, sample_rate)

    listen, listen_rate = x, sample_rate

    # The STT branch: 16 kHz, the rate every engine here takes. The original profile skips it (bypass).
    if opts.profile == "original":
        stages.append(
            StageResult(
                "resample",
                "disabled",
                sample_rate_in=sample_rate,
                sample_rate_out=sample_rate,
                notes=["bypass: STT gets the recording as it is"],
            )
        )
    elif sample_rate != STT_RATE:
        t = time.perf_counter()
        x = await asyncio.to_thread(resample, x, sample_rate, STT_RATE)
        stages.append(
            StageResult(
                "resample",
                "ran",
                1000 * (time.perf_counter() - t),
                sample_rate_in=sample_rate,
                sample_rate_out=STT_RATE,
                notes=["for STT only"],
            )
        )
        sample_rate = STT_RATE
    else:
        stages.append(
            StageResult(
                "resample",
                "bypassed",
                sample_rate_in=sample_rate,
                sample_rate_out=sample_rate,
                notes=["already 16 kHz"],
            )
        )

    vad: VadResult | None = None
    detector = VADS.get(opts.vad)
    if detector is None:
        stages.append(StageResult("vad", "disabled"))
    elif not detector.available():
        stages.append(StageResult("vad", "unavailable", provider=opts.vad, error="model_not_configured"))
    else:
        t = time.perf_counter()
        settings = VadSettings(min_speech_ms=opts.min_speech_ms, min_silence_ms=opts.end_silence_ms, pad_ms=opts.pad_ms)
        vad = await asyncio.to_thread(detector.detect, x, sample_rate, settings)  # Silero: CPU work
        stages.append(
            StageResult(
                "vad",
                "ran",
                (time.perf_counter() - t) * 1000,
                provider=vad.engine,
                sample_rate_in=sample_rate,
                sample_rate_out=sample_rate,
                notes=[f"{len(vad.segments)} speech segment(s)"],
            )
        )

    if opts.trim and vad is not None:
        t = time.perf_counter()
        before_ms = len(x) / sample_rate * 1000
        x = trim_edges(x, sample_rate, vad.segments)
        stages.append(
            StageResult(
                "trim",
                "ran",
                (time.perf_counter() - t) * 1000,
                sample_rate_in=sample_rate,
                sample_rate_out=sample_rate,
                notes=[f"{before_ms - len(x) / sample_rate * 1000:.0f} ms removed (edges only)"],
            )
        )
    else:
        stages.append(StageResult("trim", "disabled"))

    if keep:
        keep("final", x, sample_rate)
    return PipelineOutput(
        samples=x,
        sample_rate=sample_rate,
        stages=stages,
        vad=vad,
        input_sample_rate=input_rate,
        input_duration_ms=input_ms,
        total_ms=(time.perf_counter() - started) * 1000,
        listen=listen,
        listen_rate=listen_rate,
    )


# ── live turns ──────────────────────────────────────────────────────


def live_options(route: str) -> ProcessingOptions | None:
    """What live turns of `route` ("browser" | "phone") get, or None when nothing is switched on."""
    isolate = flag("VOICE_ISOLATION_PHONE" if route == "phone" else "VOICE_ISOLATION_BROWSER")
    server_vad = env("SERVER_VAD", "off").lower()
    if not isolate and server_vad not in ("energy", "silero"):
        return None
    model = env("NEARFIELD_QUALITY", nearfield.DEFAULT_MODEL).lower()
    return ProcessingOptions(
        profile="isolation" if isolate else "minimal",
        voice_isolation=isolate,
        isolation_model=model if model in nearfield.LOOKAHEAD else nearfield.DEFAULT_MODEL,
        isolation_post=env("NEARFIELD_POST", nearfield.DEFAULT_POST).lower()
        if env("NEARFIELD_POST", nearfield.DEFAULT_POST).lower() in nearfield.POSTS
        else nearfield.DEFAULT_POST,
        vad=server_vad if server_vad in ("energy", "silero") else "off",
        trim=server_vad in ("energy", "silero"),
        end_silence_ms=500.0,
    )


def voice_filter_on(route: str) -> bool:
    """
    Whether live turns of `route` lose other people's voices before STT (voice isolation or the
    speaker check). Words a streaming model transcribed from the raw microphone skip both, so a
    page that streams must send the audio instead while this is on.
    """
    opts = live_options(route)
    return bool(opts and opts.voice_isolation) or speaker.enabled_for(route)


async def prepare_for_stt(wav: bytes, route: str, call_id: str | None = None) -> bytes:
    """
    A live turn's utterance before STT. With every flag off (the default) this returns `wav` itself.
    Raises IsolationRejected only under VOICE_ISOLATION_FALLBACK=reject.
    """
    opts = live_options(route)
    if opts is None:
        return wav
    try:
        samples, rate = decode_wav(wav)
    except ValueError:
        return wav
    fallback = "reject" if env("VOICE_ISOLATION_FALLBACK", "original").lower() == "reject" else "original"
    result = await run_pipeline(samples, rate, opts, fallback=fallback, call_id=call_id)
    iso_stage = result.stage("voice_isolation")
    if call_id and iso_stage and opts.voice_isolation:
        iso.note(call_id, iso_stage)  # the page's debug view shows what isolation did
        if iso.is_background(iso_stage):
            # What is left after isolation is far quieter than the caller: the room, not them.
            log.info("[audio] %s turn: background (%.0f dB below the caller)", route, iso_stage.below_caller_db)
            return to_wav(np.zeros(0, dtype=np.float32), STT_RATE)
    log.info(
        "[audio] %s turn: isolation=%s (%s ms) vad=%s total=%.0f ms",
        route,
        iso_stage.status if iso_stage else "-",
        round(iso_stage.ms) if iso_stage else 0,
        result.vad.engine if result.vad else "off",
        result.total_ms,
    )
    if result.vad is not None and not result.vad.segments:
        return to_wav(np.zeros(0, dtype=np.float32), result.sample_rate)  # no speech: STT hears silence
    return to_wav(result.samples, result.sample_rate)


async def prepare_streamed(wav: bytes, route: str, call_id: str, seq: int, samples: int) -> bytes:
    """
    `prepare_live` for a phrase the browser streamed while the caller spoke (app/audio/live_isolation.py):
    isolation has already run piece by piece, so only its last ~50 ms, the background check, the
    server VAD (if on) and the speaker check remain. Anything wrong with the stream: the uploaded
    `wav` goes through `prepare_live` as before.
    """
    opts = live_options(route)
    if not opts or not opts.voice_isolation:
        return await prepare_live(wav, route, call_id)
    try:
        got = await live_isolation.take(call_id, seq, samples)
    except Exception as err:  # noqa: BLE001
        log.warning("[audio] %s turn: streamed phrase unusable: %s", route, err)
        got = None
    if got is None:
        return await prepare_live(wav, route, call_id)
    try:
        out, stage = got
        iso.note(call_id, stage)
        if iso.is_background(stage):
            log.info("[audio] %s turn: background (%.0f dB below the caller)", route, stage.below_caller_db)
            return to_wav(np.zeros(0, dtype=np.float32), STT_RATE)
        if opts.vad in ("energy", "silero"):
            rest = await run_pipeline(out, STT_RATE, replace(opts, profile="minimal", voice_isolation=False))
            if rest.vad is not None and not rest.vad.segments:
                return to_wav(np.zeros(0, dtype=np.float32), STT_RATE)
            out = rest.samples
        clean = to_wav(out, STT_RATE)
        if speaker.enabled_for(route):
            clean, _ = await asyncio.to_thread(speaker.check, call_id, clean)
        log.info("[audio] %s turn: isolated while spoken (%.0f ms waited at the end)", route, stage.ms)
        return clean
    except Exception as err:  # noqa: BLE001
        log.warning("[audio] %s turn: streamed phrase failed, the uploaded audio used: %s", route, err)
        return await prepare_live(wav, route, call_id)


async def prepare_live(wav: bytes, route: str, call_id: str | None = None) -> bytes:
    """
    `prepare_for_stt` for a live turn that must never fail because of preprocessing: an unexpected
    error passes the original audio on; a rejection (fallback "reject") becomes silence, which STT
    reports as nothing heard, so the agent asks again instead of acting on untrusted audio.
    Then the speaker check (SPEAKER_CHECK) mutes voices that are not the caller's.
    """
    try:
        out = await prepare_for_stt(wav, route, call_id)
        if call_id and speaker.enabled_for(route):
            out, _ = await asyncio.to_thread(speaker.check, call_id, out)
        return out
    except IsolationRejected:
        log.warning("[audio] %s turn rejected: voice isolation unavailable (fallback=reject)", route)
        return to_wav(np.zeros(0, dtype=np.float32), STT_RATE)
    except Exception as err:  # noqa: BLE001
        log.warning("[audio] %s turn preprocessing failed, original audio used: %s", route, err)
        if call_id and speaker.enabled_for(route):
            # Still mute the voices that are not the caller's (check never raises).
            wav, _ = await asyncio.to_thread(speaker.check, call_id, wav)
        return wav
