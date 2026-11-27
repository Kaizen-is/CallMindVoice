"""
Nearfield v2.3 voice isolation on onnxruntime: keeps the voice near the microphone, turns down the
people talking further away (and noise). 16 kHz, causal, one CPU thread.

Adapted from Ground State Foundry's `nearfield` 2.3.0 (src/nearfield/core.py,
https://github.com/ground-state-foundry/nearfield), Apache-2.0, code and weights; see
models/nearfield/NOTICE. Changes from the original: one ONNX session per model shared by every
stream (the original opens one per instance), a state snapshot/restore so a live call's later turns
start from what the model learned in its first turn, no soxr (callers pass 16 kHz), and the model
file is read from models/nearfield/ (NEARFIELD_MODEL overrides it, NEARFIELD_MODEL=off disables it).

How it decides: "the caller is the nearest voice heard so far in the call". A voice that speaks
before the caller does is let through until the caller starts; a background voice under the caller
comes out about 16 dB lower, not gone (the authors' own figures). It works at 16 kHz, so its output
carries sound up to 8 kHz only.

Post-processing ("post"): "none" = the network output as it is; "level" = volume levelling only
(quiet callers +18 dB at most, loud ones -12 dB, peaks limited); "default" also removes isolated
leftovers, pushes pauses down by up to 18 dB and softens everything above 5 kHz by 5 dB. Measured
26 Nov on benchmarks/stt-uz (docs/audio-resource-requirements.md): "default" takes 4.2 dB off the
4-8 kHz band of a clean voice (the duller sound) and "level" lifts a lone background voice by 9 dB;
"none" changed clean speech least and transcribed as well or better, so CallMind uses "none".

Models: only "best" (80 ms delay) is shipped. "fast" (48 ms) ran at the same speed here (0.14 s of
CPU per second of audio, one thread, i5-14400) and transcribed worse, so its weights were left out;
NEARFIELD_MODEL=<path> with NEARFIELD_QUALITY=fast uses a copy from the package's release.
"""

from __future__ import annotations

import copy
import hashlib
import logging
import threading
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from app.config import REPO_ROOT
from app.env import env

log = logging.getLogger("callmind.audio.nearfield")

SR = 16000
HOP = 128
N_FFT = 512
N_BINS = 257
LOOKAHEAD = {"fast": 2, "best": 6}  # frames of look-ahead (8 ms each): 48 ms / 80 ms of delay
MODEL_FILES = {"fast": "nearfield-v2.3.onnx", "best": "nearfield-v2.3-best.onnx"}
MODEL_SHA256 = {
    "fast": "d3634c3c12fc9c320f10d1665cf50910565852222d2e2c601e3acf9c04250d7c",
    "best": "ce966bc8c050c7a6cbbdab4b2fc831b4e19df259ea8a6bc1d2c0cf90e3c2053f",
}
DEFAULT_MODEL = "best"
DEFAULT_POST = "none"
_STATE_SHAPE = (4, 64, 128)


@dataclass(frozen=True)
class Post:
    """What happens to the separated caller before it is returned (the original's `Post`)."""

    level_db: float | None = -18.0
    blips: bool = True
    pause_db: float | None = 18.0
    tilt_db: float = -5.0


POSTS: dict[str, Post | None] = {
    "default": Post(),
    "level": Post(blips=False, pause_db=None, tilt_db=0.0),
    "none": None,
}


