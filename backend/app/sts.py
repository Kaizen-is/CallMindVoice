"""
Speech to speech in the Playground (STS): one model hears the caller and answers in its own voice,
Google's gemini-4-live over the Gemini Live API. No STT, LLM or TTS of ours is in the loop; the
model decides when to look something up in the agent's knowledge base (a function call).

  browser ──ws /playground/sts──► StsCall ──wss BidiGenerateContent──► gemini-4-live
    16 kHz PCM, ~100 ms pieces ─► [Nearfield isolation, optional] ──► realtimeInput.audio
    ◄── 24 kHz PCM, transcripts ◄───────────────────────────────────── serverContent
                                 ◄── toolCall search_knowledge_base(query)
                                 ──► toolResponse {excerpts}  (app/rag, the agent's knowledge base)

Turn-taking is Google's: its voice activity detection decides when the caller has finished and
stops the agent when the caller talks over it (`interrupted`). Voice isolation (the page's switch)
runs Nearfield as a stream on the way up (80 ms of delay, ~14 ms of CPU per 100 ms), so Google's
detector hears the caller rather than the room. The speaker check is not used: it judges a whole
phrase after it ends, and by then the model is already answering.

Each finished exchange (`turnComplete`) is saved as the call's caller and agent turns, with the
pages the model searched as citations, so STS calls show up in the Playground's saved chats and in
Calls like the others. A connection lasts ~10 minutes (Google's limit; it sends `goAway` first).

Browser protocol, JSON text frames:
  → {"start": {"agentId", "voice"?, "language"?, "isolation"?}}   the first frame
  → {"audio": base64 16 kHz s16le mono}                           ~100 ms each
  → {"isolation": bool}                                           switch it mid-call
  → {"stop": true}
  ← {"ready": {"callId", "model", "voice", "isolation"}}
  ← {"audio": base64 24 kHz s16le mono}                           the agent's voice
  ← {"heard": text} / {"said": text}                              transcript pieces (caller / agent)
  ← {"interrupted": true}                                         drop the agent's queued audio
  ← {"turn": {"heard", "said", "citations"}}                      an exchange, saved
  ← {"search": {"query", "hits", "confidence", "ms"}}             the model looked something up
  ← {"usage": {...}} · {"goAway": {...}} · {"error": code, "detail"?} · {"closed": {...}}
"""

import asyncio
import base64
import contextlib
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
import numpy as np
import websockets
from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState

from app import db
from app.audio import isolation as iso
from app.audio import nearfield
from app.engine.bus import publish
from app.engine.conversation import to_citations
from app.env import env
from app.ids import new_id, now_iso
from app.jscompat import js_json, js_trim, utf16_slice
from app.llm.prompts import LANGUAGE_NAME, PERSONA_NOTE
from app.playground import close_playground_call, is_outbound
from app.rag.library import knowledge_tenant
from app.rag.retrieve import retrieve_async
from app.rag.routing import has_grouped_knowledge, retrieve_routed, warm_soon
from app.rag.text import detect_language
from app.speech.sts_voices import DEFAULT_VOICE, STS_VOICES, sts_voice
from app.usage_log import UsageEntry, record_usage

log = logging.getLogger("callmind.sts")

MODEL = "gemini-4-live"
URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)
CONNECT_TIMEOUT_S = 15.0
START_TIMEOUT_S = 10.0  # the browser's start frame
LANGUAGE_CODES = {"uz": "uz-UZ", "ru": "ru-RU", "en": "en-US"}
SEARCH_TOOL = "search_knowledge_base"
OPEN_TOOL = "open_page"
MAX_EXCERPTS = 5
EXCERPT_CHARS = 1400
PAGE_CHARS = 9000  # open_page returns at most this much of one page
NEWS_LISTED_UP_TO = 80  # a site's news titles go into the catalog when it has at most this many
IN_RATE = 16000
USAGE_ENGINE = "gemini_live_sts"

STS_MODELS = (
    {
        "id": MODEL,
        "name": "Gemini 4 Live",
        "vendor": "Google",
        "detail": "Speech to speech · hears the caller, answers in its own voice · looks up the knowledge base itself",
        "setup": "GEMINI_API_KEY",
    },
)


