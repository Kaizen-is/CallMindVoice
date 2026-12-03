"""
Speech to speech in the Playground (app/sts.py, /playground/sts): gemini-4-live in place of STT, LLM
and TTS. Google is a fake WebSocket server here; the knowledge base is the website-import fixture.
"""

import asyncio
import base64
import json
import threading
import time
from collections.abc import Iterator

import pytest
import websockets
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import sts
from app.speech.sts_voices import DEFAULT_VOICE, STS_VOICES, sts_voice
from tests.test_speko_live import _free_port
from tests.test_website_knowledge import (  # noqa: F401 - fixtures
    LOAN,
    TENANT,
    WRITE_KEY,
    _import_all,
    api,
    bearer,
    migrated,
    seed_agent,
)

AUDIO_24K = base64.b64encode(b"\x00\x01" * 240).decode()
PIECE = base64.b64encode(b"\x00\x00" * 1600).decode()  # 100 ms of 16 kHz quiet


class FakeGoogle:
    """gemini-4-live as far as the bridge can tell: greets, hears, searches, answers."""

    def __init__(self, ask: bool = True) -> None:
        self.ask = ask
        self.setup: dict | None = None
        self.audio: list[bytes] = []
        self.tool_responses: list[dict] = []
        self.client_content: list[dict] = []
        self.asked = False
        self.sessions = 0

    async def send(self, ws, message: dict) -> None:  # noqa: ANN001
        await ws.send(json.dumps(message))

    async def handler(self, ws) -> None:  # noqa: ANN001
        self.sessions += 1
        self.setup = json.loads(await ws.recv())
        await self.send(ws, {"setupComplete": {}})
        async for raw in ws:
            m = json.loads(raw)
            if "clientContent" in m:
                self.client_content.append(m["clientContent"])
                await self.send(ws, {"serverContent": {"outputTranscription": {"text": "Assalomu alaykum!"}}})
                part = {"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": AUDIO_24K}}
                await self.send(ws, {"serverContent": {"modelTurn": {"parts": [part]}}})
                await self.send(ws, {"serverContent": {"turnComplete": True}})
            elif "realtimeInput" in m:
                self.audio.append(base64.b64decode(m["realtimeInput"]["audio"]["data"]))
                if self.ask and not self.asked and sum(map(len, self.audio)) >= 3200:
                    self.asked = True
                    await self.send(ws, {"serverContent": {"inputTranscription": {"text": "Avtokredit foizi qancha?"}}})
                    call = {"id": "fc1", "name": "search_knowledge_base", "args": {"query": "Avtokredit foiz stavkasi"}}
                    await self.send(ws, {"toolCall": {"functionCalls": [call]}})
            elif "toolResponse" in m:
                self.tool_responses.append(m["toolResponse"])
                await self.send(ws, {"serverContent": {"outputTranscription": {"text": "Foizi 0 dan 12 foizgacha."}}})
                await self.send(ws, {"usageMetadata": {"promptTokenCount": 120, "responseTokenCount": 80}})
                await self.send(ws, {"serverContent": {"turnComplete": True}})


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> Iterator[callable]:
    """Start a fake Google on its own thread; the bridge is pointed at it."""
    servers: list[tuple[asyncio.AbstractEventLoop, threading.Thread]] = []

    def start(fake: FakeGoogle) -> FakeGoogle:
        port = _free_port()
        loop = asyncio.new_event_loop()
        ready = threading.Event()

        async def serve() -> websockets.Server:
            return await websockets.serve(fake.handler, "127.0.0.1", port)

        def run() -> None:
            asyncio.set_event_loop(loop)
            server = loop.run_until_complete(serve())
            ready.set()
            loop.run_forever()
            server.close()
            loop.run_until_complete(server.wait_closed())

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        ready.wait(5)
        servers.append((loop, thread))
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
        monkeypatch.setenv("STS_LIVE_URL", f"ws://127.0.0.1:{port}")
        return fake

    yield start
    for loop, thread in servers:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)


def read_until(ws, key: str, seen: list[dict] | None = None, limit: int = 50) -> dict:  # noqa: ANN001
    for _ in range(limit):
        message = ws.receive_json()
        if seen is not None:
            seen.append(message)
        if key in message:
            return message
        assert "error" not in message, message
    raise AssertionError(f"no {key!r}")


def hang_up(ws) -> None:  # noqa: ANN001
    """Stop, then wait for the server to close the socket (its bookkeeping is done by then)."""
    ws.send_json({"stop": True})
    with pytest.raises(WebSocketDisconnect):
        for _ in range(100):
            ws.receive_json()


def wait_for(check, timeout: float = 5.0):  # noqa: ANN001, ANN201
    deadline = time.monotonic() + timeout
    while True:
        value = check()
        if value or time.monotonic() > deadline:
            return value
        time.sleep(0.05)


