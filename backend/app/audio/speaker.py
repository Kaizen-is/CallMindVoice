"""
Speaker check: keep the caller's voice, mute other people's, before speech recognition.

No voice memo: the caller's voiceprint is learned from their own first turn(s) of the call, kept in
memory for that call only (CALL_TTL_S), never written to disk and never used for anything else. It
is NOT authentication and must never be treated as such.

Each utterance is split into speech pieces (Silero VAD, else the energy VAD). Pieces of at least
MIN_JUDGE_MS get a voiceprint (TitaNet small, NVIDIA NeMo, on sherpa-onnx; ~11 ms per second of audio
on one CPU thread) compared with the caller's by cosine similarity: below SPEAKER_CHECK_THRESHOLD the
piece is muted. Shorter pieces follow the nearest judged piece (too short to judge alone).

First turn: the longest piece defines a CANDIDATE voiceprint (the person at the mic usually speaks
most); pieces that agree with it are enrolled together, nothing is muted. A first phrase whose judged
speech mostly disagrees with its longest piece (two people talking at once) enrolls nothing.

Short first phrases ("Ha", "Assalomu alaykum"), each with too little speech to learn from: the speech
of the call's consecutive kept ones is collected (memory only, at most POOL_MAX_MS, forgotten with
the call) and enrols a candidate once it adds up to MIN_ENROLL_MS, if the phrases agree with each
other (`_gather`: the halves by ENROLL_CONSISTENCY, each phrase with the longest by the threshold);
if not, the collection is dropped and starts again.

The first voice heard may be a colleague's (the caller had not spoken yet), so the candidate is not
trusted to mute anyone until a later phrase matches it ("confirmed"). Until then a phrase that does
not match is kept, reported as uncertain, and remembered as a challenger; when the next mismatching
phrase matches the challenger instead, the two agreeing phrases become the caller's voiceprint and
the first voice is dropped ("reassigned"). A confirmed voiceprint then stays as it is: no phrase
refreshes it, so a louder voice cannot drift it towards someone else.

Deliberate enrollment (the Playground's "tap to speak" first turn, `enroll_deliberate`): the phrase
the caller started on purpose is learned as a LOCKED voiceprint, but only if it is clean: enough
speech, its two halves the same voice, and the voice as recorded the same as what isolation kept (a
second voice mixed in pulls them apart). Otherwise nothing is learned and the page asks again. A
locked voiceprint changes only by another deliberate, clean enrollment (re-enrollment).

Calibrated 26 Nov on benchmarks/stt-uz (10 speakers, 1 s pieces): caller lowest score 0.47, other
speakers highest 0.52; at 0.40, 0% of the caller's pieces were muted and ~3% of other voices' kept.
Those speakers each used their own microphone, which helps; two people at one mic score closer.

Env: SPEAKER_CHECK (off | browser), SPEAKER_CHECK_THRESHOLD (0.40), SPEAKER_MODEL (path, or off).
"""

import hashlib
import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from app.audio import callstate
from app.audio.dsp import level_db, resample, to_wav
from app.audio.types import SpeechSegment
from app.audio.vad import VADS, VadSettings
from app.config import REPO_ROOT
from app.env import env
from app.speech.wav import decode_wav

log = logging.getLogger("callmind.audio.speaker")

RATE = 16000
MIN_JUDGE_MS = 800  # shorter pieces cannot be judged reliably on their own
MIN_ENROLL_MS = 1500  # speech needed to learn the caller's voice
# Deliberate enrollment (measured 30 Nov on 10 speakers, 4 s first phrases): clean and quiet-babble
# phrases all pass; a colleague talking at the same time at the caller's level passes 3 in 10, 6 dB
# louder 1 in 10, and none of those that pass gave a voiceprint that misses the caller.
ENROLL_CONSISTENCY = 0.35  # the phrase's first and second half must be this alike (one voice throughout)
ENROLL_CLEAN = 0.60  # the voice as recorded vs what isolation kept (another voice mixed in pulls them apart)
MAX_ENROLL_DISAGREE = 0.5  # a first phrase whose judged speech mostly disagrees enrolls nothing
POOL_MAX_MS = 3000  # speech kept from short first phrases until they can enrol a candidate
MAX_POOLS = 200
CALL_TTL_S = 30 * 60
MAX_CALLS = 2000
FADE_MS = 15
SEGMENTS = VadSettings(threshold=0.5, neg_threshold=0.35, min_speech_ms=150, min_silence_ms=250, pad_ms=80)


