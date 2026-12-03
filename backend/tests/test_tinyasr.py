"""tinyasr in the app (app/speech/tinyasr.py): spelling, availability, the phrase engine, and the live stream whose
finish() answers with the phrase pass started at a 0.4 s pause. The Node worker is faked, except in the last test,
which runs the real one where models/tinyasr is installed."""

import asyncio

import numpy as np
import pytest

from app.speech import speko_live, stt, tinyasr
from app.speech.tts import pcm_to_wav

SR = 16000


def _pcm(seconds: float, loud: bool) -> bytes:
    n = int(SR * seconds)
    t = np.arange(n) / SR
    x = 0.3 * np.sin(2 * np.pi * 220 * t) if loud else np.zeros(n)
    return (x * 32767).astype("<i2").tobytes()


def test_standard_spelling_and_words() -> None:
    assert tinyasr.standard("Savollaringiz bölsa, qönğiroq qiling. Çunki Şu") == (
        "Savollaringiz boʻlsa, qoʻngʻiroq qiling. Chunki Shu"
    )
    words = [{"text": "Bugun"}, {"text": "uçun"}, {"text": "sa", "join": True}, {"text": ""}, {"text": "töğri."}]
    assert tinyasr.words_text(words) == "Bugun uchunsa toʻgʻri."


def test_available_needs_the_files_and_node(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("TINYASR_DIR", str(tmp_path))
    monkeypatch.setattr(tinyasr, "node_binary", lambda: "node")
    monkeypatch.setattr(tinyasr, "_failed", {})
    assert not tinyasr.tinyasr_available()
    for name in ("tinyasr-mt.wasm", "uz.tzf.gz", "silero_vad.onnx.gz"):
        (tmp_path / name).write_bytes(b"x")
    assert tinyasr.tinyasr_available()
    monkeypatch.setattr(tinyasr, "node_binary", lambda: None)
    assert not tinyasr.tinyasr_available()


@pytest.fixture
def installed(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """tinyasr reported installed; passes answered by a fake that records the audio it got."""
    seen: list[bytes] = []
    monkeypatch.setattr(tinyasr, "tinyasr_available", lambda: True)
    monkeypatch.setattr(speko_live, "tinyasr_available", lambda: True)

    async def fake_pass(pcm16: bytes, beam: int = 1) -> str:  # noqa: ARG001
        seen.append(pcm16)
        await asyncio.sleep(0.01)
        return "Assalomu alaykum." if pcm16.strip(b"\x00") else ""

    monkeypatch.setattr(tinyasr, "transcribe_pcm", fake_pass)
    return seen


def test_phrase_engine(installed: list[bytes]) -> None:
    wav = pcm_to_wav(_pcm(1.0, True), SR)
    heard = asyncio.run(stt.transcribe(wav, language="uz", clean=True, engine="tinyasr"))
    assert heard == {"text": "Assalomu alaykum.", "engine": "tinyasr", "language": "uz"}
    assert len(installed) == 1  # one pass, no noise cleaner in front of it
    one = asyncio.run(stt.transcribe_one("tinyasr_live", wav, "uz"))
    assert one["text"] == "Assalomu alaykum." and one["engine"] == "tinyasr_live"
    assert stt.stt_engines()["tinyasr"] and stt.stt_engine_ids()["tinyasr_live"]


def test_phrase_engine_not_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tinyasr, "tinyasr_available", lambda: False)
    with pytest.raises(stt.SttError, match="tinyasr_not_configured"):
        asyncio.run(stt.transcribe(pcm_to_wav(_pcm(1.0, True), SR), engine="tinyasr"))


class FakeWorker:
    """The live worker: every push answers with the words so far."""

    def __init__(self) -> None:
        self.ops: list[str] = []

    async def request(self, op: str, **fields: object) -> dict:  # noqa: ARG002
        self.ops.append(op)
        if op == "push":
            return {
                "ok": True,
                "events": [{"type": "partial", "open": [{"text": "Assalomu"}], "tail": [{"text": "alay"}]}],
            }
        return {"ok": True}


@pytest.fixture
def live_worker(monkeypatch: pytest.MonkeyPatch, installed: list[bytes]) -> FakeWorker:  # noqa: ARG001
    w = FakeWorker()
    monkeypatch.setattr(tinyasr, "_worker", lambda name: w)  # noqa: ARG005
    return w


def _feed(live: tinyasr.TinyasrLive, pcm: bytes) -> list[str]:
    async def run() -> list[str]:
        return [await live.feed(pcm[i : i + 8000]) for i in range(0, len(pcm), 8000)]

    return asyncio.run(run())


def test_live_words_then_the_pass_started_at_the_pause(live_worker: FakeWorker, installed: list[bytes]) -> None:
    async def scenario() -> tuple[list[str], str, bool]:
        live = tinyasr.TinyasrLive()
        shown = []
        # 1.5 s of speech, then 1.25 s of quiet in quarter-second pieces (several after the 0.4 s mark)
        for piece in (_pcm(0.25, True),) * 6 + (_pcm(0.25, False),) * 5:
            shown.append(await live.feed(piece))
        started = live.early is not None
        heard = await live.finish(b"")
        return shown, heard, started

    shown, heard, started = asyncio.run(scenario())
    assert shown[0] == "Assalomu alay" and started
    assert heard == "Assalomu alaykum."
    assert len(installed) == 1  # one pass for the pause, reused by finish (more quiet started no second one)
    assert live_worker.ops[0] == "open" and live_worker.ops[-1] == "close"


def test_speech_after_the_pause_needs_a_fresh_pass(live_worker: FakeWorker, installed: list[bytes]) -> None:  # noqa: ARG001
    async def scenario() -> str:
        live = tinyasr.TinyasrLive()
        for piece in (_pcm(0.25, True),) * 4 + (_pcm(0.25, False),) * 3 + (_pcm(0.25, True),) * 2:
            await live.feed(piece)
        assert live.early is None  # the caller went on: the early pass is dropped
        return await live.finish(_pcm(0.25, False))

    assert asyncio.run(scenario()) == "Assalomu alaykum."
    # The dropped early pass may never have started (then nothing went to the worker); the answer is a pass of the
    # whole phrase: all ten quarter-second pieces.
    assert len(installed[-1]) == 10 * int(SR * 0.25) * 2


def test_live_router_serves_tinyasr_live(installed: list[bytes]) -> None:  # noqa: ARG001
    assert speko_live.live_engine("tinyasr_live") and speko_live.live_ready("tinyasr_live")

    async def scenario() -> object:
        try:
            return await speko_live.stream_for("u1", "sid-tiny-0001", "tinyasr_live", "t1")
        finally:
            await speko_live.close_stream("u1", "sid-tiny-0001")

    assert isinstance(asyncio.run(scenario()), tinyasr.TinyasrLive)


@pytest.mark.skipif(not tinyasr.tinyasr_available(), reason="models/tinyasr or node not installed here")
def test_real_worker_quiet_and_tone() -> None:
    """The real Node worker: quiet and a plain tone are no words (and the worker answers at all)."""

    async def scenario() -> tuple[str, str]:
        try:
            return await tinyasr.transcribe_pcm(_pcm(1.0, False)), await tinyasr.transcribe_pcm(_pcm(1.0, True))
        finally:
            await tinyasr.shutdown()

    quiet, tone = asyncio.run(scenario())
    assert quiet == ""
    assert isinstance(tone, str)
