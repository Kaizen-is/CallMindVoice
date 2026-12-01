"""
Turn acceptance: may this phrase reach speech recognition as the caller's? (browser and phone turns)

Separate questions, separate evidence:
  1. Is there speech?                    the server VAD (when on); the browser's Silero before that
  2. Has isolation turned others down?   Nearfield (app/audio/isolation.py) - a processing stage, not
                                         a speaker selector: it keeps the NEAREST voice, and a quiet
                                         caller can come out of it far below their own first phrase
  3. Is it the caller's voice?           the speaker check (app/audio/speaker.py), when the call has
                                         a voiceprint and the phrase has enough speech to judge
Loudness supports a decision; it does not identify anyone. So a phrase isolation left far below the
caller's level is asked again by voice, on the audio as recorded: the caller's voice keeps it (a
caller who spoke quietly), any other voice drops it. Only with no voice evidence at all does the
level decide, and the decision is then reported as uncertain.

Decisions:
  accept     the caller's words (by voice, or with nothing against them and no voiceprint to ask)
  reject     not the caller: another voice, the room, or no speech
  uncertain  not enough evidence; `action` says what the policy did with it:
               keep  the phrase goes on to STT (a short "ha", a voiceprint not confirmed yet, the first
                     phrase of the call): turning a genuine caller away is the worse mistake in a
                     conversation that is waiting for their answer
               drop  isolation suppressed it AND the voice could not be checked: two weak signals
                     against, none for

Every decision carries one reason code and the evidence per gate, for the Playground's debug view.
Never audio, never voiceprints.
"""

import threading
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from app.audio import callstate

MAX_CALLS = 2000

# reason codes (docs/voice-architecture.md lists them with what to do about each)
ACCEPT_REASONS = {
    "enrolled_deliberate",  # the caller's tap-to-speak phrase, clean: their voice is now locked
    "deliberate_turn",  # the caller tapped to speak (recovery): kept whatever the voice check says
    "speaker_match",  # the voice matches the caller's voiceprint
    "others_muted",  # the caller's voice, with other voices in the phrase muted
    "quiet_caller_by_voice",  # isolation left it far below the caller's level, the voice says caller
    "caller_reassigned",  # matched the previous unverified phrase: they are the caller now
    "no_speaker_check",  # the speaker check is off: isolation (if on) did not object
}
REJECT_REASONS = {
    "not_the_caller",  # the voice clearly does not match a confirmed voiceprint
    "isolation_suppressed",  # isolation left only the room and no speaker check can say otherwise
    "no_speech",  # the server VAD found no speech
}
UNCERTAIN_REASONS = {
    "enrollment_failed",  # a tap-to-speak phrase too short or not clean to learn from: kept, nothing learned
    "awaiting_first_user",  # tap-to-speak mode, no voiceprint yet, not a tapped phrase (drop)
    "first_voice_candidate",  # the call's first voice: enrolled, not yet confirmed as the caller
    "too_little_speech_to_enroll",  # no voiceprint yet and too little speech to learn one
    "overlapped_first_phrase",  # two voices at once: nothing enrolled from it
    "unconfirmed_voiceprint_mismatch",  # does not match a voiceprint that may be the wrong person's
    "too_short_to_verify",  # under ~0.5 s of speech: a voiceprint cannot judge it
    "speaker_unavailable",  # the model is missing or failed
    "speaker_heard_no_speech",  # the speaker check's VAD found nothing to judge
    "suppressed_unverified",  # isolation suppressed it and its voice could not be checked (drop)
}


@dataclass
class Acceptance:
    decision: str  # accept | reject | uncertain
    reason: str
    action: str = "keep"  # keep | drop: what happened to the phrase
    gates: dict = field(default_factory=dict)
    ms: float = 0.0
    # May the call learn from it (isolation's near voice and level, the voiceprint)? A kept phrase
    # learns, except where the policy keeps it without trusting it (a failed enrollment, a tap).
    teach: bool | None = None

    @property
    def keeps(self) -> bool:
        return self.action == "keep"

    @property
    def learns(self) -> bool:
        return self.keeps if self.teach is None else self.teach

    def as_json(self) -> dict:
        return {
            "decision": self.decision,
            "reason": self.reason,
            "action": self.action,
            "learns": self.learns,
            "gates": self.gates,
            "ms": round(self.ms, 1),
        }


@dataclass(frozen=True)
class Cue:
    """What the page says about a phrase (Playground form fields firstTurn, deliberate, enroll)."""

    first_turn: str = "hands_free"  # tap: no voice is learned except from a tapped phrase | hands_free
    deliberate: bool = False  # the caller pressed "tap to speak" for this phrase
    enroll: bool = False  # ... to (re-)learn their voice from it

    def as_json(self) -> dict:
        return {"firstTurn": self.first_turn, "deliberate": self.deliberate, "enroll": self.enroll}


_NO_CUE = Cue()
_cue: ContextVar[Cue | None] = ContextVar("turn_cue", default=None)


def current_cue() -> Cue:
    return _cue.get() or _NO_CUE


@contextmanager
def using(cue: Cue) -> Iterator[None]:
    """The cue for the phrase processed inside (it follows prefetch tasks started inside)."""
    token = _cue.set(cue)
    try:
        yield
    finally:
        _cue.reset(token)


def accept(reason: str, **gates) -> Acceptance:  # noqa: ANN003
    return Acceptance("accept", reason, "keep", gates)


def reject(reason: str, **gates) -> Acceptance:  # noqa: ANN003
    return Acceptance("reject", reason, "drop", gates)


def uncertain(reason: str, action: str = "keep", **gates) -> Acceptance:  # noqa: ANN003
    return Acceptance("uncertain", reason, action, gates)


def from_speaker(decision, gates: dict, *, quiet: bool = False) -> Acceptance:  # noqa: ANN001
    """The decision a speaker check gives a phrase (`quiet`: it was asked because isolation suppressed it)."""
    v = decision.verdict
    if decision.status == "unavailable":
        return uncertain("speaker_unavailable", **gates)
    if decision.status == "no_speech":
        return uncertain("speaker_heard_no_speech", **gates)
    if decision.status == "learning":
        reason = "overlapped_first_phrase" if decision.note == "overlapped" else "too_little_speech_to_enroll"
        return uncertain(reason, **gates)
    if v == "candidate":
        return uncertain("first_voice_candidate", **gates)
    if v == "caller":
        return accept("quiet_caller_by_voice" if quiet else "speaker_match", **gates)
    if v == "mixed":
        return accept("others_muted", **gates)
    if v == "reassigned":
        return accept("caller_reassigned", **gates)
    if v == "other":
        return reject("not_the_caller", **gates)
    if v == "uncertain":
        return uncertain("unconfirmed_voiceprint_mismatch", **gates)
    return uncertain("too_short_to_verify", **gates)


# ── the last decision per call (what the page shows) ────────────────

_last: OrderedDict[str, Acceptance] = OrderedDict()
_lock = threading.Lock()


def note(call_id: str | None, decision: Acceptance) -> None:
    if not call_id:
        return

    def remember() -> None:
        with _lock:
            _last[call_id] = decision
            _last.move_to_end(call_id)
            while len(_last) > MAX_CALLS:
                _last.popitem(last=False)

    callstate.report(remember)


def last(call_id: str) -> Acceptance | None:
    with _lock:
        return _last.get(call_id)


def forget(call_id: str) -> None:
    with _lock:
        _last.pop(call_id, None)


def reset() -> None:
    with _lock:
        _last.clear()