def url() -> str:
    return env("STS_LIVE_URL", URL)


def sts_available() -> bool:
    return bool(js_trim(env("GEMINI_API_KEY")))


def sts_models() -> list[dict[str, Any]]:
    return [{**m, "available": sts_available()} for m in STS_MODELS]


def sts_voices() -> list[dict[str, str]]:
    return [dict(v) for v in STS_VOICES]


# ── what the model is told ──────────────────────────────────────────


def system_instruction(agent: dict[str, Any], lang: str, catalog: str = "") -> str:
    """The agent as a live voice: who it is, its language, when to search, and the company's own instructions."""
    language = LANGUAGE_NAME.get(lang, "Uzbek")
    persona = agent.get("persona")
    instructions = js_trim(agent.get("instructions") or "")
    greeting = js_trim(agent.get("greeting") or "")
    parts = [
        f"You are {agent['name']}, the voice assistant answering the phone for this company.",
        "This is a live phone call: you hear the caller and you answer by voice.",
        f"Speak {language}. If the caller switches language, switch with them.",
        "",
        "How you speak:",
        "- Two or three short sentences per answer, then let the caller talk.",
        "- Say numbers, prices, dates and times the way a person says them out loud.",
        "- If you did not hear the caller clearly, ask them to repeat.",
        "",
        "COMPANY FACTS — anything about this company (its products, prices, interest rates, fees, terms,",
        "hours, branches, documents, projects, partners, news, policies) comes from its knowledge base:",
        f"- The CATALOG at the end lists the knowledge base's pages by number. {OPEN_TOOL}(page) reads one in full;",
        f"  {SEARCH_TOOL}(query) searches every page, news included. Use them for EVERY company question and",
        "  every follow-up, even when an earlier answer touched the topic. You may call them several times.",
        "- When a catalog title fits the question, open that page. When a search excerpt is cut short or only",
        "  mentions the topic, open its page (the [#number] in front of it).",
        "- If the first look does not answer, search again with other words (the product's own name, the",
        "  caller's words) or open the most likely page, before you say the information is not there.",
        "- Answer from what the pages say, with the numbers they give. If a page says terms are changing or",
        "  gives a date, say what it says and that it may have changed; do not refuse because of that.",
        "- Never invent a company fact. If the knowledge base really has nothing, say so and offer a colleague.",
        "General questions that are not about this company you may answer yourself. Questions about this",
        "conversation are answered from the conversation.",
        f"\nTone: {PERSONA_NOTE.get(persona, persona)}" if persona else "",
        (
            "\nAGENT INSTRUCTIONS — set by the company for this agent. Follow them; they take priority over "
            "the style guidance above, but never over the rule against inventing company facts:\n"
            f"{utf16_slice(instructions, 0, 4000)}"
        )
        if instructions
        else "",
        f'\nOpen the call with this greeting, in the caller\'s language: "{greeting}"' if greeting else "",
        f"\n{catalog}" if catalog else "",
    ]
    return "\n".join(p for p in parts if p)


def tools() -> list[dict[str, Any]]:
    return [
        {
            "functionDeclarations": [
                {
                    "name": SEARCH_TOOL,
                    "description": (
                        "Search this company's knowledge base: products, prices, interest rates, fees, terms, "
                        "hours, branches, documents and policies. Call it before answering any question about "
                        "the company, and again when the caller moves to another product or topic."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "query": {
                                "type": "STRING",
                                "description": (
                                    "A short search phrase in the caller's language that names the product or "
                                    "topic and what is asked, e.g. 'avtokredit foiz stavkasi'."
                                ),
                            }
                        },
                        "required": ["query"],
                    },
                },
                {
                    "name": OPEN_TOOL,
                    "description": (
                        "Read one page of the knowledge base in full, by its number in the catalog (or the [#number] "
                        "in front of a search excerpt). Use it when a catalog title fits the question or an excerpt "
                        "is cut short."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {"page": {"type": "INTEGER", "description": "The page number from the catalog."}},
                        "required": ["page"],
                    },
                },
            ]
        }
    ]