def threshold() -> float:
    try:
        return float(env("SPEAKER_CHECK_THRESHOLD", "0.40"))
    except ValueError:
        return 0.40


def enabled_for(route: str) -> bool:
    return route == "browser" and env("SPEAKER_CHECK", "off").strip().lower() in ("browser", "1", "on", "true")


# ── the model (one per process) ─────────────────────────────────────

_lock = threading.Lock()
_extractor = None
_extractor_path = ""


def _model_path() -> str | None:
    override = env("SPEAKER_MODEL")
    if override.lower() == "off":
        return None
    path = Path(override) if override else REPO_ROOT / "models" / "speaker" / "nemo_en_titanet_small.onnx"
    return str(path) if path.is_file() else None


def _load():  # noqa: ANN202
    global _extractor, _extractor_path
    path = _model_path()
    if not path:
        return None
    with _lock:
        if _extractor is not None and _extractor_path == path:
            return _extractor
        try:
            import sherpa_onnx  # noqa: PLC0415 - optional dependency (the "zipformer" extra)

            config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=path, num_threads=1)
            _extractor = sherpa_onnx.SpeakerEmbeddingExtractor(config)
            _extractor_path = path
            return _extractor
        except Exception as err:  # noqa: BLE001
            log.warning("[speaker] model could not be loaded: %s", err)
            return None


def available() -> bool:
    return _load() is not None


def set_embedder(fn) -> None:  # noqa: ANN001
    """Tests: replace the model with `fn(samples) -> vector` (None restores the real one)."""
    global _test_embedder
    _test_embedder = fn


_test_embedder = None


def embed(samples: np.ndarray) -> np.ndarray:
    """A unit-length voiceprint of 16 kHz mono speech."""
    if _test_embedder is not None:
        v = np.asarray(_test_embedder(samples), dtype=np.float64)
    else:
        extractor = _load()
        if extractor is None:
            raise RuntimeError("speaker_model_unavailable")
        stream = extractor.create_stream()
        stream.accept_waveform(RATE, samples.astype(np.float32))
        stream.input_finished()
        v = np.asarray(extractor.compute(stream), dtype=np.float64)
    norm = float(np.linalg.norm(v))
    return v / norm if norm > 0 else v


# ── per-call voiceprints (memory only) ──────────────────────────────


@dataclass
class Voiceprint:
    vector: np.ndarray
    speech_ms: float
    updated: float
    # False until a later phrase matches the first voice (see the module notes).
    confirmed: bool = False
    # The voice of the last phrase that did not match an unconfirmed voiceprint.
    challenger: np.ndarray | None = None
    # Learned from a deliberate, clean phrase: changes only by re-enrollment.
    locked: bool = False


@dataclass
class Piece:
    start_ms: float
    end_ms: float
    score: float | None  # None: too short to judge on its own
    kept: bool

    def as_json(self) -> dict:
        return {
            "startMs": round(self.start_ms),
            "endMs": round(self.end_ms),
            "score": None if self.score is None else round(self.score, 3),
            "kept": self.kept,
        }


