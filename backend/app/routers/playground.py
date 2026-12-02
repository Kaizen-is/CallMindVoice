"""
The console Playground's voice call, served by Python — ports of
src/app/api/playground/{call,turn,end}/route.ts. Through the Next.js rewrite
they are /api/core/playground/*; the page uses them when its URL has `?py=1`.

Each call/turn answers with newline-delimited JSON (see `event_stream`):

  call  → call, reply, audio…|voice:false, done      (or call, done: no greeting)
  turn  → heard, filler?, reply, audio…, more…, final, detail, done
          (error {code: stt} when the recogniser fails; error {code: server} on a crash;
          409 duplicate_turn for a `turnId` already answered)
  listen → 200 {caller activity} (one piece of the phrase being spoken, isolated as it arrives) or 409 {error}

Voice isolation (the page's switch, form field `isolation=1`): the phrase goes through Nearfield
before STT (app/audio/pipeline.py `isolate_turn`). While the caller speaks the page streams it to
/listen; the turn then names it (`phraseSeq`, `phraseSamples`) and only its last ~50 ms are left.
Then the acceptance decision: a phrase far below the caller's level after isolation, or in another
voice than the caller's (the speaker check, learned from the call's own phrases), is nothing heard.
"""

import json
import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from starlette.datastructures import UploadFile

from app.audio import acceptance, live_isolation, speaker
from app.audio import isolation as iso
from app.auth import LoggedIn
from app.engine.conversation import run_turn
from app.jscompat import js_round, js_trim, utf16_slice
from app.playground import (
    call_lang,
    close_playground_call,
    open_playground_call,
    owned_playground_call,
    playground_agent,
    playground_opening,
    seed_opening,
    turn_detail,
)
from app.playground_voice import (
    Isolation,
    Send,
    Signal,
    SpeakAsWritten,
    SpeakOptions,
    answer_turn,
    claim_call,
    event_stream,
    filler_for,
    heard_in,
    log,
    prefetch_heard,
    release_call,
    speak,
    speaking_agent,
    stale_turn,
    stt_pick,
    voice_pick,
    warm_fillers,
)
from app.rag.text import detect_language
from app.speech.numbers import uzbek_numbers_to_digits
from app.speech.vocabulary import recognition_words
from app.speech.wav import pcm16_to_float

router = APIRouter(prefix="/playground")

# About 40 s of 16 kHz mono speech; the recorder stops itself at 30 s.
MAX_AUDIO_BYTES = 1_400_000


def _error(code: str, status: int) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status)


def _phrase(form) -> tuple[int, int] | None:  # noqa: ANN001
    """The streamed phrase a turn names (phraseSeq, phraseSamples), when it names one."""
    try:
        seq, samples = int(_string(form.get("phraseSeq"))), int(_string(form.get("phraseSamples")))
    except ValueError:
        return None
    return (seq, samples) if seq >= 0 and samples > 0 else None


def _isolation(form, call_id: str) -> Isolation | None:  # noqa: ANN001
    """The page's voice isolation switch for this phrase (None: off, or the model is not installed)."""
    if _string(form.get("isolation")) != "1" or not iso.nearfield_ready():
        return None
    return Isolation(call_id, _phrase(form))


def _turn_id(form) -> int | None:  # noqa: ANN001
    """The page's number for this turn (form field `turnId`), when it sends one."""
    try:
        turn = int(_string(form.get("turnId")))
    except ValueError:
        return None
    return turn if turn >= 0 else None


def _string(value: object) -> str:
    """`String(form.get(name) ?? '')`."""
    if value is None:
        return ""
    if isinstance(value, UploadFile):
        return "[object File]"
    return str(value)


