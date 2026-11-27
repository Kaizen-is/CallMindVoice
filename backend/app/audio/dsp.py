"""
Plain signal helpers for whole clips: conversion, high-pass, gain, levels, resampling, trimming.

Quality rules (26 Nov audit of "the processed voice sounds like a cheap microphone"):
  - `resample` is for whole clips: an FFT band-limit, flat to 0.94 of the new Nyquist frequency and
    with nothing folded back. The streaming polyphase filter in app/speech/resample.py (24 taps per
    phase, for live TTS) is NOT used for clips: from 48 to 16 kHz it was -2.3 dB at 6 kHz, -4.8 dB
    at 7 kHz, and let 9-10 kHz fold back at -14 to -22 dB, which is what dulled the lab's output.
  - `conservative_gain` raises only clearly quiet clips, at most 12 dB, to -3 dBFS peak, and never
    turns anything down: louder is not cleaner, and gain lifts noise as much as speech.
  - `trim_edges` cuts only silence before the first and after the last speech; pauses inside the
    speech stay as they were.
"""

import math
import struct

import numpy as np

from app.audio.types import SpeechSegment
from app.speech.resample import resample_pcm16


def to_pcm16(samples: np.ndarray) -> bytes:
    s = np.clip(samples.astype(np.float64), -1, 1)
    return np.where(s < 0, s * 0x8000, s * 0x7FFF).round().astype("<i2").tobytes()


def from_pcm16(pcm: bytes) -> np.ndarray:
    n = len(pcm) // 2
    return (np.frombuffer(pcm, dtype="<i2", count=n).astype(np.float64) / 32768).astype(np.float32)


def to_wav(samples: np.ndarray, sample_rate: int) -> bytes:
    pcm = to_pcm16(samples)
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(pcm),
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        sample_rate,
        sample_rate * 2,
        2,
        16,
        b"data",
        len(pcm),
    )
    return header + pcm


def speech_level_db(samples: np.ndarray, rate: int, frame_ms: float = 20.0, quantile: float = 0.9) -> float:
    """
    How loud the voice in a clip is: the 90th percentile of 20 ms frame levels (dBFS, -120 for
    silence). Unlike `level_db`, pauses and padding around a short word do not pull it down.
    """
    n = max(1, int(rate * frame_ms / 1000))
    frames = len(samples) // n
    if frames == 0:
        return level_db(samples)
    x = samples[: frames * n].astype(np.float64).reshape(frames, n)
    rms = np.sqrt(np.mean(np.square(x), axis=1))
    db = np.where(rms > 1e-6, 20 * np.log10(np.maximum(rms, 1e-12)), -120.0)
    return float(np.quantile(db, quantile))


def level_db(samples: np.ndarray) -> float:
    """RMS level in dBFS (-120 for silence)."""
    if not len(samples):
        return -120.0
    rms = float(np.sqrt(np.mean(np.square(samples.astype(np.float64)))))
    return 20 * math.log10(rms) if rms > 1e-6 else -120.0


def highpass(samples: np.ndarray, sample_rate: int, cutoff_hz: float = 75.0) -> np.ndarray:
    """
    Remove rumble, hum and desk thumps below `cutoff_hz` (the same 75 Hz the browser applies),
    with a soft 50 Hz-wide ramp so nothing rings. Zero phase: nothing shifts in time.
    """
    n = len(samples)
    if n < 64:
        return samples.copy()
    spectrum = np.fft.rfft(samples.astype(np.float64))
    freqs = np.fft.rfftfreq(n, 1 / sample_rate)
    ramp = np.clip((freqs - (cutoff_hz - 25)) / 50, 0, 1)
    gain = 0.5 - 0.5 * np.cos(np.pi * ramp)  # raised cosine 0 → 1
    return np.fft.irfft(spectrum * gain, n).astype(np.float32)


def normalize_gain(samples: np.ndarray, max_gain: float = 8.0, peak_target: float = 0.97) -> tuple[np.ndarray, float]:
    """Peak-normalize a quiet recording (at most `max_gain`×, as the browser does). Returns the gain used."""
    peak = float(np.max(np.abs(samples))) if len(samples) else 0.0
    gain = min(max_gain, peak_target / peak) if peak > 0 else 1.0
    return (samples * gain).astype(np.float32), gain