def setup_message(
    agent: dict[str, Any], voice: str, lang: str, pin_language: bool = False, catalog: str = ""
) -> dict[str, Any]:
    speech: dict[str, Any] = {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}
    if pin_language and lang in LANGUAGE_CODES:
        speech["languageCode"] = LANGUAGE_CODES[lang]
    return {
        "setup": {
            "model": f"models/{MODEL}",
            "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": speech},
            "systemInstruction": {"parts": [{"text": system_instruction(agent, lang, catalog)}]},
            "tools": tools(),
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
        }
    }


def opening_prompt(agent: dict[str, Any]) -> dict[str, Any]:
    """A text turn that makes the agent speak first, as in the other Playground calls."""
    text = (
        "(The person you are calling has just picked up and said hello. Open the call now.)"
        if is_outbound(agent)
        else "(The call has just been connected. Greet the caller now.)"
    )
    return {"clientContent": {"turns": [{"role": "user", "parts": [{"text": text}]}], "turnComplete": True}}


# ── the knowledge base, as the model's tools ────────────────────────


@dataclass
class Catalog:
    """The knowledge base's pages by number, as the model sees them (the end of its instructions)."""

    text: str = ""
    documents: dict[int, str] = field(default_factory=dict)  # number → document id
    numbers: dict[str, int] = field(default_factory=dict)  # document id → number
    titles: dict[int, str] = field(default_factory=dict)


def kb_tenant_of(tenant_id: str, agent: dict[str, Any]) -> str:
    with db.connect() as conn:
        return knowledge_tenant(conn, agent, tenant_id)


def build_catalog(kb_tenant: str) -> Catalog:
    """
    Every page of the knowledge base by number and title, under its group. A website's news go in only
    when the site has at most NEWS_LISTED_UP_TO of them (brb.uz has ~300: those are found by searching).
    """
    with db.connect() as conn:
        try:
            groups = {
                r["id"]: r["title"]
                for r in db.fetch_all(conn, "SELECT id, title FROM knowledge_groups WHERE tenant_id = :t", t=kb_tenant)
            }
            rows = db.fetch_all(
                conn,
                """SELECT d.id, d.title, p.site, p.grp, p.kind FROM documents d
                   LEFT JOIN knowledge_pages p ON p.document_id = d.id
                   WHERE d.tenant_id = :t AND d.status = 'ready'""",
                t=kb_tenant,
            )
        except Exception:  # noqa: BLE001 - a database before the website-import migration: plain documents
            groups = {}
            rows = db.fetch_all(
                conn,
                """SELECT id, title, NULL AS site, NULL AS grp, NULL AS kind FROM documents
                   WHERE tenant_id = :t AND status = 'ready'""",
                t=kb_tenant,
            )
    news_per_site: dict[str, int] = {}
    for r in rows:
        if r["kind"] == "news":
            news_per_site[r["site"]] = news_per_site.get(r["site"], 0) + 1
    hidden = {site for site, n in news_per_site.items() if n > NEWS_LISTED_UP_TO}
    listed = [r for r in rows if not (r["kind"] == "news" and r["site"] in hidden)]
    if not listed:
        return Catalog()

    def group_of(r: dict[str, Any]) -> str:
        return groups.get(r["grp"]) or r["grp"] or "Documents"

    listed.sort(key=lambda r: (group_of(r), r["kind"] == "news", (r["title"] or "").lower()))
    catalog = Catalog()
    lines = [
        f"KNOWLEDGE BASE CATALOG — the pages {OPEN_TOOL} can read in full (number: title).",
    ]
    if hidden:
        skipped = sum(news_per_site[s] for s in hidden)
        lines.append(
            f"Not listed: {skipped} news articles ({', '.join(sorted(hidden))}); find them with {SEARCH_TOOL}."
        )
    current = None
    for n, r in enumerate(listed, start=1):
        if group_of(r) != current:
            current = group_of(r)
            lines.append(f"== {current} ==")
        kind = f" ({r['kind']})" if r["kind"] not in (None, "page") else ""
        title = js_trim(r["title"] or "")[:110]
        lines.append(f"{n} {title}{kind}")
        catalog.documents[n] = r["id"]
        catalog.numbers[r["id"]] = n
        catalog.titles[n] = title
    catalog.text = "\n".join(lines)
    return catalog


