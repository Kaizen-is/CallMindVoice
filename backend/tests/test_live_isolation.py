"""
Voice isolation while the caller speaks (app/audio/live_isolation.py, POST /playground/listen):
a phrase streamed piece by piece comes out as the same phrase uploaded would, and anything wrong
with the stream leaves the turn on its uploaded WAV. Real voices from benchmarks/stt-uz and the
real Nearfield model (skipped without onnxruntime or the model).
"""

import asyncio
from collections.abc import Iterator

import numpy as np
import pytest

from app import playground_voice as pv
from app.audio import isolation as iso
from app.audio import live_isolation as live
from app.audio import nearfield
from app.audio.dsp import level_db, to_wav
from app.audio.pipeline import prepare_streamed
from app.config import REPO_ROOT
from app.speech.wav import decode_wav
from tests.test_playground_routes import _events, _open_call, _seed_agent, api  # noqa: F401

RATE = 16000
PIECE = RATE // 4


@pytest.fixture(autouse=True)
def _fresh(monkeypatch) -> Iterator[None]:  # noqa: ANN001
    pytest.importorskip("onnxruntime")
    if not nearfield.available(nearfield.DEFAULT_MODEL):
        pytest.skip("models/nearfield missing")
    for key in ("SERVER_VAD", "NEARFIELD_QUALITY", "NEARFIELD_POST", "VOICE_ISOLATION_BACKGROUND_DB"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SPEAKER_CHECK", "off")  # isolation alone here (a local .env may switch it on)
    monkeypatch.setenv("VOICE_ISOLATION_BROWSER", "1")
    iso.reset()
    live.reset()
    for state in (pv._busy, pv._heard):
        state.clear()
    yield
    iso.reset()
    live.reset()


def person(n: str, rms: float = 0.06) -> np.ndarray:
    x, rate = decode_wav((REPO_ROOT / "benchmarks" / "stt-uz" / f"{n}.wav").read_bytes())
    assert rate == RATE
    return (x / np.sqrt(np.mean(x**2)) * rms).astype(np.float32)


def stream(call_id: str, seq: int, x: np.ndarray, tenant: str = "t1") -> None:
    for at in range(0, len(x), PIECE):
        assert live.feed_sync(call_id, tenant, seq, at, x[at : at + PIECE]) is None


def test_a_streamed_phrase_is_the_phrase_uploaded() -> None:
    first, later = person("03"), person("05")[: RATE * 4]
    for x, label in ((first, "first phrase"), (later, "later phrase")):
        call = f"c-{label}"
        if label == "later phrase":  # primed by a first phrase, as a real call is
            iso.isolate_sync(first, RATE, nearfield.DEFAULT_MODEL, "none", call_id=call)
        clip_call = f"{call}-clip"
        if label == "later phrase":
            iso.isolate_sync(first, RATE, nearfield.DEFAULT_MODEL, "none", call_id=clip_call)
        clip, _ = iso.isolate_sync(x, RATE, nearfield.DEFAULT_MODEL, "none", call_id=clip_call)
        stream(call, 0, x)
        streamed, stage = live.take_sync(call, 0, len(x))
        assert stage.status == "ran" and "streamed while spoken" in " ".join(stage.notes)
        assert len(streamed) == len(x)
        assert np.max(np.abs(streamed - clip)) < 1e-4, label  # the same model, the same state, the same output


def test_a_phrase_taken_at_a_pause_goes_on() -> None:
    x = person("03")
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
    x = person("03")[: RATE * 2]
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
    x = person("03")[: RATE * 2]
    stream("c", 0, x[:-PIECE])

    async def main() -> tuple:
        taken = asyncio.create_task(live.take("c", 0, len(x)))
        await asyncio.sleep(0.2)
        await live.feed("c", "t1", 0, len(x) - PIECE, x[-PIECE:])
        return await taken

    out, stage = asyncio.run(main())
    assert len(out) == len(x) and stage.ms >= 150


def test_off_unless_isolation_is_on(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.delenv("VOICE_ISOLATION_BROWSER")
    assert live.feed_sync("c", "t1", 0, 0, person("03")[:PIECE]) == "isolation_off"


def test_prepare_streamed_falls_back_to_the_upload(monkeypatch) -> None:  # noqa: ANN001
    x = person("03")
    wav = to_wav(x, RATE)
    stream("c", 0, x)
    out, _ = decode_wav(asyncio.run(prepare_streamed(wav, "browser", "c", 0, len(x))))
    assert len(out) == len(x) and iso.last_turn("c")["streamed"] and iso.primed("c")
    # A phrase the stream does not have: the uploaded WAV is isolated instead (as before).
    monkeypatch.setattr(live, "WAIT_S", 0.05)
    out, _ = decode_wav(asyncio.run(prepare_streamed(wav, "browser", "c", 7, len(x))))
    assert len(out) == len(x) and iso.last_turn("c")["status"] == "ran" and not iso.last_turn("c")["streamed"]


def test_background_words_streamed_are_nothing_heard() -> None:
    caller = person("03")
    stream("c", 0, caller)
    asyncio.run(prepare_streamed(to_wav(caller, RATE), "browser", "c", 0, len(caller)))
    from tests.test_audio_pipeline import _room

    colleague = _room(person("08"))
    colleague = colleague / np.sqrt(np.mean(colleague**2)) * 0.06  # as loud as the caller, before isolation
    word = colleague[int(RATE * 1.5) : int(RATE * 2.2)].astype(np.float32)
    pad = np.zeros(RATE // 3, np.float32)
    x = np.concatenate([pad, word, pad])
    stream("c", 1, x)
    out, _ = decode_wav(asyncio.run(prepare_streamed(to_wav(x, RATE), "browser", "c", 1, len(x))))
    assert len(out) == 0 and iso.last_turn("c")["background"]


def test_listen_and_a_turn_that_names_the_phrase(api, sql, monkeypatch) -> None:  # noqa: ANN001, F811
    call_id = _open_call(api, _seed_agent(sql))
    x = person("03")[: RATE * 3]
    for at in range(0, len(x), PIECE):
        pcm = (np.clip(x[at : at + PIECE], -1, 1) * 32767).astype("<i2").tobytes()
        res = api.post(
            "/playground/listen",
            data={"callId": call_id, "seq": "0", "offset": str(at)},
            files={"audio": ("piece.pcm", pcm, "application/octet-stream")},
        )
        assert res.status_code == 204, res.text
    heard: list[float] = []

    async def transcribe(audio: bytes, **kw):  # noqa: ANN003
        samples, _ = decode_wav(audio)
        heard.append(level_db(samples))
        return {"text": "Salom", "engine": "local", "language": "uz"}

    monkeypatch.setattr(pv, "transcribe", transcribe)
    # The uploaded WAV is silence: if the turn used it, STT would hear nothing at all.
    form = {"callId": call_id, "lang": "uz", "sttEngine": "local", "phraseSeq": "0", "phraseSamples": str(len(x))}
    files = {"audio": ("speech.wav", to_wav(np.zeros(len(x), np.float32), RATE), "audio/wav")}
    events = _events(api.post("/playground/turn", data=form, files=files))
    assert events[0]["t"] == "heard" and heard and heard[0] > -40  # the streamed voice, not the WAV
    assert events[0]["isolation"]["streamed"] and events[0]["isolation"]["status"] == "ran"
    # Pieces for a call that is not this tenant's, or a garbled form, are refused.
    bad = api.post("/playground/listen", data={"callId": "cal_x", "seq": "0", "offset": "0"}, files=files)
    assert bad.status_code in (400, 410)
    assert api.post("/playground/listen", data={"callId": call_id, "seq": "x"}).status_code == 400
