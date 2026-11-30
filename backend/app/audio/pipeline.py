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
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace

import numpy as np

from app.audio import acceptance, callstate, live_isolation, nearfield, speaker
from app.audio import enhancement as enh
from app.audio import isolation as iso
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


def _silence() -> bytes:
    return to_wav(np.zeros(0, dtype=np.float32), STT_RATE)


class _UseUpload(Exception):
    """The streamed phrase cannot stand in for the uploaded WAV."""


Isolated = tuple[bytes, StageResult | None, bool]  # (audio, isolation stage or None, no speech)


def _iso_gate(stage: StageResult | None) -> dict:
    if stage is None:
        return {"status": "off"}
    return {
        "status": stage.status,
        "belowCallerDb": None if stage.below_caller_db is None else round(stage.below_caller_db, 1),
        "suppressed": iso.is_background(stage),
        "levelInDb": None if stage.level_in_db is None else round(stage.level_in_db, 1),
        "levelOutDb": None if stage.level_out_db is None else round(stage.level_out_db, 1),
    }


def _speaker_gate(decision: speaker.SpeakerDecision) -> dict:
    return {
        "status": decision.status,
        "verdict": decision.verdict,
        "reference": decision.reference,
        "score": None if decision.score is None else round(decision.score, 3),
        "threshold": decision.threshold,
        "keptMs": round(decision.kept_ms),
        "mutedMs": round(decision.muted_ms),
    }


def decide_phrase(
    call_id: str | None,
    raw: bytes,
    audio: bytes,
    stage: StageResult | None,
    no_speech: bool,
    check_speaker: bool,
) -> tuple[bytes, acceptance.Acceptance, speaker.SpeakerDecision | None]:
    """
    The acceptance decision for one phrase (app/audio/acceptance.py): `raw` as recorded, `audio` after
    isolation (`stage`; None: isolation off). Returns what STT gets if the phrase is kept, the decision
    and the speaker check's. Blocking (the speaker model): live turns run it in a worker thread. The
    per-call changes it makes are held by the caller (`settle`).
    """
    decision: speaker.SpeakerDecision | None = None
    gates: dict = {"isolation": _iso_gate(stage)}
    cue = acceptance.current_cue()
    if cue != acceptance.Cue():
        gates["cue"] = cue.as_json()
    if no_speech:
        return audio, acceptance.reject("no_speech", **gates), None
    if check_speaker and call_id and cue.enroll:
        # The caller tapped to speak so their voice can be learned: from this phrase only if clean.
        decision = speaker.enroll_deliberate(call_id, raw, audio if stage is not None else None)
        gates["speaker"] = _speaker_gate(decision)
        if decision.status == "enrolled":
            return audio, acceptance.accept("enrolled_deliberate", **gates), decision
        # Still their words (they asked to speak), so answered; nothing learned from them.
        result = acceptance.uncertain("enrollment_failed", **gates)
        result.teach = False
        return audio, result, decision
    reference = speaker.reference(call_id) if check_speaker and call_id else "none"
    if check_speaker and call_id and cue.first_turn == "tap" and reference == "none" and not cue.deliberate:
        # Tap-to-speak mode and nobody enrolled yet: a phrase the caller did not start is not taken.
        return audio, acceptance.uncertain("awaiting_first_user", "drop", **gates), None
    if check_speaker and call_id and cue.deliberate and reference != "none":
        # The caller tapped to speak (recovery after a rejection): kept whatever the voice check says;
        # reported, never learned from.
        heard = speaker.verify(call_id, audio if stage is not None else raw)
        gates["voice"] = heard.as_json()
        result = acceptance.accept("deliberate_turn", **gates)
        result.teach = False
        return audio, result, None
    if stage is not None and iso.is_background(stage):
        # Isolation left it far below the caller's level: the room, or the caller speaking quietly
        # (Nearfield keeps the NEAREST voice, and a quiet one can lose to the room). The voice decides.
        if not (check_speaker and call_id and speaker.reference(call_id) != "none"):
            return audio, acceptance.reject("isolation_suppressed", **gates), None
        # Asked of the audio as recorded and of what isolation left (quiet but cleaner): the room can
        # hide a quiet caller in either. Isolation is against the phrase, so the voice must clearly be
        # the caller's: the full threshold, not the interruption check's margin.
        as_heard = speaker.verify(call_id, raw)
        isolated = speaker.verify(call_id, audio)
        gates["voice"] = as_heard.as_json()
        gates["voiceIsolated"] = isolated.as_json()
        scored = [(v, src) for v, src in ((as_heard, raw), (isolated, audio)) if v.score is not None]
        best = max(scored, key=lambda pair: pair[0].score, default=None)
        if best is not None and best[0].verdict == "caller" and best[0].score >= speaker.threshold():
            audio, decision = speaker.check(call_id, best[1])
            gates["speaker"] = _speaker_gate(decision)
            return audio, acceptance.from_speaker(decision, gates, quiet=True), decision
        if best is not None and best[0].verdict == "other":
            return audio, acceptance.reject("not_the_caller", **gates), None
        return audio, acceptance.uncertain("suppressed_unverified", "drop", **gates), None
    if check_speaker and call_id:
        audio, decision = speaker.check(call_id, audio)
        gates["speaker"] = _speaker_gate(decision)
        return audio, acceptance.from_speaker(decision, gates), decision
    return audio, acceptance.accept("no_speaker_check", **gates), None


