"""
Voice isolation in the Playground (the page's switch): Nearfield from the call's state, a phrase
streamed piece by piece while spoken (app/audio/live_isolation.py, POST /playground/listen) coming
out as the same phrase uploaded would, and anything wrong with the stream leaving the turn on its
uploaded WAV. Ported from Sardorbek's develop branch (27 Nov 2026) for the switch; synthetic voices
here, the real Nearfield model (skipped without onnxruntime).
"""

import asyncio
from collections.abc import Iterator

import numpy as np
import pytest

from app import playground_voice as pv
from app.audio import acceptance, callstate, nearfield, speaker
from app.audio import isolation as iso
from app.audio import live_isolation as live
from app.audio.dsp import level_db, to_wav
from app.audio.pipeline import isolate_turn
from app.speech.wav import decode_wav
from tests.test_playground_routes import _events, _open_call, _seed_agent, api  # noqa: F401

RATE = 16000
PIECE = RATE // 4


@pytest.fixture(autouse=True)
def _fresh(monkeypatch) -> Iterator[None]:  # noqa: ANN001
    pytest.importorskip("onnxruntime")
    for key in ("SERVER_VAD", "NEARFIELD_QUALITY", "NEARFIELD_POST", "NEARFIELD_MODEL", "VOICE_ISOLATION_BROWSER"):
        monkeypatch.delenv(key, raising=False)
    if not nearfield.available(nearfield.DEFAULT_MODEL):
        pytest.skip("models/nearfield missing")
    # Isolation here; the speaker check after it has its own tests (test_speaker_check.py,
    # test_acceptance.py), so these run without its model unless a test asks for it.
    monkeypatch.setenv("SPEAKER_MODEL", "off")
    monkeypatch.setenv("SILERO_VAD_MODEL", "off")
    iso.reset()
    live.reset()
    speaker.reset()
    acceptance.reset()
    for state in (pv._busy, pv._heard, pv._answered):
        state.clear()
    yield
    iso.reset()
    live.reset()
    speaker.reset()
    acceptance.reset()


def person(seconds: float, f0: float = 140.0, seed: int = 1, rms: float = 0.06) -> np.ndarray:
    """A crude talker: harmonics of a wandering f0, syllable envelope, a little breath noise."""
    rng = np.random.default_rng(seed)
    t = np.arange(int(RATE * seconds)) / RATE
    pitch = f0 * (1 + 0.08 * np.sin(2 * np.pi * 0.7 * t + seed))
    phase = 2 * np.pi * np.cumsum(pitch) / RATE
    x = sum(np.sin(k * phase) / k for k in range(1, 14))
    env = np.clip(np.sin(2 * np.pi * 3.5 * t + seed), 0, None) ** 0.6
    x = x * env + 0.05 * rng.standard_normal(len(t))
    return (x / np.sqrt(np.mean(x**2)) * rms).astype(np.float32)


def stream(call_id: str, seq: int, x: np.ndarray, tenant: str = "t1") -> None:
    for at in range(0, len(x), PIECE):
        assert live.feed_sync(call_id, tenant, seq, at, x[at : at + PIECE]) is None


def test_a_streamed_phrase_is_the_phrase_uploaded() -> None:
    first, later = person(3.0, seed=1), person(2.5, f0=180, seed=2)
    for x, label in ((first, "first phrase"), (later, "later phrase")):
        call, clip_call = f"c-{label}", f"c-{label}-clip"
        if label == "later phrase":  # primed by a first phrase, as a real call is
            iso.isolate_sync(first, RATE, nearfield.DEFAULT_MODEL, "none", call_id=call)
            iso.isolate_sync(first, RATE, nearfield.DEFAULT_MODEL, "none", call_id=clip_call)
        clip, _ = iso.isolate_sync(x, RATE, nearfield.DEFAULT_MODEL, "none", call_id=clip_call)
        stream(call, 0, x)
        streamed, stage = live.take_sync(call, 0, len(x))
        assert stage.status == "ran" and "streamed while spoken" in " ".join(stage.notes)
        assert len(streamed) == len(x)
        assert np.max(np.abs(streamed - clip)) < 1e-4, label  # the same model, the same state, the same output


def test_the_first_phrase_primes_the_call_and_later_ones_start_from_it() -> None:
    x = person(2.0)
    assert not iso.primed("c")
    _, stage = iso.isolate_sync(x, RATE, nearfield.DEFAULT_MODEL, "none", call_id="c")
    assert iso.primed("c") and "call state: first phrase" in stage.notes
    _, stage = iso.isolate_sync(person(1.5, seed=3), RATE, nearfield.DEFAULT_MODEL, "none", call_id="c")
    assert "call state: continued" in stage.notes and stage.below_caller_db is not None
    iso.forget("c")
    assert not iso.primed("c")