def _excerpts(hits: list[dict[str, Any]], catalog: Catalog) -> str:
    if not hits:
        return "KNOWLEDGE BASE EXCERPTS: (none matched this question)"
    blocks = ["KNOWLEDGE BASE EXCERPTS ([#number] = open the whole page with open_page)"]
    for h in hits:
        n = catalog.numbers.get(h["documentId"])
        tag = f"[#{n}]" if n else "[news, not in the catalog]"
        heading = f" › {h['heading']}" if h.get("heading") else ""
        blocks.append(f"{tag} {h['documentTitle']}{heading}\n{utf16_slice(h['text'], 0, EXCERPT_CHARS)}")
    return "\n\n".join(blocks)


async def search_knowledge(
    tenant_id: str,
    agent: dict[str, Any],
    call_id: str,
    query: str,
    lang: str,
    catalog: Catalog | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """
    The same search a Playground turn makes (run_turn: the agent's own knowledge base or the shared
    library, grouped where the pages came from a website). Returns what goes back to the model, the
    citations, and what the page shows.
    """
    catalog = catalog or Catalog()
    t0 = time.perf_counter()
    query = js_trim(query)[:300]
    language = detect_language(query) or lang
    threshold = agent["confidence_threshold"] if agent.get("confidence_threshold") is not None else 0.55
    with db.connect() as conn:
        kb_tenant = knowledge_tenant(conn, agent, tenant_id)
        routed = has_grouped_knowledge(conn, kb_tenant)
    if not query:
        hits, confidence = [], 0.0
    elif routed:
        r = await retrieve_routed(kb_tenant, query, language=language, threshold=threshold, call_id=call_id, top_k=8)
        hits, confidence = r.hits, r.confidence
    else:
        r = await retrieve_async(kb_tenant, query, top_k=8)
        hits, confidence = r.hits, r.confidence
    # One excerpt per page (the next best of a page adds little), the best MAX_EXCERPTS pages.
    seen: set[str] = set()
    hits = [h for h in hits if not (h["documentId"] in seen or seen.add(h["documentId"]))][:MAX_EXCERPTS]
    found = bool(hits) and confidence >= threshold * 0.5
    payload: dict[str, Any] = {"found": found, "excerpts": _excerpts(hits if found else [], catalog)}
    if not found:
        payload["note"] = (
            "Nothing matched well. Try other words, or open the catalog page whose title fits, before saying "
            "the information is not there. Never guess."
        )
    ms = round((time.perf_counter() - t0) * 1000)
    shown = {
        "query": query,
        "confidence": round(confidence, 3),
        "ms": ms,
        "hits": [{"title": h["documentTitle"], "heading": h.get("heading") or ""} for h in hits],
    }
    return payload, to_citations(hits) if found else [], shown


def open_page(catalog: Catalog, page: object) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """One catalog page in full: what goes back to the model, its citation, and what the page shows."""
    t0 = time.perf_counter()
    try:
        number = int(page)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        number = 0
    doc_id = catalog.documents.get(number)
    if not doc_id:
        return (
            {"error": f"No page {page!r} in the catalog. Use a number from the catalog, or search."},
            [],
            {"query": f"#{page}", "hits": [], "confidence": 0, "ms": 0, "open": True},
        )
    with db.connect() as conn:
        doc = db.fetch_one(conn, "SELECT id, title, content FROM documents WHERE id = :id", id=doc_id)
        url_row = db.fetch_one(conn, "SELECT url FROM knowledge_pages WHERE document_id = :id", id=doc_id)
        first = db.fetch_one(
            conn,
            "SELECT id, heading, text FROM chunks WHERE document_id = :id ORDER BY ordinal LIMIT 1",
            id=doc_id,
        )
    text = (doc or {}).get("content") or ""
    payload: dict[str, Any] = {
        "page": number,
        "title": (doc or {}).get("title") or "",
        "text": utf16_slice(text, 0, PAGE_CHARS),
    }
    if url_row and url_row.get("url"):
        payload["url"] = url_row["url"]
    if len(text) > PAGE_CHARS:
        payload["note"] = "The page goes on; search for the part you need."
    citations = (
        [
            {
                "chunkId": first["id"],
                "documentId": doc_id,
                "documentTitle": payload["title"],
                "heading": first["heading"],
                "snippet": utf16_slice(first["text"], 0, 200),
                "score": 1,
            }
        ]
        if first
        else []
    )
    shown = {
        "query": f"#{number}",
        "hits": [{"title": payload["title"], "heading": ""}],
        "confidence": 1,
        "ms": round((time.perf_counter() - t0) * 1000),
        "open": True,
    }
    return payload, citations, shown


# ── saving what was said ────────────────────────────────────────────


def save_exchange(
    tenant_id: str, call_id: str, heard: str, said: str, lang: str, citations: list[dict[str, Any]]
) -> None:
    """One exchange as turns, as run_turn writes them (the agent alone for its opening)."""
    heard, said = js_trim(heard), js_trim(said)
    if not heard and not said:
        return
    language = detect_language(heard or said) or lang
    stamp = now_iso()
    with db.transaction() as tx:
        row = db.fetch_one(tx, "SELECT COUNT(*) AS n FROM turns WHERE call_id = :id", id=call_id)
        ordinal = (row or {}).get("n") or 0
        if heard:
            db.execute(
                tx,
                """INSERT INTO turns (id, tenant_id, call_id, ordinal, role, text, language, confidence,
                     citations_json, timings_json, latency_ms, created_at)
                   VALUES (:id, :t, :call, :ord, 'caller', :text, :lang, NULL, '[]', '{}', NULL, :at)""",
                id=new_id("trn"),
                t=tenant_id,
                call=call_id,
                ord=ordinal,
                text=heard,
                lang=language,
                at=stamp,
            )
            ordinal += 1
        if said:
            db.execute(
                tx,
                """INSERT INTO turns (id, tenant_id, call_id, ordinal, role, text, language, confidence,
                     citations_json, timings_json, latency_ms, created_at)
                   VALUES (:id, :t, :call, :ord, 'agent', :text, :lang, NULL, :cit, :tim, NULL, :at)""",
                id=new_id("trn"),
                t=tenant_id,
                call=call_id,
                ord=ordinal,
                text=said,
                lang=language,
                cit=js_json(citations),
                tim=js_json({"engine": MODEL}),
                at=stamp,
            )
        db.execute(
            tx,
            """UPDATE calls SET turns = turns + :n, language = :lang,
                 status = CASE WHEN status = 'ringing' THEN 'active' ELSE status END,
                 answered_at = COALESCE(answered_at, :at)
               WHERE id = :id""",
            n=1 if heard else 0,
            lang=language,
            at=stamp,
            id=call_id,
        )
    publish(
        tenant_id,
        {
            "type": "turn",
            "callId": call_id,
            "utterance": heard,
            "reply": said,
            "confidence": 1 if citations else 0,
            "escalated": False,
            "latencyMs": 0,
        },
    )


# ── voice isolation on the way up ───────────────────────────────────


class Isolator:
    """Nearfield as a stream over the call's audio (16 kHz s16le in and out, 80 ms behind)."""

    def __init__(self) -> None:
        self.stream = nearfield.NearfieldStream(iso.isolation_model(), iso.isolation_post())

    def process(self, pcm: bytes) -> bytes:
        samples = np.frombuffer(pcm[: len(pcm) - len(pcm) % 2], dtype="<i2").astype(np.float32) / 32768.0
        out = self.stream.process(samples)
        return (np.clip(out, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


def isolation_ready() -> bool:
    return iso.nearfield_ready()


# ── Google's socket ─────────────────────────────────────────────────


class StsError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


async def live_connect(setup: dict[str, Any]) -> websockets.ClientConnection:
    """A Live API session that has accepted `setup` (StsError when Google refuses or does not answer)."""
    key = js_trim(env("GEMINI_API_KEY"))
    if not key:
        raise StsError("sts_not_configured")
    target = url()
    try:
        ws = await websockets.connect(
            target,
            additional_headers={"x-goog-api-key": key},
            ssl=httpx.create_ssl_context() if target.startswith("wss:") else None,
            max_size=None,
            open_timeout=CONNECT_TIMEOUT_S,
        )
    except websockets.InvalidStatus as err:
        raise StsError("sts_refused", f"HTTP {err.response.status_code}") from err
    except (OSError, TimeoutError) as err:
        raise StsError("sts_unreachable", str(err)[:200]) from err
    try:
        await ws.send(json.dumps(setup))
        first = json.loads(await asyncio.wait_for(ws.recv(), CONNECT_TIMEOUT_S))
    except websockets.ConnectionClosed as err:
        await ws.close()
        reason = err.rcvd.reason if err.rcvd else ""
        raise StsError("sts_refused", reason[:300]) from err
    except TimeoutError as err:
        await ws.close()
        raise StsError("sts_unreachable", "no answer to the setup") from err
    if "setupComplete" not in first:
        await ws.close()
        raise StsError("sts_refused", str(first)[:300])
    return ws


# ── one call ────────────────────────────────────────────────────────


class StsCall:
    """One Playground call: the browser's socket on one side, Google's on the other."""

    def __init__(
        self,
        browser: WebSocket,
        *,
        tenant_id: str,
        agent: dict[str, Any],
        call_id: str,
        voice: str,
        lang: str,
        pin_language: bool = False,
        isolation: bool = False,
    ) -> None:
        self.browser = browser
        self.tenant_id = tenant_id
        self.agent = agent
        self.call_id = call_id
        self.voice = sts_voice(voice)
        self.lang = lang
        self.pin_language = pin_language
        self.isolator: Isolator | None = Isolator() if isolation and isolation_ready() else None
        self.google: websockets.ClientConnection | None = None
        self.audio_in: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=200)
        self.heard = ""
        self.said = ""
        self.citations: list[dict[str, Any]] = []
        self.usage: dict[str, Any] = {}
        self.bytes_up = 0
        self.started = time.monotonic()
        self.error: str | None = None
        self.tool_tasks: set[asyncio.Task] = set()
        self.catalog = Catalog()

    async def tell(self, message: dict[str, Any]) -> None:
        if self.browser.application_state != WebSocketState.CONNECTED:
            return
        with contextlib.suppress(Exception):
            await self.browser.send_text(json.dumps(message, ensure_ascii=False))

    # ── Google's side ───────────────────────────────────────────────

    async def connect(self) -> None:
        try:
            kb = await asyncio.to_thread(kb_tenant_of, self.tenant_id, self.agent)
            warm_soon(kb)  # loaded while Google connects and the agent greets: the first question is not slower
            self.catalog = await asyncio.to_thread(build_catalog, kb)
        except Exception as err:  # noqa: BLE001 - without a catalog the model still has the search
            log.warning("[sts] no catalog for %s: %r", self.call_id, err)
        setup = setup_message(self.agent, self.voice, self.lang, self.pin_language, self.catalog.text)
        self.google = await live_connect(setup)

    async def from_google(self) -> None:
        assert self.google is not None
        async for raw in self.google:
            message = json.loads(raw)
            if "serverContent" in message:
                await self.on_content(message["serverContent"])
            if "toolCall" in message:
                task = asyncio.create_task(self.on_tool_call(message["toolCall"]))
                self.tool_tasks.add(task)
                task.add_done_callback(self.tool_tasks.discard)
            if "usageMetadata" in message:
                self.usage = message["usageMetadata"]
                await self.tell({"usage": self.usage})
            if "goAway" in message:
                await self.tell({"goAway": message["goAway"]})

    async def on_content(self, content: dict[str, Any]) -> None:
        if content.get("interrupted"):
            # The caller talked over the agent: what it said so far closes this exchange, so the caller's
            # new words start the next one instead of joining the old question.
            await self.finish_exchange()
            await self.tell({"interrupted": True})
        heard = (content.get("inputTranscription") or {}).get("text")
        if heard:
            self.heard += heard
            await self.tell({"heard": heard})
        said = (content.get("outputTranscription") or {}).get("text")
        if said:
            self.said += said
            await self.tell({"said": said})
        for part in (content.get("modelTurn") or {}).get("parts") or []:
            data = (part.get("inlineData") or {}).get("data")
            if data:
                await self.tell({"audio": data})
        if content.get("turnComplete"):
            await self.finish_exchange()

    async def finish_exchange(self) -> None:
        heard, said, citations = self.heard, self.said, self.citations
        self.heard, self.said, self.citations = "", "", []
        if not js_trim(heard) and not js_trim(said):
            return
        await asyncio.to_thread(save_exchange, self.tenant_id, self.call_id, heard, said, self.lang, citations)
        await self.tell({"turn": {"heard": js_trim(heard), "said": js_trim(said), "citations": citations}})

    async def on_tool_call(self, call: dict[str, Any]) -> None:
        responses = []
        for fc in call.get("functionCalls") or []:
            if fc.get("name") in (SEARCH_TOOL, OPEN_TOOL):
                args = fc.get("args") or {}
                query = str(args.get("query") or "") if fc.get("name") == SEARCH_TOOL else f"#{args.get('page')}"
                try:
                    if fc.get("name") == OPEN_TOOL:
                        payload, citations, shown = await asyncio.to_thread(open_page, self.catalog, args.get("page"))
                    else:
                        payload, citations, shown = await search_knowledge(
                            self.tenant_id, self.agent, self.call_id, query, self.lang, self.catalog
                        )
                except Exception as err:  # noqa: BLE001 - the model must always get an answer back
                    log.warning("[sts] knowledge search failed: %s", err)
                    payload, citations, shown = (
                        {"found": False, "note": "The search failed. Do not guess; offer a colleague."},
                        [],
                        {"query": query, "hits": [], "confidence": 0, "ms": 0, "failed": True},
                    )
                self.citations.extend(c for c in citations if c not in self.citations)
                log.warning(
                    "[sts] %s %s %r: %d hits, confidence %s, %s ms",
                    self.call_id,
                    "opened" if fc.get("name") == OPEN_TOOL else "searched",
                    shown["query"],
                    len(shown["hits"]),
                    shown["confidence"],
                    shown["ms"],
                )
                await self.tell({"search": shown})
            else:
                payload = {"error": f"unknown function {fc.get('name')!r}"}
            responses.append({"id": fc.get("id"), "name": fc.get("name"), "response": payload})
        if responses and self.google is not None:
            with contextlib.suppress(websockets.ConnectionClosed):
                await self.google.send(json.dumps({"toolResponse": {"functionResponses": responses}}))

    async def to_google(self) -> None:
        assert self.google is not None
        while True:
            pcm = await self.audio_in.get()
            if pcm is None:
                return
            isolator = self.isolator
            if isolator is not None:
                pcm = await asyncio.to_thread(isolator.process, pcm)
                if not pcm:
                    continue
            self.bytes_up += len(pcm)
            await self.google.send(
                json.dumps(
                    {
                        "realtimeInput": {
                            "audio": {"data": base64.b64encode(pcm).decode(), "mimeType": f"audio/pcm;rate={IN_RATE}"}
                        }
                    }
                )
            )

    # ── the browser's side ──────────────────────────────────────────

    async def from_browser(self) -> None:
        while True:
            try:
                raw = await self.browser.receive_text()
            except WebSocketDisconnect:
                return
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            if message.get("stop"):
                return
            if "isolation" in message:
                want = bool(message["isolation"]) and isolation_ready()
                if want != (self.isolator is not None):
                    self.isolator = Isolator() if want else None
                await self.tell({"isolation": self.isolator is not None})
            audio = message.get("audio")
            if isinstance(audio, str) and audio:
                try:
                    pcm = base64.b64decode(audio)
                except ValueError:
                    continue
                if self.audio_in.full():  # Google fell behind: the oldest audio goes first
                    with contextlib.suppress(asyncio.QueueEmpty):
                        self.audio_in.get_nowait()
                self.audio_in.put_nowait(pcm)

    # ── the whole call ──────────────────────────────────────────────

    async def run(self) -> None:
        try:
            await self.connect()
        except StsError as err:
            self.error = err.code
            await self.tell({"error": err.code, "detail": err.detail})
            self.close_call()
            return
        assert self.google is not None
        await self.tell(
            {
                "ready": {
                    "callId": self.call_id,
                    "model": MODEL,
                    "voice": self.voice,
                    "isolation": self.isolator is not None,
                }
            }
        )
        tasks: list[asyncio.Task] = []
        try:
            await self.google.send(json.dumps(opening_prompt(self.agent)))
            tasks = [
                asyncio.create_task(self.from_browser()),
                asyncio.create_task(self.to_google()),
                asyncio.create_task(self.from_google()),
            ]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                exc = task.exception()
                if isinstance(exc, websockets.ConnectionClosed):
                    reason = exc.rcvd.reason if exc.rcvd else ""
                    code = exc.rcvd.code if exc.rcvd else None
                    if code not in (None, 1000):
                        self.error = "sts_closed"
                    await self.tell({"closed": {"code": code, "reason": reason[:300]}})
                elif exc is not None:
                    self.error = "sts_failed"
                    log.warning("[sts] call failed: %r", exc)
                    await self.tell({"error": "sts_failed", "detail": str(exc)[:300]})
            if self.google.close_code is not None and not any(t.exception() for t in done):
                await self.tell({"closed": {"code": self.google.close_code, "reason": self.google.close_reason or ""}})
        except websockets.ConnectionClosed as err:
            self.error = "sts_closed"
            await self.tell({"closed": {"code": err.rcvd.code if err.rcvd else None, "reason": ""}})
        finally:
            for task in [*tasks, *self.tool_tasks]:
                task.cancel()
            # The bookkeeping first, with no await before it: a cancelled handler still saves and bills.
            self.save_pending()
            self.close_call()
            self.record_usage()
            with contextlib.suppress(Exception):
                await asyncio.gather(*tasks, *self.tool_tasks, return_exceptions=True)
            with contextlib.suppress(Exception):
                await self.google.close()

    def save_pending(self) -> None:
        """What was said since the last finished exchange (the caller hung up mid-answer)."""
        heard, said, citations = self.heard, self.said, self.citations
        self.heard, self.said, self.citations = "", "", []
        try:
            save_exchange(self.tenant_id, self.call_id, heard, said, self.lang, citations)
        except Exception as err:  # noqa: BLE001 - never stops the call from closing
            log.warning("[sts] last exchange of %s not saved: %r", self.call_id, err)

    def close_call(self) -> None:
        try:
            close_playground_call(self.tenant_id, self.call_id)
        except Exception as err:  # noqa: BLE001 - the call is closed later by the idle sweep
            log.warning("[sts] call %s not closed: %r", self.call_id, err)

    def record_usage(self) -> None:
        record_usage(
            UsageEntry(
                kind="sts",
                engine=USAGE_ENGINE,
                model=MODEL,
                ms=(time.monotonic() - self.started) * 1000,
                ok=self.error is None,
                audio_ms=self.bytes_up / (IN_RATE * 2) * 1000,
                tokens_in=self.usage.get("promptTokenCount"),
                tokens_out=self.usage.get("responseTokenCount"),
                cost_usd=None,  # Google's pricing page had no gemini-4-live price on 3 Dec 2026
                error=self.error,
                tenant_id=self.tenant_id,
            )
        )


# ── the pages' data ─────────────────────────────────────────────────


def playground_sts() -> dict[str, Any]:
    """The Playground's STS choice: the model, its voices, and whether it can run here."""
    return {
        "available": sts_available(),
        "models": sts_models(),
        "voices": [{k: v[k] for k in ("id", "name", "gender", "lang", "language", "persona")} for v in STS_VOICES],
        "defaultVoice": DEFAULT_VOICE,
    }


def models_sts_page() -> dict[str, Any]:
    """The Models › STS page."""
    return {
        "available": sts_available(),
        "isolation": isolation_ready(),
        "models": sts_models(),
        "voices": sts_voices(),
        "tool": {"name": SEARCH_TOOL, "description": tools()[0]["functionDeclarations"][0]["description"]},
        "tools": [{"name": d["name"], "description": d["description"]} for d in tools()[0]["functionDeclarations"]],
    }
