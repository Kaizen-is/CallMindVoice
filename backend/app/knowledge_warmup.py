"""
At API start every knowledge base is loaded in the background (app/rag/routing.py `warm_all`), so the
first question after a deploy or restart is answered as fast as the rest. Pages sent by the scraper
(app/routers/website_knowledge.py) and each speech-to-speech call (app/sts.py) warm their own
knowledge base again; KNOWLEDGE_WARMUP=0 turns all of it off.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI

from app.rag.routing import warm_all

_tasks: set[asyncio.Task] = set()


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    task = asyncio.create_task(asyncio.to_thread(warm_all))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    yield


startup_router = APIRouter(lifespan=_lifespan)