@dataclass
class SpeakerDecision:
    status: str  # enrolled | checked | learning (too little speech to enroll) | no_speech | unavailable
    kept_ms: float = 0.0
    muted_ms: float = 0.0
    pieces: list[Piece] = field(default_factory=list)
    threshold: float = 0.0
    ms: float = 0.0
    # What the phrase says about whose voice it is:
    #   candidate   the call's first voice, enrolled now (not yet trusted)
    #   caller      matches the voiceprint      other   clearly does not (all muted)
    #   mixed       the caller and other voices (the others muted)
    #   uncertain   does not match a voiceprint that is not confirmed yet: kept
    #   reassigned  agreed with the previous uncertain phrase: they are the caller now
    #   short       too little speech to judge  none    nothing to judge (learning, no speech)
    verdict: str = "none"
    reference: str = "none"  # none | candidate | confirmed | locked: the voiceprint after this phrase
    score: float | None = None  # the best match in the phrase
    note: str = ""

    @property
    def swapped(self) -> bool:
        return self.verdict == "reassigned"

    def as_json(self) -> dict:
        return {
            "status": self.status,
            "verdict": self.verdict,
            "reference": self.reference,
            "score": None if self.score is None else round(self.score, 3),
            "keptMs": round(self.kept_ms),
            "mutedMs": round(self.muted_ms),
            "threshold": self.threshold,
            "ms": round(self.ms, 1),
            "pieces": [p.as_json() for p in self.pieces],
            **({"note": self.note} if self.note else {}),
        }


_prints: OrderedDict[str, Voiceprint] = OrderedDict()
_recent: OrderedDict[tuple[str, str], tuple[bytes, SpeakerDecision]] = OrderedDict()
_last: dict[str, SpeakerDecision] = {}
# The speech of a call's short first phrases (no voiceprint yet), and when it last grew.
_pools: OrderedDict[str, tuple[list[np.ndarray], float]] = OrderedDict()
_store_lock = threading.Lock()


def _purge(now: float) -> None:
    for cid in [c for c, p in _prints.items() if now - p.updated > CALL_TTL_S]:
        _prints.pop(cid, None)
        _last.pop(cid, None)
    while len(_prints) > MAX_CALLS:
        cid, _ = _prints.popitem(last=False)
        _last.pop(cid, None)
    while len(_recent) > 64:
        _recent.popitem(last=False)
    for cid in [c for c, (_, at) in _pools.items() if now - at > CALL_TTL_S]:
        _pools.pop(cid, None)
    # Decisions of calls that never enrolled (and whose hang-up never came) go too.
    for cid in [c for c in _last if c not in _prints][: max(0, len(_last) - MAX_CALLS)]:
        _last.pop(cid, None)


def forget(call_id: str) -> None:
    with _store_lock:
        _prints.pop(call_id, None)
        _last.pop(call_id, None)
        _pools.pop(call_id, None)
        for key in [k for k in _recent if k[0] == call_id]:
            _recent.pop(key, None)


def last_decision(call_id: str) -> SpeakerDecision | None:
    with _store_lock:
        return _last.get(call_id)


def reference(call_id: str) -> str:
    """none | candidate | confirmed | locked: what the call's voiceprint is worth right now."""
    with _store_lock:
        known = _prints.get(call_id)
        if known is None:
            return "none"
        return "locked" if known.locked else "confirmed" if known.confirmed else "candidate"


def reset() -> None:
    with _store_lock:
        _prints.clear()
        _recent.clear()
        _last.clear()
        _pools.clear()


# ── the check ───────────────────────────────────────────────────────


def _segments(samples: np.ndarray) -> list[SpeechSegment]:
    vad = VADS["silero"] if VADS["silero"].available() else VADS["energy"]
    segs = vad.detect(samples, RATE, SEGMENTS).segments
    if not segs and vad.name == "energy" and level_db(samples) > -45:
        # The energy VAD measures speech against the clip's own quiet part; a clip that is speech
        # from end to end has none. Judge it whole rather than call it silence.
        segs = [SpeechSegment(0.0, len(samples) / RATE * 1000)]
    return segs


