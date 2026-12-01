"""
The speaker check (app/audio/speaker.py): the caller's voice learned from their first turn, other
people's voices muted before STT. Real-voice tests use benchmarks/stt-uz (real people reading Uzbek)
and the real TitaNet model (skipped without sherpa-onnx or the model); logic tests use a stand-in.

From Sardorbek's develop branch (30 Nov 2026). Here the Playground's voice isolation switch runs the
check (app/audio/pipeline.py `isolate_turn`), not SPEAKER_CHECK: the two tests about switching it on
and about prefetches are adapted to that.
"""

import asyncio

import numpy as np
import pytest

from app.audio import speaker
from app.audio.dsp import to_wav
from app.audio.pipeline import isolate_turn, prepare_live
from app.audio.vad import set_silero_session
from app.config import REPO_ROOT
from app.speech.wav import decode_wav, is_silent

RATE = 16000


@pytest.fixture(autouse=True)
def _fresh(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.delenv("SPEAKER_CHECK_THRESHOLD", raising=False)
    monkeypatch.delenv("SPEAKER_MODEL", raising=False)
    monkeypatch.setenv("SILERO_VAD_MODEL", "off")  # the energy VAD: these tests do not need onnxruntime
    monkeypatch.setenv("NEARFIELD_MODEL", "off")  # no isolation: the speaker check alone
    set_silero_session(None, "")
    speaker.reset()
    speaker.set_embedder(None)
    yield
    speaker.reset()
    speaker.set_embedder(None)


def voice(name: str, gain_db: float = 0.0) -> np.ndarray:
    x, rate = decode_wav((REPO_ROOT / "benchmarks" / "stt-uz" / f"{name}.wav").read_bytes())
    assert rate == RATE
    x = x / max(1e-9, float(np.sqrt(np.mean(x**2)))) * 0.08
    return (x * 10 ** (gain_db / 20)).astype(np.float32)


def pause(ms: int) -> np.ndarray:
    return (0.0005 * np.random.default_rng(ms).standard_normal(int(RATE * ms / 1000))).astype(np.float32)


def wav(*parts: np.ndarray) -> bytes:
    return to_wav(np.concatenate(parts), RATE)


def real_model() -> None:
    pytest.importorskip("sherpa_onnx")
    if not speaker.available():
        pytest.skip("models/speaker/nemo_en_titanet_small.onnx missing")


def level(samples: np.ndarray, a_s: float, b_s: float) -> float:
    seg = samples[int(a_s * RATE) : int(b_s * RATE)]
    return float(np.sqrt(np.mean(seg**2))) if len(seg) else 0.0


# ── real voices ─────────────────────────────────────────────────────


def test_a_colleague_talking_after_the_caller_is_muted() -> None:
    real_model()
    _, first = speaker.check("call1", wav(pause(300), voice("03"), pause(300)))
    assert first.status == "enrolled" and first.muted_ms == 0
    caller, other = voice("04"), voice("08")  # 04 is a different person: re-enroll as 04 instead
    speaker.reset()
    speaker.check("call1", wav(pause(300), caller, pause(300)))
    out, decision = speaker.check("call1", wav(pause(300), caller[: RATE * 3], pause(700), other, pause(300)))
    assert decision.status == "checked"
    samples, _ = decode_wav(out)
    split = 0.3 + 3 + 0.7
    assert level(samples, 0.4, 3.2) > 0.03  # the caller's words are still there
    assert level(samples, split + 0.3, split + len(other) / RATE - 0.3) < 0.003  # the colleague is muted
    assert decision.kept_ms > 2500 and decision.muted_ms > 3000


def halves(name: str) -> tuple[np.ndarray, np.ndarray]:
    x = voice(name)
    return x[: len(x) // 2], x[len(x) // 2 :]


def test_a_louder_background_voice_does_not_win() -> None:
    real_model()
    first, again = halves("01")
    speaker.check("call2", wav(pause(300), first, pause(300)))
    _, confirm = speaker.check("call2", wav(pause(300), again, pause(300)))
    assert confirm.verdict == "caller" and confirm.reference == "confirmed"
    out, decision = speaker.check("call2", wav(pause(300), voice("06", gain_db=6), pause(300)))
    assert decision.status == "checked" and decision.kept_ms == 0 and decision.verdict == "other"
    assert is_silent(out)  # nothing for the recogniser to turn into words


def test_an_unconfirmed_first_voice_mutes_no_one() -> None:
    # The call's first voice may be a colleague's: until a later phrase matches it, it mutes nobody.
    real_model()
    speaker.check("call5", wav(pause(300), voice("01"), pause(300)))
    out, decision = speaker.check("call5", wav(pause(300), voice("06", gain_db=6), pause(300)))
    assert decision.verdict == "uncertain" and decision.reference == "candidate"
    assert decision.muted_ms == 0 and not is_silent(out)


def test_a_colleague_who_spoke_first_is_replaced_by_the_caller() -> None:
    # Room talk became the first phrase; the caller's next two phrases agree with each other, not
    # with it: they become the voiceprint, and the colleague is muted from then on.
    real_model()
    first, again = halves("04")
    speaker.check("call6", wav(pause(300), voice("08"), pause(300)))  # the colleague, first
    _, one = speaker.check("call6", wav(pause(300), first, pause(300)))
    assert one.verdict == "uncertain" and one.muted_ms == 0
    _, two = speaker.check("call6", wav(pause(300), again, pause(300)))
    assert two.verdict == "reassigned" and two.reference == "confirmed" and two.swapped
    out, three = speaker.check("call6", wav(pause(300), voice("08")[RATE:], pause(300)))
    assert three.verdict == "other" and is_silent(out)
    _, four = speaker.check("call6", wav(pause(300), voice("04")[RATE : RATE * 3], pause(300)))
    assert four.verdict == "caller"


def test_the_caller_stays_heard_turn_after_turn() -> None:
    real_model()
    speaker.check("call3", wav(pause(300), voice("05")[: RATE * 3], pause(300)))
    rest = voice("05")[RATE * 3 :]
    for gain in (0, -8, 4):  # the same person, quieter and louder
        source = wav(pause(300), rest * 10 ** (gain / 20), pause(300))
        out, decision = speaker.check("call3", source)
        assert decision.status == "checked" and decision.muted_ms == 0, decision.as_json()
        assert out == source


def test_short_first_replies_enrol_one_voice_and_rarely_two() -> None:
    # Two replies of about a second each, from one person (all 10 speakers) and from two people (10
    # pairs). Short clips give noisy voiceprints, so the agreement rules turn some genuine pairs away
    # (the call then learns from a later phrase, as before); they must not enrol mixed pairs.
    real_model()
    names = [f"{i:02d}" for i in range(1, 11)]

    def enrols(call: str, first: str, second: str) -> bool:
        _, one = speaker.check(call, wav(pause(300), voice(first)[:RATE], pause(300)))
        assert one.status == "learning", one.as_json()
        speaker.check(call, wav(pause(300), voice(second)[int(RATE * 1.5) : int(RATE * 2.5)], pause(300)))
        return speaker.reference(call) == "candidate"

    one_voice = sum(enrols(f"one-{n}", n, n) for n in names)
    two_voices = sum(enrols(f"two-{n}", n, names[(i + 1) % len(names)]) for i, n in enumerate(names))
    assert one_voice >= 6 and two_voices <= 1, (one_voice, two_voices)


def test_calls_do_not_share_voiceprints() -> None:
    real_model()
    for call, name in (("a", "02"), ("b", "07")):
        first, again = halves(name)
        speaker.check(call, wav(first))
        speaker.check(call, wav(again))
    _, on_b = speaker.check("b", wav(voice("02")))
    assert on_b.muted_ms > 0  # 02 is the caller of call a, not of call b
    speaker.forget("a")
    assert speaker.reference("a") == "none" and speaker.reference("b") == "confirmed"


# ── logic (stand-in voiceprints: the clip's dominant tone frequency) ──


def tone(hz: float, ms: int, amp: float = 0.2) -> np.ndarray:
    t = np.arange(int(RATE * ms / 1000)) / RATE
    return (amp * np.sin(2 * np.pi * hz * t) * (0.7 + 0.3 * np.sin(2 * np.pi * 3 * t))).astype(np.float32)


def fake_embed(samples: np.ndarray) -> np.ndarray:
    spectrum = np.abs(np.fft.rfft(samples))
    peak = np.argmax(spectrum[1:]) + 1
    hz = peak * RATE / len(samples)
    return np.array([np.cos(hz / 300), np.sin(hz / 300), 0.0])  # nearby pitches → similar vectors


def test_first_turn_enrolls_and_mutes_nothing() -> None:
    speaker.set_embedder(fake_embed)
    source = wav(pause(200), tone(200, 2000), pause(400), tone(700, 1200), pause(200))
    out, decision = speaker.check("c", source)
    assert decision.status == "enrolled" and decision.muted_ms == 0 and out == source
    scores = [p.score for p in decision.pieces if p.score is not None]
    assert scores[0] == 1.0 and scores[1] < 0.4  # the longest piece defines the caller


def test_too_little_speech_keeps_learning() -> None:
    speaker.set_embedder(fake_embed)
    _, decision = speaker.check("c", wav(pause(200), tone(200, 900), pause(200)))
    assert decision.status == "learning"
    _, decision = speaker.check("c", wav(pause(200), tone(200, 1800), pause(200)))
    assert decision.status == "enrolled"


def test_short_first_phrases_add_up_to_a_candidate() -> None:
    # "Ha", "Assalomu alaykum": none alone has MIN_ENROLL_MS of speech; together they enrol.
    speaker.set_embedder(fake_embed)
    _, one = speaker.check("c", wav(pause(200), tone(200, 900), pause(200)))
    assert one.status == "learning" and one.note == "too_little_speech" and speaker.reference("c") == "none"
    out_source = wav(pause(200), tone(200, 800), pause(200))
    out, two = speaker.check("c", out_source)
    assert two.status == "enrolled" and two.verdict == "candidate" and speaker.reference("c") == "candidate"
    assert two.muted_ms == 0 and out == out_source
    assert "c" not in speaker._pools  # noqa: SLF001 - the collection went into the voiceprint


def test_short_first_phrases_in_two_voices_enrol_nothing_and_start_again() -> None:
    speaker.set_embedder(fake_embed)
    speaker.check("c", wav(pause(200), tone(200, 900), pause(200)))
    _, mixed = speaker.check("c", wav(pause(200), tone(700, 900), pause(200)))
    assert mixed.status == "learning" and mixed.note == "overlapped" and speaker.reference("c") == "none"
    _, again = speaker.check("c", wav(pause(200), tone(200, 850), pause(200)))
    assert again.status == "learning" and again.note == "too_little_speech"  # collected afresh
    _, then = speaker.check("c", wav(pause(200), tone(200, 800), pause(200)))
    assert then.status == "enrolled" and speaker.reference("c") == "candidate"


def test_the_collection_is_capped_and_forgotten_with_the_call() -> None:
    speaker.set_embedder(fake_embed)
    for _ in range(5):
        speaker._pool_add("c", np.zeros(RATE, np.float32))  # noqa: SLF001 - 1 s each
    assert sum(len(p) for p in speaker._pools["c"][0]) <= speaker.POOL_MAX_MS * RATE / 1000  # noqa: SLF001
    speaker.forget("c")
    assert "c" not in speaker._pools  # noqa: SLF001
    speaker.check("d", wav(pause(200), tone(200, 900), pause(200)))
    speaker.forget("d")  # hang-up
    _, after = speaker.check("d", wav(pause(200), tone(200, 800), pause(200)))
    assert after.status == "learning" and speaker.reference("d") == "none"


def test_short_pieces_follow_their_neighbour() -> None:
    speaker.set_embedder(fake_embed)
    speaker.check("c", wav(pause(300), tone(200, 2000), pause(300)))
    speaker.check("c", wav(pause(300), tone(200, 1800), pause(300)))  # confirmed
    _, decision = speaker.check("c", wav(pause(200), tone(700, 1500), pause(700), tone(200, 400), pause(200)))
    kept = [p.kept for p in decision.pieces]
    assert kept == [False, False]  # the short piece follows the judged (muted) one next to it


def test_a_prefetch_and_the_turn_enroll_once() -> None:
    calls = []

    def counting(samples: np.ndarray) -> np.ndarray:
        calls.append(len(samples))
        return fake_embed(samples)

    speaker.set_embedder(counting)
    source = wav(tone(200, 2000))
    first = speaker.check("c", source)
    n = len(calls)
    assert speaker.check("c", source) == first and len(calls) == n


def test_forget_and_failures_pass_audio_on() -> None:
    speaker.set_embedder(fake_embed)
    speaker.check("c", wav(pause(300), tone(200, 2000), pause(300)))
    speaker.forget("c")
    assert speaker.last_decision("c") is None

    def broken(_samples: np.ndarray) -> np.ndarray:
        raise RuntimeError("boom")

    speaker.set_embedder(broken)
    source = wav(tone(200, 2000))
    out, decision = speaker.check("d", source)
    assert out == source and decision.status == "unavailable"


def test_live_turns_use_it_only_with_the_playground_switch(monkeypatch) -> None:  # noqa: ANN001
    speaker.set_embedder(fake_embed)
    monkeypatch.setenv("SPEAKER_CHECK", "browser")  # not this server's switch: the env path ignores it
    asyncio.run(prepare_live(wav(tone(200, 2000)), "browser"))
    assert speaker.last_decision("c") is None
    asyncio.run(isolate_turn(wav(tone(200, 2000)), "c"))  # the page's switch on
    assert speaker.last_decision("c").status == "enrolled"


# ── interruptions (read-only verdicts) ──────────────────────────────


def test_an_interruption_by_the_caller_goes_through_and_a_colleague_is_held() -> None:
    real_model()
    caller = voice("03")
    speaker.check("v1", wav(pause(300), caller[: len(caller) // 3], pause(300)))
    speaker.check("v1", wav(pause(300), caller[len(caller) // 3 : 2 * len(caller) // 3], pause(300)))
    rest = caller[2 * len(caller) // 3 :]
    mine = speaker.verify("v1", wav(rest[:RATE]))
    theirs = speaker.verify("v1", wav(voice("08")[RATE : RATE * 2]))
    assert mine.verdict == "caller", mine.as_json()
    assert theirs.verdict == "other", theirs.as_json()
    assert mine.score > theirs.score


def test_verify_never_changes_the_voiceprint() -> None:
    speaker.set_embedder(fake_embed)
    speaker.check("v2", wav(pause(300), tone(200, 2000), pause(300)))
    before = speaker._prints["v2"].vector.copy()
    for _ in range(3):
        speaker.verify("v2", wav(tone(200, 900)))
        speaker.verify("v2", wav(tone(700, 900)))
    assert np.array_equal(speaker._prints["v2"].vector, before)


def test_verify_says_unknown_when_it_cannot_tell() -> None:
    speaker.set_embedder(fake_embed)
    assert speaker.verify("nobody", wav(tone(200, 900))).reason == "no_voiceprint"
    speaker.check("v3", wav(pause(300), tone(200, 2000), pause(300)))
    short = speaker.verify("v3", wav(pause(200), tone(700, 300), pause(200)))
    assert short.verdict == "unknown" and short.reason == "too_short"
    # Against the call's first voice, not confirmed yet: not enough to hold an interruption.
    unconfirmed = speaker.verify("v3", wav(tone(700, 900)))
    assert unconfirmed.verdict == "unknown" and unconfirmed.reason == "unconfirmed_voiceprint"
    speaker.check("v3", wav(pause(300), tone(200, 1800), pause(300)))
    assert speaker.verify("v3", wav(tone(700, 900))).verdict == "other"


def test_a_prefetched_prefix_teaches_nothing_unless_the_turn_uses_it(monkeypatch) -> None:  # noqa: ANN001
    # The page sends a phrase ahead at every pause. A prefix that is a colleague's words (the
    # caller has not started yet) must not become "the caller"; only the phrase the turn uses does.
    from app import playground_voice as pv

    speaker.set_embedder(fake_embed)

    async def transcribe(audio: bytes, **kw):  # noqa: ANN003
        return {"text": "x", "engine": "gapi", "language": "uz"}

    monkeypatch.setattr(pv, "transcribe", transcribe)
    colleague = wav(pause(200), tone(700, 1800), pause(200))
    phrase = wav(pause(200), tone(700, 1800), pause(400), tone(200, 4000), pause(200))

    async def main() -> None:
        pv.prefetch_heard("c", colleague, "uz", "gapi", isolation=pv.Isolation("c"))
        await asyncio.sleep(0)
        await pv._heard["c"]["transcript"]  # the prefix ran in full...
        assert speaker.last_decision("c") is None  # ...and changed nothing
        await pv.heard_in("c", phrase, "uz", "gapi", isolation=pv.Isolation("c"))  # another phrase: checked afresh

    asyncio.run(main())
    pv._heard.clear()
    assert speaker.last_decision("c").status == "enrolled"
    # The caller is the 4 s voice of the real phrase, not the colleague of the prefix.
    _, later = speaker.check("c", wav(pause(200), tone(200, 2000), pause(200)))
    assert later.kept_ms > 0 and later.muted_ms == 0

    # A prefetch the turn does use applies what it learned.
    speaker.reset()

    async def used() -> None:
        pv.prefetch_heard("d", phrase, "uz", "gapi", isolation=pv.Isolation("d"))
        await pv.heard_in("d", phrase, "uz", "gapi", isolation=pv.Isolation("d"))

    asyncio.run(used())
    assert speaker.last_decision("d").status == "enrolled"
