"""
The caller's activity while they speak (app/audio/live_isolation.py `CallerActivity`, the answers of
POST /playground/listen that end the page's turn), and what it saves: one transcription per thing
said (a longer cut of the same phrase with nothing more from the caller keeps the words) and one
answer per turn. Real Nearfield and Silero on real people reading Uzbek (benchmarks/stt-uz); other
people's voices through a synthetic room, as in backend/tools/acceptance_replay.py.
"""

import asyncio
from collections.abc import Iterator

import numpy as np
import pytest

from app import playground_voice as pv
from app.audio import acceptance, nearfield, speaker
from app.audio import isolation as iso
from app.audio import live_isolation as live
from app.audio.dsp import to_wav
from app.audio.vad import silero_session
from app.config import REPO_ROOT
from app.speech.wav import decode_wav
from tests.test_playground_routes import _events, _open_call, _seed_agent, api  # noqa: F401

RATE = 16000
PIECE = RATE // 4


@pytest.fixture(autouse=True)
def _fresh(monkeypatch) -> Iterator[None]:  # noqa: ANN001
    pytest.importorskip("onnxruntime")
    for key in ("SERVER_VAD", "NEARFIELD_QUALITY", "NEARFIELD_POST", "NEARFIELD_MODEL", "SILERO_VAD_MODEL"):
        monkeypatch.delenv(key, raising=False)
    if not nearfield.available(nearfield.DEFAULT_MODEL):
        pytest.skip("models/nearfield missing")
    if silero_session() is None:
        pytest.skip("models/silero-vad missing")
    monkeypatch.setenv("SPEAKER_MODEL", "off")
    for reset in (iso.reset, live.reset, speaker.reset, acceptance.reset):
        reset()
    for state in (pv._busy, pv._heard, pv._answered):
        state.clear()
    yield
    for reset in (iso.reset, live.reset, speaker.reset, acceptance.reset):
        reset()


def voice(name: str, rms: float = 0.06) -> np.ndarray:
    x, rate = decode_wav((REPO_ROOT / "benchmarks" / "stt-uz" / f"{name}.wav").read_bytes())
    assert rate == RATE
    return (x / max(1e-9, float(np.sqrt(np.mean(x**2)))) * rms).astype(np.float32)


def room(x: np.ndarray, seed: int = 2) -> np.ndarray:
    """A voice across the room: a synthetic reverberant tail (RT60 0.5 s)."""
    rng = np.random.default_rng(seed)
    t = np.arange(int(RATE * 0.6)) / RATE
    tail = rng.standard_normal(len(t)) * np.exp(-6.9 * t / 0.5)
    tail[:64] = 0
    tail *= 10 ** (3 / 20) / np.sqrt(np.sum(tail**2))
    tail[0] = 1
    return np.convolve(x, tail)[: len(x)].astype(np.float32)


def place(n: int, *parts: tuple[np.ndarray, float, float]) -> np.ndarray:
    """`n` samples with each (voice, at seconds, gain dB) added in."""
    out = np.zeros(n, np.float32)
    for x, at, gain in parts:
        a = int(at * RATE)
        seg = x[: max(0, n - a)] * 10 ** (gain / 20)
        out[a : a + len(seg)] += seg
    return out


def stream(call_id: str, seq: int, x: np.ndarray) -> list[dict]:
    answers = []
    for at in range(0, len(x), PIECE):
        assert live.feed_sync(call_id, "t1", seq, at, x[at : at + PIECE]) is None
        answers.append(live.report(call_id, seq))
    return answers


def prime(call_id: str, name: str = "03") -> None:
    """The call's first phrase (the caller alone, as a real call starts): it primes Nearfield's
    state and the caller's level, which every later phrase starts from."""
    first = place(int(3.4 * RATE), (voice(name)[-3 * RATE :], 0.2, 0.0))
    stream(call_id, 0, first)
    assert live.take_sync(call_id, 0, len(first)) is not None and iso.primed(call_id)


def caller_then_room(caller_s: float = 3.0, total_s: float = 8.0) -> np.ndarray:
    c, o = voice("03"), room(voice("08"))
    n = int(total_s * RATE)
    return place(n, (c[: int(caller_s * RATE)], 0.3, 0.0), (o, 0.3, -14.0), (o[RATE:], 0.3 + caller_s, -6.0))