def test_a_prefetch_teaches_the_call_nothing_until_its_turn_uses_it() -> None:
    x = person(2.0)
    with callstate.held() as pending:
        iso.isolate_sync(x, RATE, nearfield.DEFAULT_MODEL, "none", call_id="c")
    assert pending and not iso.primed("c")
    callstate.apply(pending)
    assert iso.primed("c")


def test_a_phrase_taken_at_a_pause_goes_on() -> None:
    x = person(3.0)
    half = (len(x) // 2) // PIECE * PIECE
    stream("c", 0, x[:half])
    early, _ = live.take_sync("c", 0, half)
    for at in range(half, len(x), PIECE):
        assert live.feed_sync("c", "t1", 0, at, x[at : at + PIECE]) is None
    whole, _ = live.take_sync("c", 0, len(x))
    assert len(early) == half and len(whole) == len(x)
    # The pause's copy ended with the model's flush, the whole phrase with real audio after it.
    assert np.max(np.abs(early[: half - 2048] - whole[: half - 2048])) < 1e-4


def test_a_stream_that_cannot_stand_in_gives_none() -> None:
    x = person(2.0)
    stream("c", 0, x)
    assert live.take_sync("c", 1, len(x), wait_s=0.05) is None  # another phrase
    assert live.take_sync("c", 0, len(x) + PIECE, wait_s=0.05) is None  # a piece never came
    assert live.feed_sync("c", "t1", 0, len(x) + 10, x[:PIECE]) == "gap"
    assert live.take_sync("c", 0, len(x), wait_s=0.05) is None  # broken from then on
    assert live.feed_sync("d", "t1", 3, PIECE, x[:PIECE]) == "unknown_phrase"  # never started
    stream("e", 0, x[:PIECE], tenant="t1")
    assert live.feed_sync("e", "t2", 0, PIECE, x[:PIECE]) == "unknown_phrase"  # someone else's call
    live.forget("e")
    assert live.take_sync("e", 0, PIECE, wait_s=0.05) is None


def test_a_turn_waits_for_the_last_piece() -> None:
    x = person(2.0)
    stream("c", 0, x[:-PIECE])

    async def main() -> tuple:
        taken = asyncio.create_task(live.take("c", 0, len(x)))
        await asyncio.sleep(0.2)
        await live.feed("c", "t1", 0, len(x) - PIECE, x[-PIECE:])
        return await taken

    out, stage = asyncio.run(main())
    assert len(out) == len(x) and stage.ms >= 150


def test_without_the_model_nothing_is_streamed_and_turns_keep_their_audio(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("NEARFIELD_MODEL", "off")
    assert live.feed_sync("c", "t1", 0, 0, person(0.5)[:PIECE]) == "isolation_unavailable"
    wav = to_wav(person(1.0), RATE)
    assert asyncio.run(isolate_turn(wav, "c", (0, RATE))) is wav


def test_isolate_turn_uses_the_stream_else_the_upload(monkeypatch) -> None:  # noqa: ANN001
    x = person(3.0)
    wav = to_wav(x, RATE)
    stream("c", 0, x)
    out, _ = decode_wav(asyncio.run(isolate_turn(wav, "c", (0, len(x)))))
    assert len(out) == len(x) and iso.primed("c")
    # A phrase the stream does not have: the uploaded WAV is isolated instead.
    monkeypatch.setattr(live, "WAIT_S", 0.05)
    out, _ = decode_wav(asyncio.run(isolate_turn(wav, "c", (7, len(x)))))
    assert len(out) == len(x)
    # No stream named at all: the upload, from the call's state.
    out, _ = decode_wav(asyncio.run(isolate_turn(wav, "c")))
    assert len(out) == len(x)


def test_listen_and_a_turn_that_names_the_phrase(api, sql, monkeypatch) -> None:  # noqa: ANN001, F811
    call_id = _open_call(api, _seed_agent(sql))
    x = person(3.0)
    for chunk, at in enumerate(range(0, len(x), PIECE)):
        pcm = (np.clip(x[at : at + PIECE], -1, 1) * 32767).astype("<i2").tobytes()
        res = api.post(
            "/playground/listen",
            data={"callId": call_id, "seq": "0", "offset": str(at), "turnId": "4", "chunk": str(chunk)},
            files={"audio": ("piece.pcm", pcm, "application/octet-stream")},
        )
        assert res.status_code == 200, res.text
        # The answer names what it answers; without Silero here it says the page cannot rely on it.
        got = res.json()
        assert (got["callId"], got["turnId"], got["seq"], got["chunk"]) == (call_id, 4, 0, chunk)
        assert got["startMs"] == round(at / 16) and got["status"] == "vad_unavailable"
    heard: list[float] = []

    async def transcribe(audio: bytes, **kw):  # noqa: ANN003
        samples, _ = decode_wav(audio)
        heard.append(level_db(samples))
        return {"text": "Salom", "engine": "local", "language": "uz"}

    monkeypatch.setattr(pv, "transcribe", transcribe)
    # The uploaded WAV is silence: if the turn used it, STT would hear nothing at all.
    silent = {"audio": ("speech.wav", to_wav(np.zeros(len(x), np.float32), RATE), "audio/wav")}
    form = {
        "callId": call_id,
        "lang": "uz",
        "sttEngine": "local",
        "isolation": "1",
        "phraseSeq": "0",
        "phraseSamples": str(len(x)),
    }
    events = _events(api.post("/playground/turn", data=form, files=silent))
    assert events[0]["t"] == "heard" and heard and heard[0] > -40  # the streamed voice, not the WAV
    assert iso.primed(call_id)
    # The switch off: the phrase fields are ignored and the uploaded audio is what STT hears.
    heard.clear()
    off = {k: v for k, v in form.items() if k != "isolation"}
    _events(api.post("/playground/turn", data=off, files=silent))
    assert heard and heard[0] < -100
    # Pieces for a call that is not this tenant's, or a garbled form, are refused.
    bad = api.post("/playground/listen", data={"callId": "cal_x", "seq": "0", "offset": "0"}, files=silent)
    assert bad.status_code in (400, 410)
    assert api.post("/playground/listen", data={"callId": call_id, "seq": "x"}).status_code == 400
    # Hang-up forgets what was learned.
    api.post("/playground/end", json={"callId": call_id})
    assert not iso.primed(call_id)


def benchmark_voice(name: str) -> np.ndarray:
    from app.config import REPO_ROOT

    x, rate = decode_wav((REPO_ROOT / "benchmarks" / "stt-uz" / f"{name}.wav").read_bytes())
    assert rate == RATE
    return (x / max(1e-9, float(np.sqrt(np.mean(x**2)))) * 0.08).astype(np.float32)


def test_with_the_switch_a_colleague_after_the_caller_is_nothing_heard(api, sql, monkeypatch) -> None:  # noqa: ANN001, F811
    # The real models (Nearfield, Silero, TitaNet) on real people reading Uzbek: the caller's first
    # two phrases teach and confirm their voice, then a colleague's phrase reaches STT as silence.
    pytest.importorskip("sherpa_onnx")
    monkeypatch.delenv("SPEAKER_MODEL", raising=False)
    monkeypatch.delenv("SILERO_VAD_MODEL", raising=False)
    if not speaker.available():
        pytest.skip("models/speaker missing")
    call_id = _open_call(api, _seed_agent(sql))
    caller, colleague = benchmark_voice("03"), benchmark_voice("08")
    third = len(caller) // 3
    lengths: list[int] = []

    async def transcribe(audio: bytes, **kw):  # noqa: ANN003
        samples, _ = decode_wav(audio)
        lengths.append(len(samples))
        return {"text": "Salom" if len(samples) else "", "engine": "local", "language": "uz"}

    monkeypatch.setattr(pv, "transcribe", transcribe)
    form = {"callId": call_id, "lang": "uz", "sttEngine": "local", "isolation": "1"}

    def turn(x: np.ndarray) -> str:
        pad = np.zeros(RATE // 5, np.float32)
        audio = {"audio": ("speech.wav", to_wav(np.concatenate([pad, x, pad]), RATE), "audio/wav")}
        events = _events(api.post("/playground/turn", data=form, files=audio))
        assert events[0]["t"] == "heard", events
        return events[0]["text"]

    assert turn(caller[:third]) == "Salom"  # learned (a candidate)
    assert turn(caller[third : 2 * third]) == "Salom"  # the same voice: confirmed
    assert speaker.reference(call_id) == "confirmed"
    assert turn(colleague[RATE : RATE * 4]) == ""  # someone else: nothing heard
    assert lengths[-1] == 0 and acceptance.last(call_id).reason == "not_the_caller"
    assert turn(caller[2 * third :]) == "Salom"  # and the caller still is
    # Hang-up forgets the voiceprint with the rest.
    api.post("/playground/end", json={"callId": call_id})
    assert speaker.reference(call_id) == "none" and acceptance.last(call_id) is None


def test_the_playground_view_offers_the_switch_only_with_the_model(monkeypatch) -> None:  # noqa: ANN001
    assert iso.nearfield_ready()
    monkeypatch.setenv("NEARFIELD_MODEL", "off")
    assert not iso.nearfield_ready()
