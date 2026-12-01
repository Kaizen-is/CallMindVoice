"""
Turn acceptance (app/audio/acceptance.py, app/audio/pipeline.py decide_phrase / settle): which
evidence decides, and that a phrase that is turned away teaches the call nothing. Stand-in
voiceprints (a tone's frequency) and isolation stages built by hand; the real models are exercised by
tests/test_speaker_check.py.

From Sardorbek's develop branch (30 Nov 2026). The two tests of a whole turn use this server's
`isolate_turn` (the Playground switch); the interruption route (/playground/verify) is not part of
this server, so its test is not here.
"""

import asyncio

import numpy as np
import pytest

from app.audio import acceptance, callstate, pipeline, speaker
from app.audio import isolation as iso
from app.audio.dsp import to_wav
from app.audio.pipeline import decide_phrase, isolate_turn, settle
from app.audio.types import StageResult
from app.audio.vad import set_silero_session
from app.speech.wav import decode_wav, is_silent

RATE = 16000


@pytest.fixture(autouse=True)
def _fresh(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.delenv("SPEAKER_CHECK_THRESHOLD", raising=False)
    monkeypatch.setenv("SILERO_VAD_MODEL", "off")
    monkeypatch.delenv("VOICE_ISOLATION_BACKGROUND_DB", raising=False)
    set_silero_session(None, "")
    speaker.reset()
    iso.reset()
    acceptance.reset()
    speaker.set_embedder(fake_embed)
    yield
    speaker.reset()
    iso.reset()
    acceptance.reset()
    speaker.set_embedder(None)


def fake_embed(samples: np.ndarray) -> np.ndarray:
    spectrum = np.abs(np.fft.rfft(samples))
    peak = np.argmax(spectrum[1:]) + 1
    hz = peak * RATE / len(samples)
    return np.array([np.cos(hz / 300), np.sin(hz / 300), 0.0])


def tone(hz: float, ms: int, amp: float = 0.2) -> np.ndarray:
    t = np.arange(int(RATE * ms / 1000)) / RATE
    return (amp * np.sin(2 * np.pi * hz * t) * (0.7 + 0.3 * np.sin(2 * np.pi * 3 * t))).astype(np.float32)


def pause(ms: int) -> np.ndarray:
    return (0.0005 * np.random.default_rng(ms).standard_normal(int(RATE * ms / 1000))).astype(np.float32)


def wav(*parts: np.ndarray) -> bytes:
    return to_wav(np.concatenate(parts), RATE)


def phrase(hz: float, ms: int = 2000, amp: float = 0.2) -> bytes:
    return wav(pause(200), tone(hz, ms, amp), pause(200))


def stage(below_db: float | None) -> StageResult:
    s = StageResult("voice_isolation", "ran", provider="nearfield", model="nearfield-v2.3-test")
    s.below_caller_db = below_db
    return s


def decide(call_id: str, raw: bytes, isolated: bytes | None = None, below_db: float | None = None, check=True):  # noqa: ANN001, ANN201
    """One phrase as a live turn decides it, with its per-call changes settled."""
    with callstate.held() as learned:
        audio, result, decision = decide_phrase(
            call_id, raw, isolated if isolated is not None else raw, stage(below_db), False, check
        )
    settle(call_id, learned, result, decision)
    return audio, result


def confirmed_caller(call_id: str, hz: float = 200) -> None:
    decide(call_id, phrase(hz))
    _, again = decide(call_id, phrase(hz, 1800))
    assert again.reason == "speaker_match" and speaker.reference(call_id) == "confirmed"


# ── which evidence decides ──────────────────────────────────────────


def test_the_first_phrase_is_kept_but_reported_as_unverified() -> None:
    _, result = decide("c", phrase(200))
    assert result.decision == "uncertain" and result.reason == "first_voice_candidate" and result.keeps
    assert speaker.reference("c") == "candidate"


def test_a_quiet_caller_isolation_buried_is_kept_by_voice() -> None:
    # Isolation left the phrase 30 dB below the caller's level (the old check dropped it on that
    # alone); the voice is the caller's, so it is kept.
    confirmed_caller("c")
    quiet = phrase(200, 1500, amp=0.01)
    audio, result = decide("c", quiet, isolated=wav(pause(1900)), below_db=30)
    assert result.decision == "accept" and result.reason == "quiet_caller_by_voice", result.as_json()
    assert result.gates["isolation"]["suppressed"] and result.gates["voice"]["verdict"] == "caller"
    assert not is_silent(audio)


def test_a_suppressed_other_voice_is_rejected_by_voice() -> None:
    confirmed_caller("c")
    audio, result = decide("c", phrase(700, 1500), below_db=30)
    assert result.decision == "reject" and result.reason == "not_the_caller"
    assert not result.keeps


def test_suppressed_and_unverifiable_is_uncertain_and_dropped() -> None:
    confirmed_caller("c")
    _, result = decide("c", wav(pause(200), tone(700, 300), pause(200)), below_db=30)  # too short to judge
    assert result.decision == "uncertain" and result.reason == "suppressed_unverified" and result.action == "drop"


def test_against_an_unconfirmed_voiceprint_a_suppressed_voice_is_only_uncertain() -> None:
    decide("c", phrase(200))  # candidate only
    _, result = decide("c", phrase(700, 1500), below_db=30)
    assert result.decision == "uncertain" and result.action == "drop"
    assert result.gates["voice"]["reason"] == "unconfirmed_voiceprint"


def test_without_the_speaker_check_isolation_level_alone_decides() -> None:
    _, result = decide("c", phrase(200), below_db=30, check=False)
    assert result.decision == "reject" and result.reason == "isolation_suppressed"
    _, result = decide("c", phrase(200), below_db=3, check=False)
    assert result.decision == "accept" and result.reason == "no_speaker_check"


def test_a_short_reply_is_kept_as_uncertain_not_rejected() -> None:
    confirmed_caller("c")
    _, result = decide("c", wav(pause(200), tone(700, 250), pause(200)), below_db=4)  # "ha"
    assert result.decision == "uncertain" and result.reason == "too_short_to_verify" and result.keeps


def test_reason_codes_are_all_documented() -> None:
    every = acceptance.ACCEPT_REASONS | acceptance.REJECT_REASONS | acceptance.UNCERTAIN_REASONS
    assert len(every) == len(acceptance.ACCEPT_REASONS) + len(acceptance.REJECT_REASONS) + len(
        acceptance.UNCERTAIN_REASONS
    )
    for reason in ("speaker_match", "not_the_caller", "suppressed_unverified", "first_voice_candidate"):
        assert reason in every


# ── what a phrase may teach ─────────────────────────────────────────


def test_a_rejected_phrase_teaches_nothing() -> None:
    confirmed_caller("c")
    before = speaker._prints["c"].vector.copy()  # noqa: SLF001
    _, result = decide("c", phrase(700, 2500), below_db=30)
    assert result.decision == "reject"
    assert np.array_equal(speaker._prints["c"].vector, before)  # noqa: SLF001
    assert speaker._prints["c"].challenger is None  # noqa: SLF001
    # Its report still reaches the page.
    assert acceptance.last("c").reason == "not_the_caller"


def test_short_kept_first_phrases_together_make_the_candidate() -> None:
    _, one = decide("c", phrase(200, 900))
    assert one.reason == "too_little_speech_to_enroll" and one.keeps and speaker.reference("c") == "none"
    _, two = decide("c", phrase(200, 800))
    assert two.reason == "first_voice_candidate" and two.keeps and speaker.reference("c") == "candidate"


def test_a_short_first_phrase_turned_away_is_not_collected() -> None:
    _, dropped = decide("c", phrase(700, 900), below_db=30)  # the room, and no voiceprint to ask
    assert dropped.reason == "isolation_suppressed" and not dropped.keeps
    _, result = decide("c", phrase(200, 800))
    assert result.reason == "too_little_speech_to_enroll" and speaker.reference("c") == "none"


def test_a_prefetched_short_phrase_is_not_collected() -> None:
    with callstate.held():  # a prefetch whose turn never uses it
        speaker.check("c", phrase(200, 900))
    _, result = decide("c", phrase(200, 800))
    assert result.reason == "too_little_speech_to_enroll" and speaker.reference("c") == "none"


def test_a_colleague_first_then_the_caller_twice_makes_the_caller_the_voiceprint() -> None:
    iso._calls["c"] = (object(), 0.0)  # noqa: SLF001 - isolation primed (by the colleague)
    iso._caller_db[("c", "stream")] = -20.0  # noqa: SLF001
    decide("c", phrase(700))  # the colleague spoke first
    _, one = decide("c", phrase(200))
    assert one.reason == "unconfirmed_voiceprint_mismatch" and one.keeps
    _, two = decide("c", phrase(200, 1800))
    assert two.reason == "caller_reassigned" and speaker.reference("c") == "confirmed"
    assert not iso.primed("c") and ("c", "stream") not in iso._caller_db  # noqa: SLF001 - learns again
    _, three = decide("c", phrase(700, 1600))
    assert three.reason == "not_the_caller"


def isolated_as(monkeypatch, audio: bytes, st: StageResult) -> None:  # noqa: ANN001
    """The Playground turn's isolation step returns `audio` and `st` (this server's `isolate_turn`)."""

    async def isolate(wav: bytes, call_id: str, phrase=None):  # noqa: ANN001, ANN202
        return audio, st

    monkeypatch.setattr(pipeline, "_isolated", isolate)


def test_a_prefetch_holds_what_an_accepted_phrase_teaches(monkeypatch) -> None:  # noqa: ANN001
    isolated_as(monkeypatch, phrase(200), stage(None))

    async def main() -> list[callstate.Change]:
        with callstate.held() as outer:
            await isolate_turn(phrase(200), "p")
        return outer

    outer = asyncio.run(main())
    assert speaker.reference("p") == "none"  # a prefetch: nothing learned yet
    callstate.apply(outer)  # the turn used it
    assert speaker.reference("p") == "candidate" and acceptance.last("p").reason == "first_voice_candidate"


def test_dropped_phrases_reach_stt_as_silence(monkeypatch) -> None:  # noqa: ANN001
    confirmed_caller("c")
    isolated_as(monkeypatch, phrase(700, 1600), stage(25))
    out = asyncio.run(isolate_turn(phrase(700, 1600), "c"))
    samples, _ = decode_wav(out)
    assert len(samples) == 0


def test_server_vad_no_speech_is_rejected() -> None:
    with callstate.held() as learned:
        _, result, decision = decide_phrase("c", phrase(200), phrase(200), stage(None), True, True)
    settle("c", learned, result, decision)
    assert result.reason == "no_speech" and speaker.reference("c") == "none"


# ── tap to speak: deliberate enrollment and a locked voiceprint ─────


def tap(call_id: str, raw: bytes, isolated: bytes | None = None, enroll: bool = True, below_db=None):  # noqa: ANN001, ANN201
    with acceptance.using(acceptance.Cue(first_turn="tap", deliberate=True, enroll=enroll)):
        return decide(call_id, raw, isolated=isolated, below_db=below_db)


def hands_free_in_tap_mode(call_id: str, raw: bytes, below_db=None):  # noqa: ANN001, ANN201
    with acceptance.using(acceptance.Cue(first_turn="tap")):
        return decide(call_id, raw, below_db=below_db)


def test_room_talk_before_the_tap_is_not_a_turn_and_teaches_nothing() -> None:
    _, result = hands_free_in_tap_mode("t", phrase(700, 2500))
    assert result.decision == "uncertain" and result.reason == "awaiting_first_user" and not result.keeps
    assert speaker.reference("t") == "none"


def test_a_clean_tapped_phrase_locks_the_voice() -> None:
    _, result = tap("t", phrase(200, 2500))
    assert result.decision == "accept" and result.reason == "enrolled_deliberate"
    assert speaker.reference("t") == "locked"
    # From then on hands-free turns are checked against it.
    _, other = hands_free_in_tap_mode("t", phrase(700, 2000))
    assert other.reason == "not_the_caller"
    _, mine = hands_free_in_tap_mode("t", phrase(200, 2000, amp=0.02))  # quiet, same voice
    assert mine.reason == "speaker_match"


def test_a_tapped_phrase_with_two_voices_is_answered_but_not_learned() -> None:
    two = wav(pause(200), tone(200, 1500), tone(700, 1500), pause(200))
    audio, result = tap("t", two)
    assert result.decision == "uncertain" and result.reason == "enrollment_failed" and result.keeps
    assert not result.learns and result.gates["speaker"]["status"] == "enroll_failed"
    assert speaker.last_decision("t").note == "two_voices"
    assert speaker.reference("t") == "none" and not is_silent(audio)


def test_a_tapped_phrase_mixed_with_a_louder_voice_is_contaminated() -> None:
    # Isolation kept the caller (200 Hz); the recording is dominated by someone else (700 Hz).
    raw = wav(pause(200), tone(700, 2500, amp=0.3) + tone(200, 2500, amp=0.05), pause(200))
    _, result = tap("t", raw, isolated=phrase(200, 2500))
    assert result.reason == "enrollment_failed" and speaker.last_decision("t").note == "contaminated"
    assert speaker.reference("t") == "none"


def test_too_short_a_tap_is_not_learned() -> None:
    _, result = tap("t", phrase(200, 900))
    assert result.reason == "enrollment_failed" and speaker.last_decision("t").note == "too_short"


def test_a_failed_enrollment_does_not_prime_isolation() -> None:
    two = wav(pause(200), tone(200, 1500), tone(700, 1500), pause(200))
    with acceptance.using(acceptance.Cue(first_turn="tap", deliberate=True, enroll=True)):
        with callstate.held() as learned:
            callstate.change(lambda: iso._calls.__setitem__("t", (object(), 0.0)))  # noqa: SLF001 - what priming does
            audio, result, decision = decide_phrase("t", two, two, stage(None), False, True)
        settle("t", learned, result, decision)
    assert result.reason == "enrollment_failed" and not iso.primed("t")


def test_the_locked_voice_never_drifts_and_changes_only_by_re_enrollment() -> None:
    tap("t", phrase(200, 2500))
    before = speaker._prints["t"].vector.copy()  # noqa: SLF001
    for _ in range(5):
        hands_free_in_tap_mode("t", phrase(230, 2000))  # close enough to match: never refreshes it
    assert np.array_equal(speaker._prints["t"].vector, before)  # noqa: SLF001
    _, again = tap("t", phrase(700, 2500))  # re-learn: explicit, clean
    assert again.reason == "enrolled_deliberate"
    assert not np.array_equal(speaker._prints["t"].vector, before)  # noqa: SLF001


def test_recovery_a_tapped_turn_is_kept_even_when_the_voice_check_disagrees() -> None:
    tap("t", phrase(200, 2500))
    _, rejected = hands_free_in_tap_mode("t", phrase(700, 2000))
    assert rejected.reason == "not_the_caller"
    before = speaker._prints["t"].vector.copy()  # noqa: SLF001
    _, kept = tap("t", phrase(700, 2000), enroll=False)  # "that was me": tap and speak
    assert kept.decision == "accept" and kept.reason == "deliberate_turn" and not kept.learns
    assert kept.gates["voice"]["verdict"] == "other"  # reported, so the page can offer re-learning
    assert np.array_equal(speaker._prints["t"].vector, before)  # noqa: SLF001