class _PostState:
    def __init__(self, p: Post) -> None:
        self.p = p
        f = np.arange(N_BINS) * (SR / N_FFT)
        self.tilt = 10 ** (p.tilt_db * np.clip((f - 3000.0) / 2000.0, 0, 1) / 20)
        self.gp = np.zeros(N_BINS)
        self.top, self.gate, self.hold = -60.0, 1.0, 0
        self.lvl, self.gain = -26.0, 1.0
        self.up, self.dn = 1 - np.exp(-8 / 150), 1 - np.exp(-8 / 3000)
        self.rel = np.exp(-8 / 80)

    def spec(self, Y: np.ndarray, X: np.ndarray) -> np.ndarray:  # noqa: N803 (spectra, as in the original)
        p = self.p
        s = self.tilt
        if p.blips:
            g = np.minimum(2.0, np.abs(Y) / (np.abs(X) + 1e-9))
            gl, gr = np.concatenate([g[:1], g[:-1]]), np.concatenate([g[1:], g[-1:]])
            pl, pr = np.concatenate([self.gp[:1], self.gp[:-1]]), np.concatenate([self.gp[1:], self.gp[-1:]])
            ref = np.maximum.reduce([pl, self.gp, pr, gl, gr]) * 1.5 + 0.03
            s = np.where(g > ref, s * ref / np.maximum(g, 1e-9), s)
            self.gp = g
        Y = Y * s
        if p.pause_db:
            e = float((Y.real**2 + Y.imag**2).sum())
            db = 10 * np.log10(e / (N_FFT * N_FFT * 0.375) * 2 + 1e-12)
            self.top = db if db > self.top else self.top - 0.004
            thr = max(-70.0, self.top - 32.0)
            want = 1.0
            if db >= thr:
                self.hold = 12
            elif self.hold > 0:
                self.hold -= 1
            else:
                want = 10 ** (max(-p.pause_db, db - thr) / 20)
            self.gate = want if want >= self.gate else self.gate * self.rel + want * (1 - self.rel)
            if self.gate < 1:
                Y = Y * self.gate
        return Y

    def time(self, y: np.ndarray) -> np.ndarray:
        p = self.p
        if p.level_db is None or len(y) == 0:
            return y
        db = 10 * np.log10(float(np.mean(y * y)) + 1e-12)
        if db > max(-55.0, self.lvl - 25.0):
            self.lvl += (self.up if db > self.lvl else self.dn) * (db - self.lvl)
        want = 10 ** (min(18.0, max(-12.0, p.level_db - self.lvl)) / 20)
        g1 = self.gain + (want - self.gain) * 0.08
        v = y * (self.gain + (g1 - self.gain) * np.arange(len(y)) / len(y))
        a = np.abs(v)
        v = np.where(a > 0.5, np.sign(v) * (0.5 + 0.45 * np.tanh((a - 0.5) / 0.45)), v)
        self.gain = g1
        return v


# ── shared sessions ─────────────────────────────────────────────────

_sessions: dict[str, object] = {}
_failed: set[str] = set()
_lock = threading.Lock()


def model_path(model: str = DEFAULT_MODEL) -> Path | None:
    override = env("NEARFIELD_MODEL").strip()
    if override.lower() in ("off", "0", "none"):
        return None
    return Path(override) if override else REPO_ROOT / "models" / "nearfield" / MODEL_FILES[model]


def _session(model: str):  # noqa: ANN202 (onnxruntime is optional)
    """One onnxruntime session per model for the whole process (sessions are safe to run from many threads)."""
    path = model_path(model)
    if path is None or not path.is_file():
        return None
    key = f"{model}:{path}"
    with _lock:
        if key in _sessions:
            return _sessions[key]
        if key in _failed:
            return None
        try:
            import onnxruntime as ort

            if not env("NEARFIELD_MODEL").strip():
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                if digest != MODEL_SHA256[model]:
                    raise ValueError(f"{path.name}: checksum mismatch")
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 1
            opts.inter_op_num_threads = 1
            sess = ort.InferenceSession(str(path), opts, providers=["CPUExecutionProvider"])
            _sessions[key] = sess
            log.info("[nearfield] %s model loaded from %s", model, path)
            return sess
        except Exception as err:  # noqa: BLE001
            _failed.add(key)
            log.warning("[nearfield] %s model could not be loaded: %s", model, err)
            return None


def available(model: str = DEFAULT_MODEL) -> bool:
    return _session(model) is not None


def installed_models() -> list[str]:
    """The models whose weights are present (only one is shipped; see models/nearfield/)."""
    out = []
    for m in MODEL_FILES:
        p = model_path(m)
        if p is not None and p.is_file():
            out.append(m)
    return out


@dataclass
class Snapshot:
    """What the model has learned about a call so far: its recurrent state and the levelling state."""

    state: np.ndarray
    post: _PostState | None