def test_the_caller_stops_and_the_room_goes_on() -> None:
    prime("c")
    answers = stream("c", 1, caller_then_room())
    last = answers[-1]
    assert last["status"] == "ok"
    # The caller's 3 s ended at 3.3 s of the phrase; the colleague talking on is not the caller.
    assert abs(last["lastSpeechEndMs"] - 3300) <= 150, last
    assert not last["speech"] and last["speechMs"] >= 2000
    # Times are audio time: the newest answer covers its piece, processed a lookahead behind.
    assert last["endMs"] == 8000 and 8000 - 150 <= last["processedMs"] <= 8000
    # While the caller spoke, every answer after the onset said so.
    talking = [a for a in answers if 700 <= a["processedMs"] <= 3200]
    assert talking and all(a["speech"] for a in talking)
    # Processing per quarter second stays far under a quarter second.
    assert max(a["isolationMs"] + a["vadMs"] for a in answers[1:]) < 200


def test_room_talk_alone_is_not_the_caller() -> None:
    prime("c")
    o1, o2 = room(voice("08")), room(voice("10"), seed=3)
    x = place(6 * RATE, (o1, 0.0, 0.0), (o2, 0.5, -3.0))
    last = stream("c", 1, x)[-1]
    assert last["speechMs"] <= 200, last


def test_before_the_call_knows_the_caller_a_lone_room_voice_counts() -> None:
    # The limit, measured: on a call's very first phrase Nearfield has no caller state yet, and a
    # voice across the room with nobody near the microphone comes through it. The page's turn then
    # ends no sooner than with the microphone alone; later phrases start from the learned state.
    o1 = room(voice("08"))
    last = stream("c", 0, place(4 * RATE, (o1, 0.0, 0.0)))[-1]
    assert last["speechMs"] >= 1000, last


def test_caller_activity_learns_nothing() -> None:
    stream("c", 0, caller_then_room())
    # Feeding pieces primes nothing and teaches no voice: only a turn's accepted phrase does.
    assert not iso.primed("c")
    assert iso.caller_level_db("c", "stream") is None
    assert speaker.reference("c") == "none"
    prime("d")
    level = iso.caller_level_db("d", "stream")
    stream("d", 1, caller_then_room())
    assert iso.caller_level_db("d", "stream") == level


def test_a_quiet_caller_is_still_heard() -> None:
    # The caller 12 dB under their usual level with a colleague louder than them nearby.
    prime("c", "04")
    c, o = voice("04"), room(voice("01"))
    x = place(7 * RATE, (c[: 3 * RATE], 0.3, -12.0), (o, 0.0, -4.0))
    last = stream("c", 1, x)[-1]
    # The hardest case here: a colleague 8 dB louder than the caller at the microphone. Most of the
    # caller's speech still counts, and their end is placed within 0.4 s (the turn waits 1.1 s).
    assert last["speechMs"] >= 1000, last
    assert abs(last["lastSpeechEndMs"] - 3300) <= 400, last


def _counting(monkeypatch) -> list[int]:  # noqa: ANN001
    calls: list[int] = []

    async def transcribe(audio: bytes, **kw):  # noqa: ANN003
        samples, _ = decode_wav(audio)
        calls.append(len(samples))
        return {"text": f"t{len(calls)}", "engine": "local", "language": "uz"}

    monkeypatch.setattr(pv, "transcribe", transcribe)
    return calls


def test_the_same_audio_offered_twice_is_one_transcription(monkeypatch) -> None:  # noqa: ANN001
    calls = _counting(monkeypatch)
    x = caller_then_room(total_s=4.5)
    stream("c", 0, x)
    wav = to_wav(x, RATE)
    cut = pv.Isolation("c", (0, len(x)))

    async def main() -> dict:
        pv.prefetch_heard("c", wav, "uz", "local", isolation=cut, turn=1)
        pv.prefetch_heard("c", wav, "uz", "local", isolation=cut, turn=1)
        return await pv.heard_in("c", wav, "uz", "local", isolation=cut, turn=1)

    heard = asyncio.run(main())
    assert len(calls) == 1 and heard["text"] == "t1"


def test_a_longer_cut_with_nothing_more_from_the_caller_keeps_the_words(monkeypatch) -> None:  # noqa: ANN001
    calls = _counting(monkeypatch)
    x = caller_then_room(total_s=6.0)
    stream("c", 0, x)
    pause = int(3.8 * RATE)  # 0.5 s after the caller's last word: the page's offer
    early = pv.Isolation("c", (0, pause))
    whole = pv.Isolation("c", (0, len(x)))

    async def main() -> tuple[dict, dict]:
        pv.prefetch_heard("c", to_wav(x[:pause], RATE), "uz", "local", isolation=early, turn=1)
        # The room kept the microphone loud; the page offers a longer cut, then sends the whole.
        pv.prefetch_heard(
            "c", to_wav(x[: pause + RATE], RATE), "uz", "local", isolation=pv.Isolation("c", (0, pause + RATE)), turn=1
        )  # noqa: E501
        again = await pv._heard["c"]["transcript"]
        return again, await pv.heard_in("c", to_wav(x, RATE), "uz", "local", isolation=whole, turn=1)

    again, heard = asyncio.run(main())
    assert len(calls) == 1, calls
    assert again["text"] == "t1" and heard["text"] == "t1"
    assert iso.primed("c")  # what the prefetch learned applied when the turn used its words