def settle(
    call_id: str | None,
    learned: list[callstate.Change],
    result: acceptance.Acceptance,
    decision: speaker.SpeakerDecision | None,
) -> None:
    """
    Pass on what the phrase taught the call only if it may teach (`learns`: a voice turned away never
    becomes the caller, isolation's near voice or the caller's level); its reports always. Then note it.
    """
    callstate.apply_each(learned if result.learns else callstate.keep_reports(learned))
    if result.learns and decision is not None and decision.swapped and call_id:
        # The caller turned out to be someone other than the call's first voice: isolation learned the
        # first voice as the near one, so it starts again from the caller's next phrase.
        callstate.change(lambda: iso.unprime(call_id))
    acceptance.note(call_id, result)


async def _accepted(
    route: str,
    call_id: str | None,
    raw: bytes,
    isolate: Callable[[], Awaitable[Isolated]],
    check_speaker: bool,
) -> bytes:
    """
    Isolation, the speaker check and the acceptance decision for one live phrase, with what the phrase
    teaches the call held until it is decided (`settle`). Returns what STT gets (silence when dropped).
    """
    started = time.perf_counter()
    with callstate.held() as learned:
        audio, stage, no_speech = await isolate()
        audio, result, decision = await asyncio.to_thread(
            decide_phrase, call_id, raw, audio, stage, no_speech, check_speaker
        )
    result.ms = (time.perf_counter() - started) * 1000
    settle(call_id, learned, result, decision)
    log.info(
        "[audio] %s turn: %s (%s) isolation=%s speaker=%s",
        route,
        result.decision,
        result.reason,
        stage.status if stage else "off",
        decision.verdict if decision else "-",
    )
    return audio if result.keeps else _silence()


def _clip_isolation(wav: bytes, route: str, call_id: str | None, opts: ProcessingOptions | None):  # noqa: ANN202
    async def run() -> Isolated:
        if opts is None:
            return wav, None, False
        try:
            samples, rate = decode_wav(wav)
        except ValueError:
            return wav, None, False
        fallback = "reject" if env("VOICE_ISOLATION_FALLBACK", "original").lower() == "reject" else "original"
        result = await run_pipeline(samples, rate, opts, fallback=fallback, call_id=call_id)
        stage = result.stage("voice_isolation") if opts.voice_isolation else None
        if call_id and stage:
            iso.note(call_id, stage)  # the page's debug view shows what isolation did
        log.info(
            "[audio] %s turn: isolation=%s (%s ms) vad=%s total=%.0f ms",
            route,
            stage.status if stage else "-",
            round(stage.ms) if stage else 0,
            result.vad.engine if result.vad else "off",
            result.total_ms,
        )
        no_speech = result.vad is not None and not result.vad.segments
        return to_wav(result.samples, result.sample_rate), stage, no_speech

    return run