def resample(samples: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """
    Whole-clip resampling in the frequency domain: everything below 0.94 of the lower Nyquist
    frequency passes unchanged, a raised-cosine edge up to Nyquist, nothing above (no aliasing).
    Down only loses band; up adds none (16 kHz audio played at 48 kHz still stops at 8 kHz).
    """
    if src_rate == dst_rate or not len(samples):
        return samples.astype(np.float32)
    x = samples.astype(np.float64)
    pad = int(0.05 * src_rate)  # silence on both ends so the circular transform does not wrap the edges
    x = np.concatenate([np.zeros(pad), x, np.zeros(pad)])
    n_in = len(x)
    n_out = int(round(n_in * dst_rate / src_rate))
    spec = np.fft.rfft(x)
    nyq = min(src_rate, dst_rate) / 2
    freqs = np.fft.rfftfreq(n_in, 1 / src_rate)
    edge = np.clip((freqs - 0.94 * nyq) / (0.06 * nyq), 0, 1)
    spec *= 0.5 + 0.5 * np.cos(np.pi * edge)
    bins = n_out // 2 + 1
    out_spec = np.zeros(bins, dtype=complex)
    k = min(bins, len(spec))
    out_spec[:k] = spec[:k]
    y = np.fft.irfft(out_spec, n_out) * (n_out / n_in)
    a = int(round(pad * dst_rate / src_rate))
    want = int(round(len(samples) * dst_rate / src_rate))
    return y[a : a + want].astype(np.float32)


def stream_resample(samples: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """The streaming polyphase filter (app/speech/resample.py), for code that must match it sample for sample."""
    if src_rate == dst_rate:
        return samples
    return from_pcm16(resample_pcm16(to_pcm16(samples), src_rate, dst_rate))


def peak_db(samples: np.ndarray) -> float:
    """Sample peak in dBFS (-120 for silence)."""
    peak = float(np.max(np.abs(samples))) if len(samples) else 0.0
    return 20 * math.log10(peak) if peak > 1e-6 else -120.0


def clipped_samples(samples: np.ndarray, at: float = 0.999) -> int:
    """How many samples sit at full scale: a sign of clipping before or in processing."""
    return int(np.count_nonzero(np.abs(samples) >= at)) if len(samples) else 0


def dc_offset(samples: np.ndarray) -> float:
    return float(np.mean(samples)) if len(samples) else 0.0


def audio_stats(samples: np.ndarray, sample_rate: int) -> dict:
    """The quality facts the lab shows for every version."""
    return {
        "sampleRate": sample_rate,
        "durationMs": round(len(samples) / sample_rate * 1000) if sample_rate else 0,
        "peakDb": round(peak_db(samples), 1),
        "rmsDb": round(level_db(samples), 1),
        "clipped": clipped_samples(samples),
        "dcOffset": round(dc_offset(samples), 5),
    }


def conservative_gain(
    samples: np.ndarray, max_gain_db: float = 12.0, peak_target_db: float = -3.0, only_below_db: float = -12.0
) -> tuple[np.ndarray, float]:
    """
    Raise a clearly quiet clip (peak under `only_below_db`) so its peak reaches `peak_target_db`, by at
    most `max_gain_db`. Never lowers. Returns the samples and the linear gain used (1.0 = unchanged).
    """
    p = peak_db(samples)
    if p <= -120 or p >= only_below_db:
        return samples.astype(np.float32), 1.0
    gain = 10 ** (min(max_gain_db, peak_target_db - p) / 20)
    return (samples * gain).astype(np.float32), gain


def trim_edges(samples: np.ndarray, sample_rate: int, segments: list[SpeechSegment]) -> np.ndarray:
    """
    Only the silence before the first speech segment and after the last one is cut (the segments
    already carry their padding). Pauses between words and sentences are kept as they are.
    """
    if not segments:
        return np.zeros(0, dtype=np.float32)
    a = max(0, int(segments[0].start_ms * sample_rate / 1000))
    b = min(len(samples), int(math.ceil(segments[-1].end_ms * sample_rate / 1000)))
    return samples[a:b].astype(np.float32) if b > a else np.zeros(0, dtype=np.float32)


def keep_segments(
    samples: np.ndarray, sample_rate: int, segments: list[SpeechSegment], gap_ms: float = 120.0
) -> np.ndarray:
    """Only the speech segments, joined with a short silence between them (nothing when there are none)."""
    if not segments:
        return np.zeros(0, dtype=np.float32)
    gap = np.zeros(int(sample_rate * gap_ms / 1000), dtype=np.float32)
    parts: list[np.ndarray] = []
    for i, seg in enumerate(segments):
        a = max(0, int(seg.start_ms * sample_rate / 1000))
        b = min(len(samples), int(math.ceil(seg.end_ms * sample_rate / 1000)))
        if b > a:
            if i:
                parts.append(gap)
            parts.append(samples[a:b])
    return np.concatenate(parts).astype(np.float32) if parts else np.zeros(0, dtype=np.float32)