def test_more_from_the_caller_after_the_cut_is_transcribed_afresh(monkeypatch) -> None:  # noqa: ANN001
    calls = _counting(monkeypatch)
    c = voice("03")
    x = place(7 * RATE, (c[: 2 * RATE], 0.3, 0.0), (c[2 * RATE : 4 * RATE], 3.2, 0.0))
    stream("c", 0, x)
    pause = int(2.9 * RATE)

    async def main() -> dict:
        pv.prefetch_heard("c", to_wav(x[:pause], RATE), "uz", "local", isolation=pv.Isolation("c", (0, pause)), turn=1)
        await pv._heard["c"]["transcript"]
        return await pv.heard_in("c", to_wav(x, RATE), "uz", "local", isolation=pv.Isolation("c", (0, len(x))), turn=1)

    heard = asyncio.run(main())
    assert len(calls) == 2 and heard["text"] == "t2"


def test_a_prefetch_of_another_turn_is_never_used(monkeypatch) -> None:  # noqa: ANN001
    calls = _counting(monkeypatch)
    x = caller_then_room(total_s=4.5)
    stream("c", 0, x)
    wav, cut = to_wav(x, RATE), pv.Isolation("c", (0, len(x)))

    async def main() -> dict:
        pv.prefetch_heard("c", wav, "uz", "local", isolation=cut, turn=1)
        await pv._heard["c"]["transcript"]
        return await pv.heard_in("c", wav, "uz", "local", isolation=cut, turn=2)

    assert asyncio.run(main())["text"] == "t2" and len(calls) == 2


def test_listen_answers_with_the_callers_activity(api, sql) -> None:  # noqa: ANN001, F811
    call_id = _open_call(api, _seed_agent(sql))
    x = caller_then_room(total_s=5.0)
    got = {}
    for chunk, at in enumerate(range(0, len(x), PIECE)):
        pcm = (np.clip(x[at : at + PIECE], -1, 1) * 32767).astype("<i2").tobytes()
        res = api.post(
            "/playground/listen",
            data={"callId": call_id, "seq": "0", "offset": str(at), "turnId": "7", "chunk": str(chunk)},
            files={"audio": ("piece.pcm", pcm, "application/octet-stream")},
        )
        assert res.status_code == 200, res.text
        got = res.json()
        assert (got["turnId"], got["seq"], got["chunk"], got["status"]) == (7, 0, chunk, "ok")
    assert abs(got["lastSpeechEndMs"] - 3300) <= 150 and got["speech"] is False
    # A piece that does not follow on is refused, and says which piece it was.
    pcm = np.zeros(PIECE, "<i2").tobytes()
    res = api.post(
        "/playground/listen",
        data={"callId": call_id, "seq": "0", "offset": "123", "turnId": "7", "chunk": "99"},
        files={"audio": ("piece.pcm", pcm, "application/octet-stream")},
    )
    assert res.status_code == 409 and res.json() == {
        "error": "gap",
        "callId": call_id,
        "turnId": 7,
        "seq": 0,
        "chunk": 99,
    }


def test_a_turn_is_answered_once(api, sql, monkeypatch) -> None:  # noqa: ANN001, F811
    calls = _counting(monkeypatch)
    call_id = _open_call(api, _seed_agent(sql))
    audio = {"audio": ("speech.wav", to_wav(voice("03")[: 2 * RATE], RATE), "audio/wav")}
    form = {"callId": call_id, "lang": "uz", "sttEngine": "local", "turnId": "5"}
    assert _events(api.post("/playground/turn", data=form, files=audio))[0]["t"] == "heard"
    again = api.post("/playground/turn", data=form, files=audio)
    assert again.status_code == 409 and again.json()["error"] == "duplicate_turn"
    # A prefetch for that turn (or an older one) arriving late transcribes nothing.
    before = len(calls)
    late = api.post("/playground/turn?prefetch=1", data={**form, "turnId": "4"}, files=audio)
    assert late.status_code == 202 and "c" not in pv._heard and call_id not in pv._heard
    assert len(calls) == before
    # The next turn is answered as usual; a page that sends no turnId is never refused.
    assert _events(api.post("/playground/turn", data={**form, "turnId": "6"}, files=audio))[0]["t"] == "heard"
    plain = {k: v for k, v in form.items() if k != "turnId"}
    assert _events(api.post("/playground/turn", data=plain, files=audio))[0]["t"] == "heard"
