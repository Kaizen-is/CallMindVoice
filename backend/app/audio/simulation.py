"""
A live call simulated over one recording, for the Audio Processing Lab (POST /audio/simulate).

The lab's profiles process a file on its own, but in a call two checks depend on what came before:
voice isolation starts each phrase from the model state learned on the caller's first phrase and
measures it against the caller's voice level (`below_caller_db`, the background check), and the
speaker check compares each phrase with the voice learned from that first phrase. Here a stretch
of the file plays the caller's first phrase (by default the first phrase found), and the rest is
cut into phrases the way the browser would (a phrase ends after 1.1 s of quiet, at most 30 s),
each going through the same steps as a live browser turn: isolation from the call's state, the
background check, the speaker check. What the agent would have heard is put back on the file's
timeline, so it can be played and transcribed against the original.

The checks run whatever the live flags say (the point is to see them), with the lab's Nearfield
model and post. A throwaway call id; its state is dropped at the end.
"""

import time
import uuid
from dataclasses import dataclass

import numpy as np

from app.audio import isolation as iso
from app.audio import nearfield, speaker
from app.audio.dsp import resample, to_wav
from app.audio.types import SpeechSegment
from app.audio.vad import VADS, VadSettings
from app.speech.wav import decode_wav

RATE = 16000
PHRASE_END_MS = 1100.0  # the browser ends a phrase after this much quiet
MAX_PHRASE_MS = 30_000.0  # and never lets one run longer
PAD_MS = 200.0


@dataclass
class Phrase:
    start_ms: float
    end_ms: float
    raw: np.ndarray  # 16 kHz, as sent
    heard: np.ndarray  # what STT would get (same length; silence where nothing is kept)
    outcome: str  # first | caller | partly | not_caller | background | no_speech
    isolation: dict | None
    speaker: dict | None


@dataclass
class Simulation:
    phrases: list[Phrase]
    heard: np.ndarray
    isolation_used: bool
    speaker_used: bool
    total_ms: float


def phrases_of(x: np.ndarray, skip: tuple[float, float] | None = None) -> list[SpeechSegment]:
    """Where the browser would cut phrases (a quiet of PHRASE_END_MS ends one), outside `skip`."""
    vad = VADS["silero"] if VADS["silero"].available() else VADS["energy"]
    segs = vad.detect(x, RATE, VadSettings(min_silence_ms=PHRASE_END_MS, pad_ms=PAD_MS)).segments
    out: list[SpeechSegment] = []
    for s in segs:
        parts = [(s.start_ms, s.end_ms)]
        if skip is not None:
            a, b = skip
            pieces = ((s.start_ms, min(s.end_ms, a)), (max(s.start_ms, b), s.end_ms))
            parts = [(lo, hi) for lo, hi in pieces if hi - lo > 0]
        for lo, hi in parts:
            while hi - lo > MAX_PHRASE_MS:
                out.append(SpeechSegment(lo, lo + MAX_PHRASE_MS))
                lo += MAX_PHRASE_MS
            if hi - lo >= 250:
                out.append(SpeechSegment(lo, hi))
    return out


def _cut(x: np.ndarray, start_ms: float, end_ms: float) -> np.ndarray:
    return x[int(start_ms * RATE / 1000) : int(end_ms * RATE / 1000)]


def _iso_brief(stage) -> dict:  # noqa: ANN001
    return {
        "status": stage.status,
        "ms": round(stage.ms),
        "belowCallerDb": None if stage.below_caller_db is None else round(stage.below_caller_db, 1),
        "background": iso.is_background(stage),
        "error": stage.error,
    }


def simulate(
    samples: np.ndarray,
    rate: int,
    caller: tuple[float, float] | None = None,
    model: str = nearfield.DEFAULT_MODEL,
    post: str = nearfield.DEFAULT_POST,
) -> Simulation:
    """The call over `samples`; `caller` is the first phrase's (start_ms, end_ms), default: the first found."""
    started = time.perf_counter()
    x = (samples if rate == RATE else resample(samples, rate, RATE)).astype(np.float32)
    use_iso = nearfield.available(model)
    use_speaker = speaker.available()
    if caller is None:
        found = phrases_of(x)
        caller = (found[0].start_ms, found[0].end_ms) if found else (0.0, min(len(x) / RATE * 1000, 5000.0))
    total_ms = len(x) / RATE * 1000
    caller = (max(0.0, caller[0]), min(total_ms, caller[1]))
    call_id = f"lab-{uuid.uuid4().hex}"
    heard_all = np.zeros(len(x), np.float32)
    phrases: list[Phrase] = []
    try:
        for i, seg in enumerate([SpeechSegment(*caller), *phrases_of(x, caller)]):
            raw = _cut(x, seg.start_ms, seg.end_ms)
            out, iso_info, sp_info, outcome = raw, None, None, "caller"
            if use_iso:
                out, stage = iso.isolate_sync(raw, RATE, model, post, call_id=call_id)
                iso_info = _iso_brief(stage)
                if iso_info["background"]:
                    out, outcome = np.zeros(len(raw), np.float32), "background"
            if use_speaker and outcome != "background":
                wav, decision = speaker.check(call_id, to_wav(out, RATE))
                sp_info = decision.as_json()
                checked, _ = decode_wav(wav)  # other voices muted (unchanged when nothing was)
                if len(checked) == len(out):
                    out = checked
                if decision.status in ("no_speech", "learning") and i > 0:
                    outcome = "no_speech"
                elif decision.muted_ms and not decision.kept_ms:
                    outcome = "not_caller"
                elif decision.muted_ms:
                    outcome = "partly"
            if i == 0:
                outcome = "first"
            heard = np.zeros(len(raw), np.float32)
            heard[: len(out)] = out[: len(raw)]
            a = int(seg.start_ms * RATE / 1000)
            heard_all[a : a + len(heard)] = heard
            phrases.append(Phrase(seg.start_ms, seg.end_ms, raw, heard, outcome, iso_info, sp_info))
    finally:
        iso.forget(call_id)
        speaker.forget(call_id)
    return Simulation(phrases, heard_all, use_iso, use_speaker, (time.perf_counter() - started) * 1000)
