"""
The preprocessing pipeline over one clip, and its use in front of live STT.

    decode → high-pass → gain → noise suppression → voice isolation → resample 16 kHz → VAD → trim

Every stage appends a StageResult with its real status and timing. The STT lab runs it with the
options the page sends; live turns run `prepare_for_stt` with the env flags (default: nothing
changes). Isolation runs at the input's own rate, before resampling, so a 48 kHz model gets the
full band when the input has it.

The Playground's "voice isolation" switch (per call, off by default) uses `isolate_turn`: the phrase
the page streamed while it was spoken (app/audio/live_isolation.py), else the uploaded WAV, through
Nearfield from the call's learned state, then the acceptance decision (app/audio/acceptance.py:
the background rule and the speaker check), which may turn the phrase away as not the caller's.
The flags below are separate and stay off.

Live flags (all off by default):
  VOICE_ISOLATION_BROWSER=1   isolate browser turns (Playground, demos) before STT
  VOICE_ISOLATION_PHONE=1     isolate phone turns (the bridge's utterances) before STT
  VOICE_ISOLATION_FALLBACK    original (default): isolation failed → STT gets the original audio;
                              reject: the turn counts as "nothing heard" — for flows where audio of
                              uncertain origin must not become trusted input
  SERVER_VAD                  off (default) | energy | silero: also trim live turns to speech
"""

import asyncio
import logging
import time
from dataclasses import dataclass

import numpy as np

from app.audio import acceptance, callstate, live_isolation, speaker
from app.audio import isolation as iso
from app.audio.dsp import highpass, keep_segments, level_db, normalize_gain, resample, to_wav
from app.audio.types import AudioProcessingResult, StageResult, VadResult
from app.audio.vad import VADS, VadSettings
from app.env import env
from app.speech.denoise import denoise_detailed
from app.speech.wav import decode_wav

log = logging.getLogger("callmind.audio")

STT_RATE = 16000
MAX_LAB_SECONDS = 120


def flag(name: str) -> bool:
    return env(name).strip().lower() in ("1", "true", "yes", "on")


@dataclass
class ProcessingOptions:
    highpass: bool = True
    gain: bool = True
    noise_suppression: bool = False
    voice_isolation: bool = False
    isolation_provider: str = iso.DEFAULT_PROVIDER
    vad: str = "energy"  # energy | silero | off
    trim: bool = False  # cut the final audio down to the detected speech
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

        for key in ("highpass", "gain", "trim"):
            if isinstance(d.get(key), bool):
                setattr(o, key, d[key])
        if isinstance(d.get("noiseSuppression"), bool):
            o.noise_suppression = d["noiseSuppression"]
        if isinstance(d.get("voiceIsolation"), bool):
            o.voice_isolation = d["voiceIsolation"]
        if d.get("isolationProvider") in iso.PROVIDERS:
            o.isolation_provider = d["isolationProvider"]
        if d.get("vad") in ("energy", "silero", "off"):
            o.vad = d["vad"]
        o.min_speech_ms = num("minSpeechMs", 50, 2000, o.min_speech_ms)
        o.end_silence_ms = num("endSilenceMs", 100, 3000, o.end_silence_ms)
        o.pad_ms = num("padMs", 0, 1000, o.pad_ms)
        return o


class IsolationRejected(Exception):
    """VOICE_ISOLATION_FALLBACK=reject and isolation could not run: the audio is not trusted."""