def _cut(samples: np.ndarray, seg: SpeechSegment) -> np.ndarray:
    return samples[int(seg.start_ms * RATE / 1000) : int(seg.end_ms * RATE / 1000)]


def _mute(samples: np.ndarray, pieces: list[Piece]) -> np.ndarray:
    out = samples.copy()
    fade = int(RATE * FADE_MS / 1000)
    for p in pieces:
        if p.kept:
            continue
        a, b = int(p.start_ms * RATE / 1000), min(len(out), int(p.end_ms * RATE / 1000))
        gain = np.zeros(b - a, dtype=np.float32)
        n = min(fade, (b - a) // 2)
        if n:
            gain[:n] = np.linspace(1, 0, n)
            gain[-n:] = np.linspace(0, 1, n)
        out[a:b] *= gain
    return out


def _touch(call_id: str, known: Voiceprint) -> None:
    with _store_lock:
        known.updated = time.time()
        if call_id in _prints:
            _prints.move_to_end(call_id)


def _pool_add(call_id: str, speech: np.ndarray) -> None:
    with _store_lock:
        phrases = [*_pools.pop(call_id, ([], 0.0))[0], speech]
        while len(phrases) > 1 and sum(len(p) for p in phrases) > POOL_MAX_MS * RATE / 1000:
            phrases.pop(0)
        _pools[call_id] = (phrases, time.time())
        while len(_pools) > MAX_POOLS:
            _pools.popitem(last=False)


def _pool_drop(call_id: str) -> None:
    with _store_lock:
        _pools.pop(call_id, None)


def _gather(
    call_id: str, samples: np.ndarray, segs: list[SpeechSegment], pieces: list[Piece], limit: float
) -> SpeakerDecision:
    """
    A first phrase with too little speech to learn from alone: collected with the call's earlier such
    phrases (only a kept phrase adds to them: the change is held like any other). Together they enrol
    a candidate once they reach MIN_ENROLL_MS, if they agree: the two halves of their speech
    (ENROLL_CONSISTENCY), and every phrase with VERIFY_MIN_SPEECH_MS of speech with the longest one.
    Stricter than one phrase's pieces (MAX_ENROLL_DISAGREE: mostly agree), because with two or three
    separate turns "mostly" lets a shorter second voice be outvoted and learned along (two speakers'
    1 s replies, benchmarks/stt-uz: 2 of 10 pairs enrolled that way, 1 of 10 with this rule; one
    speaker's: 7 of 10 either way). If they disagree, the collection is dropped and starts again.
    """
    speech_ms = sum(s.end_ms - s.start_ms for s in segs)
    speech = np.concatenate([_cut(samples, s) for s in segs])
    with _store_lock:
        phrases = [*_pools.get(call_id, ([], 0.0))[0], speech]
    total_ms = sum(len(p) for p in phrases) * 1000 / RATE
    if total_ms < MIN_ENROLL_MS:
        callstate.change(lambda: _pool_add(call_id, speech))
        return SpeakerDecision("learning", speech_ms, 0, pieces, limit, note="too_little_speech")
    judged = [p for p in phrases if len(p) * 1000 / RATE >= VERIFY_MIN_SPEECH_MS]
    if not judged:
        callstate.change(lambda: _pool_add(call_id, speech))
        return SpeakerDecision("learning", speech_ms, 0, pieces, limit, note="too_little_speech")
    together = np.concatenate(phrases)
    half = len(together) // 2
    consistency = float(embed(together[:half]) @ embed(together[half:]))
    longest = max(judged, key=len)
    ref = embed(longest)
    if consistency < ENROLL_CONSISTENCY or any(float(embed(p) @ ref) < limit for p in judged if p is not longest):
        callstate.change(lambda: _pool_drop(call_id))
        return SpeakerDecision("learning", speech_ms, 0, pieces, limit, score=consistency, note="overlapped")
    vector = embed(np.concatenate(judged))

    def enrol() -> None:
        with _store_lock:
            _pools.pop(call_id, None)
            _prints.setdefault(call_id, Voiceprint(vector, total_ms, time.time()))

    callstate.change(enrol)
    return SpeakerDecision(
        "enrolled",
        speech_ms,
        0,
        pieces,
        limit,
        verdict="candidate",
        reference="candidate",
        score=consistency,
        note=f"learned from {len(phrases)} short phrases",
    )


def _decide(call_id: str, samples: np.ndarray) -> tuple[np.ndarray | None, SpeakerDecision]:
    """The utterance with other voices muted (None: unchanged), and what was decided."""
    limit = threshold()
    segs = _segments(samples)
    if not segs:
        return None, SpeakerDecision("no_speech", threshold=limit)
    lengths = [s.end_ms - s.start_ms for s in segs]
    judged = [i for i, n in enumerate(lengths) if n >= MIN_JUDGE_MS]
    with _store_lock:
        known = _prints.get(call_id)

    if known is None:
        # First turn: the longest piece defines a candidate; pieces that agree are enrolled with it.
        pieces = [Piece(s.start_ms, s.end_ms, None, True) for s in segs]
        if not judged or sum(lengths) < MIN_ENROLL_MS:
            return None, _gather(call_id, samples, segs, pieces, limit)
        longest = max(judged, key=lambda i: lengths[i])
        ref = embed(_cut(samples, segs[longest]))
        enroll = [longest]
        for i in judged:
            if i != longest:
                score = float(embed(_cut(samples, segs[i])) @ ref)
                pieces[i].score = score
                if score >= limit:
                    enroll.append(i)
        pieces[longest].score = 1.0
        enroll_ms = sum(lengths[i] for i in enroll)
        judged_ms = sum(lengths[i] for i in judged)
        if enroll_ms < judged_ms * (1 - MAX_ENROLL_DISAGREE):
            # Two voices at once: learning from it could make the wrong person the caller, so nothing
            # is enrolled (nor kept from short phrases before it); the next phrase tries again.
            callstate.change(lambda: _pool_drop(call_id))
            return None, SpeakerDecision("learning", sum(lengths), 0, pieces, limit, note="overlapped")
        vector = embed(np.concatenate([_cut(samples, segs[i]) for i in sorted(enroll)]))

        def enrol() -> None:
            with _store_lock:
                _pools.pop(call_id, None)
                _prints.setdefault(call_id, Voiceprint(vector, enroll_ms, time.time()))

        callstate.change(enrol)  # held during a prefetch: only the phrase the turn uses enrols
        return None, SpeakerDecision(
            "enrolled", sum(lengths), 0, pieces, limit, verdict="candidate", reference="candidate"
        )

    pieces = []
    scores: dict[int, float] = {}
    for i in judged:
        scores[i] = float(embed(_cut(samples, segs[i])) @ known.vector)
    whole: float | None = None
    if not judged and sum(lengths) >= VERIFY_MIN_SPEECH_MS:
        # Only short pieces ("yaxshi", "yoki"): judged together (a short clip scores noisier).
        whole = float(embed(np.concatenate([_cut(samples, s) for s in segs])) @ known.vector)
    best = max(scores.values()) if scores else whole

    confirmed_now = False
    if not known.confirmed:
        if best is None:
            # Too short to tell anything: kept, the voiceprint stays a candidate.
            callstate.change(lambda: _touch(call_id, known))
            pieces = [Piece(s.start_ms, s.end_ms, None, True) for s in segs]
            return None, SpeakerDecision(
                "checked", sum(lengths), 0, pieces, limit, verdict="short", reference="candidate"
            )
        if best < limit:
            return None, _challenge(call_id, known, samples, segs, lengths, scores, whole, limit)
        # The first voice spoke again: it is the caller's. Checked as a confirmed voiceprint below.
        confirmed_now = True

    if whole is not None:
        # Muted only when clearly someone else.
        keep = whole >= limit - VERIFY_MARGIN
        pieces = [Piece(s.start_ms, s.end_ms, whole, keep) for s in segs]
        kept_ms = sum(lengths) if keep else 0.0
        muted_ms = 0.0 if keep else sum(lengths)

        def touch_short() -> None:
            if confirmed_now:
                _confirm(known)
            _touch(call_id, known)

        callstate.change(touch_short)
        decision = SpeakerDecision(
            "checked",
            kept_ms,
            muted_ms,
            pieces,
            limit,
            verdict="caller" if keep else "other",
            reference="locked" if known.locked else "confirmed",
            score=whole,
        )
        return (None if keep else np.zeros(len(samples), dtype=np.float32)), decision
    for i, seg in enumerate(segs):
        if i in scores:
            pieces.append(Piece(seg.start_ms, seg.end_ms, scores[i], scores[i] >= limit))
        else:
            # Too short to judge: follow the nearest judged piece; with none, keep (cannot tell).
            nearest = min(scores, key=lambda j: abs(j - i), default=None)
            pieces.append(Piece(seg.start_ms, seg.end_ms, None, nearest is None or scores[nearest] >= limit))
    kept_ms = sum(p.end_ms - p.start_ms for p in pieces if p.kept)
    muted_ms = sum(p.end_ms - p.start_ms for p in pieces if not p.kept)

    # The voiceprint itself stays as learned (no refresh): only its use is noted.
    def refresh() -> None:
        if confirmed_now:
            _confirm(known)
        _touch(call_id, known)

    callstate.change(refresh)
    verdict = "short" if not scores else "other" if not kept_ms else "mixed" if muted_ms else "caller"
    decision = SpeakerDecision(
        "checked",
        kept_ms,
        muted_ms,
        pieces,
        limit,
        verdict=verdict,
        reference="locked" if known.locked else "confirmed",
        score=best,
    )
    if muted_ms and not kept_ms:
        # Nothing was the caller: true silence, so the recogniser reports nothing heard (the room
        # noise left between muted pieces could otherwise be turned into words).
        return np.zeros(len(samples), dtype=np.float32), decision
    return (_mute(samples, pieces) if muted_ms else None), decision


def _confirm(known: Voiceprint) -> None:
    with _store_lock:
        known.confirmed = True
        known.challenger = None


def _challenge(
    call_id: str,
    known: Voiceprint,
    samples: np.ndarray,
    segs: list[SpeechSegment],
    lengths: list[float],
    scores: dict[int, float],
    whole: float | None,
    limit: float,
) -> SpeakerDecision:
    """
    A phrase that does not match a candidate voiceprint: kept (the candidate may be the wrong person),
    and its voice remembered. Matching the previous such phrase, the two become the caller's voiceprint.
    """
    judged = sorted(scores) or list(range(len(segs)))
    voice = embed(np.concatenate([_cut(samples, segs[i]) for i in judged]))
    voice_ms = sum(lengths[i] for i in judged)
    challenger = known.challenger
    agree = challenger is not None and float(voice @ challenger) >= limit
    best = max(scores.values()) if scores else whole
    pieces = [Piece(s.start_ms, s.end_ms, scores.get(i, None if scores else whole), True) for i, s in enumerate(segs)]

    def change() -> None:
        with _store_lock:
            if agree and challenger is not None:
                v = challenger + voice
                known.vector = v / max(1e-12, float(np.linalg.norm(v)))
                known.speech_ms = voice_ms
                known.confirmed = True
                known.challenger = None
            else:
                known.challenger = voice
            known.updated = time.time()
            if call_id in _prints:
                _prints.move_to_end(call_id)

    callstate.change(change)
    return SpeakerDecision(
        "checked",
        sum(lengths),
        0,
        pieces,
        limit,
        verdict="reassigned" if agree else "uncertain",
        reference="confirmed" if agree else "candidate",
        score=best,
        note="matches the previous phrase, not the first voice" if agree else "first voice not confirmed yet",
    )


def _speech(samples: np.ndarray) -> np.ndarray:
    segs = _segments(samples)
    return np.concatenate([_cut(samples, s) for s in segs]) if segs else np.zeros(0, np.float32)


def _decode16(wav: bytes) -> np.ndarray:
    samples, rate = decode_wav(wav)
    return samples if rate == RATE else resample(samples, rate, RATE)


def enroll_deliberate(call_id: str, raw: bytes, isolated: bytes | None = None) -> SpeakerDecision:
    """
    Learn the caller's voice from a phrase they started on purpose (tap to speak), as a LOCKED
    voiceprint, only if the phrase is clean (see the module notes); a failed enrollment changes
    nothing and says why in `note`: too_short | two_voices | contaminated | no_speech | unavailable.
    Replaces an earlier voiceprint (re-enrollment). Held during a prefetch like any change. Never raises.
    """
    started = time.perf_counter()
    limit = threshold()

    def failed(note: str, score: float | None = None) -> SpeakerDecision:
        d = SpeakerDecision("enroll_failed", threshold=limit, verdict="enroll_failed", score=score, note=note)
        d.reference = reference(call_id)
        d.ms = (time.perf_counter() - started) * 1000

        def remember() -> None:
            with _store_lock:
                _last[call_id] = d

        callstate.report(remember)  # the page shows why, and asks again
        log.info("[speaker] deliberate enrollment failed: %s (%s)", note, score)
        return d

    try:
        if _test_embedder is None and not available():
            return failed("unavailable")
        x_raw = _decode16(raw)
        x = _decode16(isolated) if isolated is not None else x_raw
        segs = _segments(x)
        speech_ms = sum(s.end_ms - s.start_ms for s in segs)
        if not segs:
            return failed("no_speech")
        if speech_ms < MIN_ENROLL_MS:
            return failed("too_short")
        s = np.concatenate([_cut(x, seg) for seg in segs])
        half = len(s) // 2
        consistency = float(embed(s[:half]) @ embed(s[half:]))
        if consistency < ENROLL_CONSISTENCY:
            return failed("two_voices", consistency)
        vector = embed(s)
        clean = 1.0
        if isolated is not None:
            as_heard = _speech(x_raw)
            clean = float(embed(as_heard) @ vector) if len(as_heard) else 0.0
            if clean < ENROLL_CLEAN:
                return failed("contaminated", clean)
    except Exception as err:  # noqa: BLE001
        log.warning("[speaker] enrollment failed: %s", err)
        return failed("unavailable")

    def enrol() -> None:
        with _store_lock:
            _prints[call_id] = Voiceprint(vector, speech_ms, time.time(), confirmed=True, locked=True)
            _prints.move_to_end(call_id)
            for key in [k for k in _recent if k[0] == call_id]:
                _recent.pop(key, None)  # answers given against the old voiceprint

    callstate.change(enrol)
    pieces = [Piece(seg.start_ms, seg.end_ms, None, True) for seg in segs]
    decision = SpeakerDecision(
        "enrolled",
        speech_ms,
        0,
        pieces,
        limit,
        verdict="locked",
        reference="locked",
        score=consistency,
        note=f"consistency {consistency:.2f}, clean {clean:.2f}",
    )
    decision.ms = (time.perf_counter() - started) * 1000

    def remember() -> None:
        with _store_lock:
            _last[call_id] = decision

    callstate.report(remember)
    log.info("[speaker] deliberate enrollment: locked (%s)", decision.note)
    return decision


def check(call_id: str, wav: bytes) -> tuple[bytes, SpeakerDecision]:
    """
    The utterance with other people's voices muted, and the decision. Unchanged bytes when nothing
    was muted. The same audio twice in one call (a prefetch, then the turn) gives the same answer
    and enrolls once. Never raises: any failure passes the audio on unchanged ("unavailable").
    """
    started = time.perf_counter()
    key = (call_id, hashlib.sha1(wav).hexdigest())
    with _store_lock:
        cached = _recent.get(key)
        if cached is not None:
            return cached
    try:
        if _test_embedder is None and not available():
            return wav, SpeakerDecision("unavailable", threshold=threshold())
        samples, rate = decode_wav(wav)
        audio = samples if rate == RATE else resample(samples, rate, RATE)
        muted, decision = _decide(call_id, audio)
        out = wav if muted is None else to_wav(muted, RATE)
    except Exception as err:  # noqa: BLE001
        log.warning("[speaker] check failed, audio passed on unchanged: %s", err)
        out, decision = wav, SpeakerDecision("unavailable", threshold=threshold())
    decision.ms = (time.perf_counter() - started) * 1000
    if not callstate.holding():
        # A prefetch's answer is not cached: its changes may never be applied (callstate.py).
        with _store_lock:
            _recent[key] = (out, decision)

    def remember() -> None:
        with _store_lock:
            _last[call_id] = decision
            _purge(time.time())

    callstate.report(remember)
    log.info(
        "[speaker] %s: kept %.0f ms, muted %.0f ms, scores %s (%.0f ms)",
        decision.status,
        decision.kept_ms,
        decision.muted_ms,
        [p.as_json()["score"] for p in decision.pieces],
        decision.ms,
    )
    return out, decision


# ── interruptions: is this the caller? (read-only) ──────────────────

VERIFY_MIN_SPEECH_MS = 500  # less speech than this: "unknown" (the interruption goes ahead)
VERIFY_MARGIN = 0.10  # block only when clearly below the threshold: a short clip scores noisier


@dataclass
class Verdict:
    verdict: str  # caller | other | unknown
    score: float | None = None
    reason: str = ""
    speech_ms: float = 0.0
    ms: float = 0.0

    def as_json(self) -> dict:
        return {
            "verdict": self.verdict,
            "score": None if self.score is None else round(self.score, 3),
            "reason": self.reason,
            "speechMs": round(self.speech_ms),
            "ms": round(self.ms, 1),
        }


def verify(call_id: str, wav: bytes) -> Verdict:
    """
    The first second of someone talking over the agent: the call's caller, or someone else?
    Read-only (nothing is enrolled or refreshed). "other" only when the score is below the
    threshold by VERIFY_MARGIN; anything uncertain is "unknown", and the browser then lets the
    interruption through, as before. Never raises.
    """
    started = time.perf_counter()

    def done(v: Verdict) -> Verdict:
        v.ms = (time.perf_counter() - started) * 1000
        log.info("[speaker] interruption: %s score=%s (%s, %.0f ms)", v.verdict, v.score, v.reason, v.ms)
        return v

    with _store_lock:
        known = _prints.get(call_id)
    if known is None:
        return done(Verdict("unknown", reason="no_voiceprint"))
    try:
        if _test_embedder is None and not available():
            return done(Verdict("unknown", reason="unavailable"))
        samples, rate = decode_wav(wav)
        audio = samples if rate == RATE else resample(samples, rate, RATE)
        segs = _segments(audio)
        speech_ms = sum(s.end_ms - s.start_ms for s in segs)
        if speech_ms < VERIFY_MIN_SPEECH_MS:
            return done(Verdict("unknown", reason="too_short", speech_ms=speech_ms))
        score = float(embed(np.concatenate([_cut(audio, s) for s in segs])) @ known.vector)
        if score >= threshold() - VERIFY_MARGIN:
            return done(Verdict("caller", score, "scored", speech_ms))
        if not known.confirmed:
            # The voiceprint may be the wrong person's (the call's first voice, not confirmed yet).
            return done(Verdict("unknown", score, "unconfirmed_voiceprint", speech_ms))
        return done(Verdict("other", score, "scored", speech_ms))
    except Exception as err:  # noqa: BLE001
        log.warning("[speaker] interruption check failed: %s", err)
        return done(Verdict("unknown", reason="failed"))