# ── what the model is told ──────────────────────────────────────────


def test_setup_names_the_model_voice_tool_and_agent() -> None:
    agent = {
        "name": "Laylo",
        "instructions": "Always offer the mobile app.",
        "persona": "friendly",
        "greeting": "Salom!",
    }
    setup = sts.setup_message(agent, "charon", "uz")["setup"]
    assert setup["model"] == "models/gemini-4-live"
    speech = setup["generationConfig"]["speechConfig"]
    assert speech == {
        "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": "charon"}}
    }  # the reply language follows the caller
    names = [d["name"] for d in setup["tools"][0]["functionDeclarations"]]
    assert names == ["search_knowledge_base", "open_page"]
    text = setup["systemInstruction"]["parts"][0]["text"]
    assert "You are Laylo" in text and "Speak Uzbek" in text and "Always offer the mobile app." in text
    assert (
        "search_knowledge_base(query)" in text
        and "open_page(page)" in text
        and "every follow-up" in text
        and '"Salom!"' in text
    )
    pinned = sts.setup_message(agent, "charon", "ru", pin_language=True)["setup"]["generationConfig"]
    assert pinned["speechConfig"]["languageCode"] == "ru-RU"


def test_45_voices_20_male_20_female_5_neutral() -> None:
    genders = [v["gender"] for v in STS_VOICES]
    assert (genders.count("male"), genders.count("female"), genders.count("neutral")) == (20, 20, 5)
    assert len({v["id"] for v in STS_VOICES}) == 45
    assert sts_voice("ru-ru-concierge-1") == "ru-ru-concierge-1"
    assert sts_voice("not-a-voice") == DEFAULT_VOICE == "tr-tr-tutor-1"


def test_search_reads_the_agents_knowledge_base(api, sql) -> None:  # noqa: ANN001, F811
    _import_all(api)
    agent = {"id": seed_agent(sql), "tenant_id": TENANT, "confidence_threshold": 0.55}
    payload, citations, shown = asyncio.run(
        sts.search_knowledge(TENANT, agent, "call_x", "Avtokredit foiz stavkasi", "uz")
    )
    assert payload["found"] is True and "Foiz stavkasi: 0% dan 12% gacha" in payload["excerpts"]
    assert citations[0]["documentTitle"] == "Avtokredit" and shown["hits"][0]["title"] == "Avtokredit"
    nothing, none, _ = asyncio.run(sts.search_knowledge(TENANT, agent, "call_x", "", "uz"))
    assert nothing["found"] is False and "Never guess" in nothing["note"] and none == []


# ── the call ────────────────────────────────────────────────────────


def test_a_call_greets_hears_searches_answers_and_is_saved(api, sql, google) -> None:  # noqa: ANN001, F811
    _import_all(api)
    agent_id = seed_agent(sql)
    fake = google(FakeGoogle())
    seen: list[dict] = []
    with api.websocket_connect("/playground/sts") as ws:
        ws.send_json({"start": {"agentId": agent_id, "voice": "ar-001-csagent-11"}})
        ready = read_until(ws, "ready", seen)["ready"]
        assert (
            ready["voice"] == "ar-001-csagent-11" and ready["model"] == "gemini-4-live" and ready["isolation"] is False
        )
        greeting = read_until(ws, "turn", seen)["turn"]
        assert greeting["said"] == "Assalomu alaykum!" and greeting["heard"] == ""
        assert any(m.get("audio") == AUDIO_24K for m in seen)
        ws.send_json({"audio": PIECE})
        ws.send_json({"audio": PIECE})
        search = read_until(ws, "search", seen)["search"]
        assert search["query"] == "Avtokredit foiz stavkasi" and search["hits"][0]["title"] == "Avtokredit"
        turn = read_until(ws, "turn", seen)["turn"]
        assert turn["heard"] == "Avtokredit foizi qancha?" and turn["said"] == "Foizi 0 dan 12 foizgacha."
        assert turn["citations"][0]["documentTitle"] == "Avtokredit"
        assert {"heard": "Avtokredit foizi qancha?"} in seen
        hang_up(ws)

    call_id = ready["callId"]
    setup = fake.setup["setup"]
    assert setup["model"] == "models/gemini-4-live"
    assert (
        setup["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"]
        == "ar-001-csagent-11"
    )
    instruction = setup["systemInstruction"]["parts"][0]["text"]
    assert "Isomiddin" in instruction
    assert "KNOWLEDGE BASE CATALOG" in instruction and "Avtokredit" in instruction  # the pages it can open
    assert fake.client_content and fake.client_content[0]["turnComplete"] is True  # the agent speaks first
    response = fake.tool_responses[0]["functionResponses"][0]
    assert response["id"] == "fc1" and response["response"]["found"] is True
    assert "0% dan 12% gacha" in response["response"]["excerpts"]
    assert sum(map(len, fake.audio)) == 6400  # the caller's audio went up as it came

    turns = wait_for(
        lambda: sql("SELECT role, text, citations_json FROM turns WHERE call_id = ? ORDER BY ordinal", call_id)
    )
    assert [(r, t) for r, t, _ in turns] == [
        ("agent", "Assalomu alaykum!"),
        ("caller", "Avtokredit foizi qancha?"),
        ("agent", "Foizi 0 dan 12 foizgacha."),
    ]
    assert json.loads(turns[2][2])[0]["documentTitle"] == "Avtokredit"
    assert wait_for(lambda: sql("SELECT ended_at IS NOT NULL, turns FROM calls WHERE id = ?", call_id)[0][0])
    usage = wait_for(lambda: sql("SELECT kind, engine, tokens_in, tokens_out, ok FROM model_usage WHERE kind = 'sts'"))
    assert usage == [("sts", "gemini_live_sts", 120, 80, 1)]


