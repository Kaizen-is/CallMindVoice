"""
Speech to speech (app/sts.py): the Playground's live call with gemini-4-live, and the Models › STS
page's data. Through the Next.js rewrite the socket is /api/playground/sts (Next.js forwards the
WebSocket upgrade); the login cookie travels with it like with any other request.
"""

import asyncio
import contextlib
import json

from fastapi import APIRouter, WebSocket
from fastapi.responses import JSONResponse, Response
from starlette.websockets import WebSocketDisconnect

from app.auth import LoggedIn, current_session
from app.playground import call_lang, open_playground_call, playground_agent
from app.speech.sts_voices import STS_VOICES
from app.sts import START_TIMEOUT_S, StsCall, StsError, models_sts_page, sts_available
from app.sts_samples import made, sample, sample_dir, sample_text

router = APIRouter()


async def _refuse(ws: WebSocket, code: str) -> None:
    await ws.send_text(json.dumps({"error": code}))
    await ws.close(code=4400 if code != "unauthorized" else 4401)


@router.websocket("/playground/sts")
async def sts_socket(ws: WebSocket) -> None:
    session = current_session(ws)
    await ws.accept()
    if session is None:
        await _refuse(ws, "unauthorized")
        return
    if not sts_available():
        await _refuse(ws, "sts_not_configured")
        return
    try:
        first = json.loads(await asyncio.wait_for(ws.receive_text(), START_TIMEOUT_S))
    except (TimeoutError, ValueError, WebSocketDisconnect):
        await _refuse(ws, "bad_start")
        return
    start = first.get("start") if isinstance(first, dict) else None
    if not isinstance(start, dict):
        await _refuse(ws, "bad_start")
        return
    tenant_id = session.tenant["id"]
    agent = playground_agent(tenant_id, start.get("agentId"))
    if agent is None:
        await _refuse(ws, "agent_not_found")
        return
    lang = call_lang(start.get("language"), agent)
    call_id = open_playground_call(tenant_id, session.user["name"], agent, lang)
    await StsCall(
        ws,
        tenant_id=tenant_id,
        agent=agent,
        call_id=call_id,
        voice=str(start.get("voice") or ""),
        lang=lang,
        pin_language=bool(start.get("pinLanguage")),
        isolation=bool(start.get("isolation")),
    ).run()
    if ws.client_state.name == "CONNECTED":
        with contextlib.suppress(Exception):  # the page may have left already
            await ws.close()


@router.get("/views/models/sts")
async def models_sts(session: LoggedIn) -> dict:  # noqa: ARG001 - a login is all it needs
    page = models_sts_page()
    for v in page["voices"]:
        v["sample"] = sample_text(v["id"])
        v["sampleReady"] = made(v["id"]) is not None
    return page


@router.get("/playground/sts/sample")
async def sts_sample(session: LoggedIn, voice: str) -> Response:
    """A voice's spoken sample (app/sts_samples.py): made by gemini-4-live the first time, then kept."""
    if voice not in {v["id"] for v in STS_VOICES}:
        return JSONResponse({"error": "unknown_voice"}, status_code=404)
    if not sts_available() and not (sample_dir() / f"{voice}.wav").exists():
        return JSONResponse({"error": "sts_not_configured"}, status_code=409)
    try:
        wav = await sample(voice, session.tenant["id"])
    except StsError as err:
        return JSONResponse({"error": err.code, "detail": err.detail}, status_code=502)
    return Response(wav, media_type="audio/wav", headers={"Cache-Control": "private, max-age=86400"})