async def prepare_for_stt(wav: bytes, route: str, call_id: str | None = None) -> bytes:
    """
    A live turn's utterance before STT, without the speaker check (`prepare_live` adds it). With every
    flag off (the default) this returns `wav` itself. Raises IsolationRejected only under
    VOICE_ISOLATION_FALLBACK=reject.
    """
    opts = live_options(route)
    if opts is None:
        return wav
    return await _accepted(route, call_id, wav, _clip_isolation(wav, route, call_id, opts), check_speaker=False)


async def prepare_streamed(wav: bytes, route: str, call_id: str, seq: int, samples: int) -> bytes:
    """
    `prepare_live` for a phrase the browser streamed while the caller spoke (app/audio/live_isolation.py):
    isolation has already run piece by piece, so only its last ~50 ms, the server VAD (if on), the
    speaker check and the acceptance decision remain. Anything wrong with the stream: the uploaded
    `wav` goes through `prepare_live` as before.
    """
    opts = live_options(route)
    if not opts or not opts.voice_isolation:
        return await prepare_live(wav, route, call_id)

    async def streamed() -> Isolated:
        try:
            got = await live_isolation.take(call_id, seq, samples)
        except Exception as err:  # noqa: BLE001
            log.warning("[audio] %s turn: streamed phrase unusable: %s", route, err)
            got = None
        if got is None:
            raise _UseUpload
        out, stage = got
        iso.note(call_id, stage)
        no_speech = False
        if opts.vad in ("energy", "silero"):
            rest = await run_pipeline(out, STT_RATE, replace(opts, profile="minimal", voice_isolation=False))
            no_speech = rest.vad is not None and not rest.vad.segments
            out = rest.samples
        log.info("[audio] %s turn: isolated while spoken (%.0f ms waited at the end)", route, stage.ms)
        return to_wav(out, STT_RATE), stage, no_speech

    try:
        return await _accepted(route, call_id, wav, streamed, check_speaker=speaker.enabled_for(route))
    except _UseUpload:
        return await prepare_live(wav, route, call_id)
    except Exception as err:  # noqa: BLE001
        log.warning("[audio] %s turn: streamed phrase failed, the uploaded audio used: %s", route, err)
        return await prepare_live(wav, route, call_id)


async def prepare_live(wav: bytes, route: str, call_id: str | None = None) -> bytes:
    """
    `prepare_for_stt` plus the speaker check (SPEAKER_CHECK), for a live turn that must never fail
    because of preprocessing: an unexpected error passes the original audio on; a rejection (fallback
    "reject") becomes silence, which STT reports as nothing heard, so the agent asks again instead of
    acting on untrusted audio.
    """
    opts = live_options(route)
    check = bool(call_id) and speaker.enabled_for(route)
    if opts is None and not check:
        return wav
    try:
        return await _accepted(route, call_id, wav, _clip_isolation(wav, route, call_id, opts), check)
    except IsolationRejected:
        log.warning("[audio] %s turn rejected: voice isolation unavailable (fallback=reject)", route)
        return _silence()
    except Exception as err:  # noqa: BLE001
        log.warning("[audio] %s turn preprocessing failed, original audio used: %s", route, err)
        if call_id and check:
            # Still mute the voices that are not the caller's (check never raises).
            wav, _ = await asyncio.to_thread(speaker.check, call_id, wav)
        return wav