class NearfieldStream:
    """
    One stream (one call or one clip) at 16 kHz. `process` takes any number of samples and returns
    the cleaned samples that are ready (they come out `latency_samples` later); `flush` returns the
    rest, after which as many samples have come out as went in. Not thread-safe: one per call.
    """

    def __init__(self, model: str = DEFAULT_MODEL, post: str | Post | None = DEFAULT_POST) -> None:
        if model not in LOOKAHEAD:
            raise ValueError(f"model must be one of {sorted(LOOKAHEAD)}")
        sess = _session(model)
        if sess is None:
            raise RuntimeError("nearfield_unavailable")
        self.model = model
        self._sess = sess
        self._look = LOOKAHEAD[model]
        self.latency_samples = N_FFT + self._look * HOP
        self._post_cfg = POSTS[post] if isinstance(post, str) else post
        self._win = 0.5 - 0.5 * np.cos(2 * np.pi * np.arange(N_FFT) / N_FFT)
        self.reset()

    def reset(self, snapshot: Snapshot | None = None) -> None:
        """A fresh stream; with `snapshot`, one that remembers that call (buffers still start empty)."""
        self._state = np.zeros(_STATE_SHAPE, np.float32) if snapshot is None else snapshot.state.copy()
        self._buf = np.zeros(N_FFT // 2, np.float32)
        self._hist: list[np.ndarray] = []
        self._ola = np.zeros(N_FFT)
        self._skip = N_FFT // 2
        self._frames = 0
        self._n_in = 0
        self._n_out = 0
        if snapshot is not None and snapshot.post is not None and self._post_cfg is not None:
            self._post = copy.deepcopy(snapshot.post)
        else:
            self._post = _PostState(self._post_cfg) if self._post_cfg is not None else None

    def snapshot(self) -> Snapshot:
        return Snapshot(self._state.copy(), copy.deepcopy(self._post))

    def fork(self) -> NearfieldStream:
        """
        An independent copy, buffers included: flush it to read the rest of what came in so far
        while this stream goes on (a live phrase read at a pause, then continued).
        """
        twin = copy.copy(self)
        twin._state = self._state.copy()
        twin._buf = self._buf.copy()
        twin._hist = [h.copy() for h in self._hist]
        twin._ola = self._ola.copy()
        twin._post = copy.deepcopy(self._post)
        return twin

    def _run(self) -> np.ndarray:
        n = (len(self._buf) - N_FFT) // HOP + 1 if len(self._buf) >= N_FFT else 0
        if n == 0:
            return np.zeros(0, np.float32)
        fr = np.stack([self._buf[t * HOP : t * HOP + N_FFT] for t in range(n)]) * self._win
        self._buf = self._buf[n * HOP :]
        X = np.fft.rfft(fr, axis=1).astype(np.complex64)  # noqa: N806
        Xd = np.zeros_like(X)  # noqa: N806
        for t in range(n):  # the model finishes the frame from `look` frames back
            self._hist.append(X[t])
            if len(self._hist) > self._look:
                Xd[t] = self._hist.pop(0)

        def ri(z: np.ndarray) -> np.ndarray:
            return np.stack([z.real, z.imag], -1).astype(np.float32)

        y, self._state = self._sess.run(None, {"x": ri(X), "xd": ri(Xd), "state": self._state})
        Y = y[..., 0] + 1j * y[..., 1]  # noqa: N806
        out = []
        for t in range(n):
            self._frames += 1
            if self._frames <= self._look:
                continue
            yt = self._post.spec(Y[t], Xd[t]) if self._post is not None else Y[t]
            self._ola += np.fft.irfft(yt, N_FFT) * self._win
            hop = self._ola[:HOP] / 1.5
            self._ola = np.concatenate([self._ola[HOP:], np.zeros(HOP)])
            if self._skip:
                d = min(self._skip, HOP)
                hop = hop[d:]
                self._skip -= d
            out.append(self._post.time(hop) if self._post is not None else hop)
        return np.concatenate(out).astype(np.float32) if out else np.zeros(0, np.float32)

    def process(self, audio: np.ndarray) -> np.ndarray:
        audio = np.asarray(audio, np.float32)
        self._n_in += len(audio)
        out = []
        for i in range(0, max(len(audio), 1), SR):  # at most one second per model call: flat memory
            self._buf = np.concatenate([self._buf, audio[i : i + SR]])
            out.append(self._run())
        y = np.concatenate(out)
        self._n_out += len(y)
        return y

    def flush(self) -> np.ndarray:
        want = self._n_in - self._n_out
        pad = self.latency_samples + N_FFT + (-len(self._buf)) % HOP
        self._buf = np.concatenate([self._buf, np.zeros(pad, np.float32)])
        y = self._run()[: max(0, want)]
        self._n_out += len(y)
        return y


def clean(
    samples: np.ndarray,
    model: str = DEFAULT_MODEL,
    post: str | Post | None = DEFAULT_POST,
    start: Snapshot | None = None,
) -> tuple[np.ndarray, Snapshot]:
    """A whole 16 kHz clip, same length and time-aligned, and the stream's state at its end."""
    s = NearfieldStream(model, post)
    if start is not None:
        s.reset(start)
    y = np.concatenate([s.process(samples), s.flush()])
    return y[: len(samples)].astype(np.float32), s.snapshot()