@router.post("/call")
async def call(request: Request, session: LoggedIn) -> Response:
    """Picked up: open the call and stream its id, the agent's opening line and that line's voice."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - `request.json().catch(() => ({}))`
        body = {}
    if not isinstance(body, dict):
        body = {}
    tenant_id = session.tenant["id"]
    saved = playground_agent(tenant_id, body.get("agentId"))
    if not saved:
        return _error("no_agent", 404)

    lang = call_lang(body.get("lang"), saved)
    pick = voice_pick(saved, body.get("ttsEngine"), body.get("voice"))
    # Introduces itself by the name of the voice the caller hears (see speaking_agent).
    agent = speaking_agent(saved, pick)
    call_id = open_playground_call(tenant_id, session.user["name"], agent, lang)
    warm_fillers(agent, lang, pick)

    async def work(send: Send, signal: Signal) -> None:
        send({"t": "call", "callId": call_id})
        text = await playground_opening(agent, lang)
        if not text:
            # No greeting saved: the line is simply open for the caller to speak first.
            send({"t": "done"})
            return
        seed_opening(agent, call_id, lang, text)
        send({"t": "reply", "text": text, "lang": lang, "end": None})
        await speak(agent, text, lang, pick, send, signal)
        send({"t": "done"})

    return event_stream(work)


@router.post("/turn")
async def turn(request: Request, session: LoggedIn) -> Response:
    """
    One spoken turn in one round trip. `?prefetch=1`: the caller paused — transcribe now (202) and
    keep it for the turn that follows. Form field `legacy=1` voices the turn as before the latency
    work. The `final` event's `ms` carries the turn's marks, in ms from when the request was read.
    """
    prefetch = request.query_params.get("prefetch") == "1"
    try:
        form = await request.form()
    except Exception:  # noqa: BLE001
        return _error("bad_request", 400)
    tenant_id = session.tenant["id"]
    audio = form.get("audio")
    call_id = _string(form.get("callId"))
    # Streaming STT (Zipformer) transcribes in the browser's call while the caller speaks; the
    # phrase then arrives as text and needs no STT pass here.
    streamed = utf16_slice(js_trim(_string(form.get("text"))), 0, 2000)
    has_audio = isinstance(audio, UploadFile) and 0 < (audio.size or 0) <= MAX_AUDIO_BYTES
    if not streamed and not has_audio:
        return _error("bad_audio", 400)
    owned = owned_playground_call(tenant_id, call_id)
    if not owned or owned["ended_at"]:
        return _error("ended", 410)
    saved = playground_agent(tenant_id, owned["agent_id"])
    if not saved:
        return _error("no_agent", 404)

    lang = call_lang(form.get("lang"), saved)
    fast = _string(form.get("legacy")) != "1"
    stt = stt_pick(form.get("sttEngine"))
    turn_id = _turn_id(form)
    wav = await audio.read() if has_audio else b""  # type: ignore[union-attr]
    # The switch on: the words come from the isolated audio, never from the raw microphone's stream.
    isolation = _isolation(form, call_id) if has_audio else None
    if isolation is not None:
        streamed = ""
    if prefetch:
        if not has_audio:
            return _error("bad_audio", 400)
        prefetch_heard(call_id, wav, lang, stt, recognition_words(tenant_id, saved), isolation, turn_id)
        return Response(status_code=202)
    # The same turn twice (or an older one) is never answered again.
    if stale_turn(call_id, turn_id):
        return _error("duplicate_turn", 409)
    pick = voice_pick(saved, form.get("ttsEngine"), form.get("voice"))
    agent = speaking_agent(saved, pick)
    if not claim_call(call_id):
        return _error("busy_call", 409)
    answer_turn(call_id, turn_id)

    async def work(send: Send, signal: Signal) -> None:
        # The lock guards the transcript, not the voice: released once the turn is written down,
        # so talking over the reply is never refused.
        stt_ms = 0
        result: dict[str, Any] | None = None
        voice: SpeakAsWritten | None = None
        started = time.perf_counter()
        marks: dict[str, int] = {}

        def mark(key: str) -> None:
            if key not in marks:
                marks[key] = js_round((time.perf_counter() - started) * 1000)

        try:
            try:
                words = recognition_words(tenant_id, saved)
                heard = (
                    {"text": uzbek_numbers_to_digits(streamed), "engine": "local", "language": lang}
                    if streamed
                    else await heard_in(call_id, wav, lang, stt, words, isolation, turn_id)
                )
            except Exception as err:  # noqa: BLE001
                # The recogniser failed (down, unreachable, bad key): say so plainly, so the page
                # can tell the caller which part broke.
                log.warning("[playground] stt failed: %s", err)
                send({"t": "error", "code": "stt"})
                return
            stt_ms = js_round((time.perf_counter() - started) * 1000)
            send({"t": "heard", "text": heard["text"]})
            if heard["text"]:
                filler = filler_for(agent, call_id, heard["text"], pick)
                if filler:
                    send({"t": "filler", **filler})
                speaker = SpeakAsWritten(
                    agent,
                    detect_language(heard["text"]),
                    pick,
                    send,
                    signal,
                    SpeakOptions(
                        fast=fast,
                        on_first_segment=lambda: mark("firstSegment"),
                        on_first_audio=lambda: mark("firstAudio"),
                    ),
                )
                voice = speaker

                def on_delta(delta: str) -> None:
                    mark("llmFirst")
                    speaker.push(delta)

                result = await run_turn(
                    tenant_id=tenant_id,
                    call_id=call_id,
                    agent=agent,
                    utterance=heard["text"],
                    stt_ms=stt_ms,
                    stream_llm=fast,
                    on_delta=on_delta,
                )
        finally:
            release_call(call_id)
        if not result or not voice:
            if voice:
                await voice.finish("")
            send({"t": "done"})
            return

        await voice.finish(result["reply"])
        send(
            {
                "t": "final",
                "text": result["reply"],
                "end": None,
                "ms": {
                    "stt": stt_ms,
                    "retrieval": result["timings"]["retrievalMs"],
                    "llm": result["timings"]["llmMs"],
                    **marks,
                    "fast": 1 if fast else 0,
                },
            }
        )
        send({"t": "detail", "detail": turn_detail(result)})
        send({"t": "done"})

    return event_stream(work)


# A piece of a phrase streamed while the caller speaks: a quarter second of 16 kHz PCM is 8 KB.
MAX_PIECE_BYTES = 64_000


@router.post("/listen")
async def listen(request: Request, session: LoggedIn) -> Response:
    """
    The caller is speaking with voice isolation on: one piece of their phrase (16 kHz mono 16-bit
    PCM), isolated as it arrives so the turn does not wait for it (app/audio/live_isolation.py).
    `seq` numbers the phrase in the call, `offset` is the samples sent before this piece (0 starts
    the phrase); `turnId` and `chunk` (the page's turn and this piece's number) come back as sent.

    200 with the caller's activity so far (`live_isolation.CallerActivity`), which the page's end
    of turn follows: `speech`, `lastSpeechEndMs`, `processedMs` and the piece's `startMs`/`endMs`
    are audio ms in the phrase; `status` is ok, or vad_unavailable / vad_failed (no activity: the
    page falls back to its own VAD). Otherwise 409 with why, and the turn uses its uploaded WAV.
    """
    try:
        form = await request.form()
        seq, offset = int(_string(form.get("seq"))), int(_string(form.get("offset")))
        turn_id = int(_string(form.get("turnId")) or -1)
        chunk = int(_string(form.get("chunk")) or -1)
    except Exception:  # noqa: BLE001
        return _error("bad_request", 400)
    audio = form.get("audio")
    call_id = _string(form.get("callId"))
    if not isinstance(audio, UploadFile) or not 0 < (audio.size or 0) <= MAX_PIECE_BYTES or seq < 0 or offset < 0:
        return _error("bad_audio", 400)
    tenant_id = session.tenant["id"]
    if offset == 0:  # the phrase starts: the call is checked once, later pieces must match it
        owned = owned_playground_call(tenant_id, call_id)
        if not owned or owned["ended_at"]:
            return _error("ended", 410)
    pcm = await audio.read()
    problem = await live_isolation.feed(call_id, tenant_id, seq, offset, pcm16_to_float(pcm[: len(pcm) - len(pcm) % 2]))
    ids = {"callId": call_id, "turnId": turn_id, "seq": seq, "chunk": chunk}
    if problem is not None:
        return JSONResponse({"error": problem, **ids}, status_code=409)
    return JSONResponse({**ids, **(live_isolation.report(call_id, seq) or {"status": "unknown_phrase"})})


@router.post("/end")
async def end(request: Request, session: LoggedIn) -> Response:
    """Hang up: end and bill the call once. The body is parsed by hand, as the unload beacon may garble it."""
    call_id = ""
    try:
        body = json.loads(await request.body())
        call_id = body["callId"] if isinstance(body, dict) and isinstance(body.get("callId"), str) else ""
    except Exception:  # noqa: BLE001 - an empty or garbled beacon: nothing to end
        pass
    if call_id:
        close_playground_call(session.tenant["id"], call_id)
        # What isolation and the speaker check learned about the caller lives for this call only.
        iso.forget(call_id)
        live_isolation.forget(call_id)
        speaker.forget(call_id)
        acceptance.forget(call_id)
    return Response(status_code=204)