def test_isolation_cleans_the_audio_on_the_way_up_and_switches_mid_call(
    api,  # noqa: ANN001, F811
    sql,  # noqa: ANN001
    google,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Marked:
        def process(self, pcm: bytes) -> bytes:
            return b"\x07\x00" * (len(pcm) // 2)

    monkeypatch.setattr(sts, "isolation_ready", lambda: True)
    monkeypatch.setattr(sts, "Isolator", Marked)
    fake = google(FakeGoogle(ask=False))
    with api.websocket_connect("/playground/sts") as ws:
        ws.send_json({"start": {"agentId": seed_agent(sql), "isolation": True}})
        assert read_until(ws, "ready")["ready"]["isolation"] is True
        read_until(ws, "turn")
        ws.send_json({"audio": PIECE})
        assert wait_for(lambda: fake.audio) and fake.audio[0] == b"\x07\x00" * 1600
        ws.send_json({"isolation": False})
        assert read_until(ws, "isolation") == {"isolation": False}
        ws.send_json({"audio": PIECE})
        assert wait_for(lambda: len(fake.audio) == 2) and fake.audio[1] == b"\x00\x00" * 1600
        hang_up(ws)


def test_refused_without_a_login_or_a_key(api, client: TestClient, sql) -> None:  # noqa: ANN001, F811
    with client.websocket_connect("/playground/sts") as ws:
        assert ws.receive_json() == {"error": "unauthorized"}
    with api.websocket_connect("/playground/sts") as ws:
        assert ws.receive_json() == {"error": "sts_not_configured"}


def test_google_refusing_is_told_to_the_page(api, sql, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001, F811
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("STS_LIVE_URL", f"ws://127.0.0.1:{_free_port()}")  # nobody listens
    with api.websocket_connect("/playground/sts") as ws:
        ws.send_json({"start": {"agentId": seed_agent(sql)}})
        message = ws.receive_json()
        assert message["error"] == "sts_unreachable"


def test_models_page_and_playground_offer_it(api, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001, F811
    page = api.get("/views/models/sts").json()
    assert page["available"] is False and len(page["voices"]) == 45
    assert page["models"][0]["id"] == "gemini-4-live" and page["tool"]["name"] == "search_knowledge_base"
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    playground = api.get("/views/playground").json()["sts"]
    assert playground["available"] is True and len(playground["voices"]) == 45


def test_talking_over_the_agent_closes_the_exchange(monkeypatch: pytest.MonkeyPatch) -> None:
    saved: list[tuple[str, str]] = []
    monkeypatch.setattr(sts, "save_exchange", lambda t, c, heard, said, lang, cit: saved.append((heard, said)))

    class Gone:
        application_state = None  # the page is not listening: nothing is sent

    call = sts.StsCall(Gone(), tenant_id=TENANT, agent={"name": "A"}, call_id="call_x", voice="kore", lang="uz")

    async def run() -> None:
        await call.on_content({"inputTranscription": {"text": "Kredit haqida"}})
        await call.on_content({"outputTranscription": {"text": "Bizda uch xil kredit bor, birinchisi"}})
        await call.on_content({"interrupted": True})
        await call.on_content({"inputTranscription": {"text": "Avtokredit"}})
        await call.on_content({"outputTranscription": {"text": "Avtokredit 12 foizgacha."}, "turnComplete": True})
        await call.on_content({"turnComplete": True})  # nothing new: nothing saved

    asyncio.run(run())
    assert saved == [
        ("Kredit haqida", "Bizda uch xil kredit bor, birinchisi"),
        ("Avtokredit", "Avtokredit 12 foizgacha."),
    ]


def test_a_voice_sample_is_made_once_then_kept(api, google) -> None:  # noqa: ANN001, F811
    from app.sts_samples import sample_dir, sample_text

    fake = google(FakeGoogle(ask=False))
    first = api.get("/playground/sts/sample", params={"voice": "tr-tr-tutor-1"})
    assert first.status_code == 200 and first.headers["content-type"] == "audio/wav"
    assert first.content[:4] == b"RIFF" and len(first.content) == 44 + 480
    setup = fake.setup["setup"]
    assert (
        setup["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"] == "tr-tr-tutor-1"
    )
    assert setup["generationConfig"]["speechConfig"]["languageCode"] == "uz-UZ"
    assert sample_text("tr-tr-tutor-1") in fake.client_content[0]["turns"][0]["parts"][0]["text"]
    sessions = fake.sessions  # one, or two when the words wandered from the line
    again = api.get("/playground/sts/sample", params={"voice": "tr-tr-tutor-1"})
    assert again.content == first.content and fake.sessions == sessions  # kept: Google is not asked again
    assert (sample_dir() / "tr-tr-tutor-1.wav").exists() and (sample_dir() / "tr-tr-tutor-1.json").exists()
    assert api.get("/playground/sts/sample", params={"voice": "nobody"}).status_code == 404
    page = api.get("/views/models/sts").json()
    voice = next(v for v in page["voices"] if v["id"] == "tr-tr-tutor-1")
    assert voice["sample"] == sample_text("tr-tr-tutor-1") and voice["sampleReady"] is True


def test_the_catalog_lists_the_pages_and_open_page_reads_one(api, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001, F811
    _import_all(api)
    news = {**LOAN, "url": "https://brb.uz/axborot-markazi/yangilik-1", "kind": "news", "group": "news",
            "title": "BRB yangiligi", "fingerprint": "sha256:news-1"}  # fmt: skip
    api.put("/knowledge/pages", json={"pages": [news]}, headers=bearer(WRITE_KEY))
    catalog = sts.build_catalog(TENANT)
    assert catalog.text.startswith("KNOWLEDGE BASE CATALOG")
    assert {"Avtokredit", "Humo karta", "BRB yangiligi"} <= set(catalog.titles.values())
    n = next(k for k, title in catalog.titles.items() if title == "Avtokredit")
    payload, citations, shown = sts.open_page(catalog, n)
    assert "Kredit muddati: 60 oygacha" in payload["text"] and payload["url"].endswith("/avtokredit")
    assert citations[0]["documentTitle"] == "Avtokredit"
    assert (
        shown["open"] is True
        and shown["query"] == f"#{n}"
        and shown["hits"] == [{"title": "Avtokredit", "heading": ""}]
    )
    missing, none, _ = sts.open_page(catalog, 999)
    assert "No page" in missing["error"] and none == []

    # A site with many news articles leaves them to the search.
    monkeypatch.setattr(sts, "NEWS_LISTED_UP_TO", 0)
    fewer = sts.build_catalog(TENANT)
    assert "BRB yangiligi" not in fewer.titles.values() and "Not listed: 1 news articles (brb)" in fewer.text


def test_search_excerpts_name_the_page_to_open(api, sql) -> None:  # noqa: ANN001, F811
    _import_all(api)
    agent = {"id": seed_agent(sql), "tenant_id": TENANT, "confidence_threshold": 0.55}
    catalog = sts.build_catalog(TENANT)
    n = next(k for k, title in catalog.titles.items() if title == "Avtokredit")
    payload, _, _ = asyncio.run(
        sts.search_knowledge(TENANT, agent, "call_x", "Avtokredit foiz stavkasi", "uz", catalog)
    )
    assert f"[#{n}] Avtokredit" in payload["excerpts"]


def test_warming_loads_the_knowledge_base_before_the_first_question(api, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001, F811
    from app.rag import routing

    _import_all(api)
    routing._cache.clear()
    routing.warm(TENANT)
    gc = routing._cache[TENANT]
    assert (("personal_loans",), "uz") in gc.subsets and ((), None) in gc.subsets  # group searches ready
    started: list[str] = []
    monkeypatch.setattr(routing.threading, "Thread", lambda **kw: started.append(kw["name"]) or None)
    routing.warm_soon(TENANT)  # KNOWLEDGE_WARMUP=0 in the tests: nothing starts
    assert started == []


def test_a_sample_that_adds_words_is_not_close_enough() -> None:
    from app.sts_samples import close_enough

    line = "Buyurtmangiz ertaga soat o‘n birda yetkaziladi."
    assert close_enough(line, "Buyurtmangiz ertaga soat o'n birda yetkaziladi")
    assert not close_enough(
        line, "To‘liq ishonch bildirib aytish mumkinki, buyurtmangiz ertaga soat o‘n birda yetkaziladi."
    )
    assert not close_enough(line, "Hisobingizda o‘n ikki ming so‘m qoldi.")