async def run_pipeline(
    samples: np.ndarray, sample_rate: int, opts: ProcessingOptions, *, keep=None, fallback: str = "original"
) -> AudioProcessingResult:
    """
    Run the stages on mono float samples. `keep(stage, samples, rate)` is called with each stage's
    output (the lab stores them for inspection). Never raises for a failing optional stage, except
    IsolationRejected under the "reject" fallback.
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
        x, notes = fn(x)
        stages.append(
            StageResult(
                name,
                "ran",
                (time.perf_counter() - t) * 1000,
                sample_rate_in=sample_rate,
                sample_rate_out=sample_rate,
                level_in_db=before,
                level_out_db=level_db(x),
                notes=notes,
            )
        )

    timed("highpass", opts.highpass, lambda a: (highpass(a, sample_rate), ["75 Hz"]))

    def _gain(a: np.ndarray) -> tuple[np.ndarray, list[str]]:
        out, g = normalize_gain(a)
        return out, [f"x{g:.2f}"]

    timed("gain", opts.gain, _gain)
    if keep and (opts.highpass or opts.gain):
        keep("conditioned", x, sample_rate)

    # Noise suppression (CleanVoice): noise only, not other voices.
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
            keep("denoised", x, sample_rate)

    # Voice isolation: suppress competing voices.
    provider = iso.provider(opts.isolation_provider)
    if not opts.voice_isolation:
        stages.append(StageResult("voice_isolation", "disabled", provider=opts.isolation_provider))
    elif provider is None or not provider.available():
        stage = StageResult(
            "voice_isolation", "unavailable", provider=opts.isolation_provider, error="provider_not_configured"
        )
        stages.append(stage)
        if fallback == "reject":
            raise IsolationRejected(stage.error)
    else:
        x, stage = await provider.process_clip(x, sample_rate)
        stages.append(stage)
        if stage.status != "ran" and fallback == "reject":
            raise IsolationRejected(stage.error)
        if keep and stage.status == "ran":
            keep("isolated", x, sample_rate)

    # The rate every STT engine here takes.
    if sample_rate != STT_RATE:
        t = time.perf_counter()
        x = resample(x, sample_rate, STT_RATE)
        stages.append(
            StageResult(
                "resample",
                "ran",
                1000 * (time.perf_counter() - t),
                sample_rate_in=sample_rate,
                sample_rate_out=STT_RATE,
            )
        )
        sample_rate = STT_RATE

    vad: VadResult | None = None
    detector = VADS.get(opts.vad)
    if detector is None:
        stages.append(StageResult("vad", "disabled"))
    elif not detector.available():
        stages.append(StageResult("vad", "unavailable", provider=opts.vad, error="model_not_configured"))
    else:
        t = time.perf_counter()
        settings = VadSettings(min_speech_ms=opts.min_speech_ms, min_silence_ms=opts.end_silence_ms, pad_ms=opts.pad_ms)
        vad = detector.detect(x, sample_rate, settings)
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
        x = keep_segments(x, sample_rate, vad.segments)
        stages.append(
            StageResult(
                "trim",
                "ran",
                (time.perf_counter() - t) * 1000,
                sample_rate_in=sample_rate,
                sample_rate_out=sample_rate,
                notes=[f"{before_ms - len(x) / sample_rate * 1000:.0f} ms removed"],
            )
        )
    else:
        stages.append(StageResult("trim", "disabled"))

    if keep:
        keep("final", x, sample_rate)
    return AudioProcessingResult(
        samples=x,
        sample_rate=sample_rate,
        stages=stages,
        vad=vad,
        input_sample_rate=input_rate,
        input_duration_ms=input_ms,
        total_ms=(time.perf_counter() - started) * 1000,
    )


# ── live turns ──────────────────────────────────────────────────────


def live_options(route: str) -> ProcessingOptions | None:
    """What live turns of `route` ("browser" | "phone") get, or None when nothing is switched on."""
    isolate = flag("VOICE_ISOLATION_PHONE" if route == "phone" else "VOICE_ISOLATION_BROWSER")
    server_vad = env("SERVER_VAD", "off").lower()
    if not isolate and server_vad not in ("energy", "silero"):
        return None
    return ProcessingOptions(
        highpass=False,  # the browser already did; the phone line is band-limited
        gain=False,
        noise_suppression=False,  # transcribe(clean=True) still runs CleanVoice as before
        voice_isolation=isolate,
        isolation_provider=env("VOICE_ISOLATION_PROVIDER", iso.DEFAULT_PROVIDER),
        vad=server_vad if server_vad in ("energy", "silero") else "off",
        trim=server_vad in ("energy", "silero"),
        end_silence_ms=500.0,
    )


async def prepare_for_stt(wav: bytes, route: str) -> bytes:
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
    result = await run_pipeline(samples, rate, opts, fallback=fallback)
    iso_stage = result.stage("voice_isolation")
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


async def prepare_live(wav: bytes, route: str) -> bytes:
    """
    `prepare_for_stt` for a live turn that must never fail because of preprocessing: an unexpected
    error passes the original audio on; a rejection (fallback "reject") becomes silence, which STT
    reports as nothing heard, so the agent asks again instead of acting on untrusted audio.
    """
    try:
        return await prepare_for_stt(wav, route)
    except IsolationRejected:
        log.warning("[audio] %s turn rejected: voice isolation unavailable (fallback=reject)", route)
        return to_wav(np.zeros(0, dtype=np.float32), STT_RATE)
    except Exception as err:  # noqa: BLE001
        log.warning("[audio] %s turn preprocessing failed, original audio used: %s", route, err)
        return wav


# ── the Playground's voice filter: isolation, then acceptance ───────
#
# From Sardorbek's develop branch (27-30 Nov 2026): app/audio/acceptance.py decides whether a phrase
# is the caller's, from what isolation did (`is_background`) and the speaker check
# (app/audio/speaker.py). `decide_phrase` and `settle` are his; tap-to-speak cues never arrive here
# (this Playground has no tap-to-speak), so every phrase is decided "hands free".

# One line per phrase in the API's journal (kept or dropped, and why). The app sets up no logging,
# so its other info lines stay hidden; these are what a test of the switch is read by.
voice_log = logging.getLogger("callmind.voice")
if not voice_log.handlers:
    _voice_handler = logging.StreamHandler()
    _voice_handler.setFormatter(logging.Formatter("%(message)s"))
    voice_log.addHandler(_voice_handler)
    voice_log.setLevel(logging.INFO)
    voice_log.propagate = False


def _silence() -> bytes:
    return to_wav(np.zeros(0, dtype=np.float32), STT_RATE)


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


async def _isolated(wav: bytes, call_id: str, phrase: tuple[int, int] | None) -> tuple[bytes, StageResult]:
    """
    The phrase through Nearfield from the call's state: as streamed while spoken (`phrase` = its
    number and how many samples count), else the uploaded WAV. A phrase isolation could not run on
    comes back as uploaded (the stage says why).
    """
    if phrase is not None:
        try:
            got = await live_isolation.take(call_id, phrase[0], phrase[1])
        except Exception as err:  # noqa: BLE001
            log.warning("[audio] playground phrase: the streamed audio is unusable: %s", err)
            got = None
        if got is not None:
            out, stage = got
            iso.note(call_id, stage)
            return to_wav(out, iso.RATE), stage
    samples, rate = decode_wav(wav)
    out, stage = await iso.isolate(samples, rate, iso.isolation_model(), iso.isolation_post(), call_id)
    if phrase is not None:
        stage.notes.append("the stream was incomplete: the uploaded phrase isolated")
    iso.note(call_id, stage)
    if stage.status != "ran":
        log.warning("[audio] playground phrase not isolated (%s): original audio used", stage.error or stage.status)
        return wav, stage
    return to_wav(out, stage.sample_rate_out), stage


async def isolate_turn(wav: bytes, call_id: str, phrase: tuple[int, int] | None = None) -> bytes:
    """
    A Playground phrase with the page's voice isolation switch on: isolated (`_isolated`), then
    decided (`decide_phrase`: far below the caller's level after isolation, or another voice than the
    caller's by the speaker check, it is not the caller's). What the phrase teaches the call is held
    until it is decided (`settle`). Returns what STT hears: the phrase (other voices muted), or
    silence (nothing heard) when it was turned away. Never fails a turn: an unexpected error passes
    the original audio on. Without the speaker model the check reports "unavailable" and the
    background rule decides alone. The model loads on first use (~40 MB), in the worker thread.
    """
    started = time.perf_counter()
    try:
        with callstate.held() as learned:
            audio, stage = await _isolated(wav, call_id, phrase)
            audio, result, decision = await asyncio.to_thread(decide_phrase, call_id, wav, audio, stage, False, True)
    except Exception as err:  # noqa: BLE001
        log.warning(
            "[audio] playground voice filter failed after %.0f ms, original audio used: %s",
            (time.perf_counter() - started) * 1000,
            err,
        )
        return wav
    result.ms = (time.perf_counter() - started) * 1000
    settle(call_id, learned, result, decision)
    voice_log.info(
        "[voice] call %s phrase%s: %s %s (%s) %.0f ms; isolation %s%s%s; speaker %s",
        call_id[-6:],
        "" if phrase is None else f" {phrase[0]}",
        "kept" if result.keeps else "DROPPED",
        result.decision,
        result.reason,
        result.ms,
        stage.status,
        " streamed" if any(n.startswith("streamed while spoken") for n in stage.notes) else "",
        "" if stage.below_caller_db is None else f", {stage.below_caller_db:.1f} dB below the caller",
        "-"
        if decision is None
        else decision.status
        if decision.status in ("unavailable", "no_speech")
        else f"{decision.verdict} {decision.reference}"
        + ("" if decision.score is None else f" score {decision.score:.2f}")
        + (f" muted {decision.muted_ms / 1000:.1f} s" if decision.muted_ms else ""),
    )
    return audio if result.keeps else _silence()
