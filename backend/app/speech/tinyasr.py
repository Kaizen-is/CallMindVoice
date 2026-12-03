"""
tinyasr — the Uzbek speech model from github.com/dkaraush/tinyasr (a Zipformer2 transducer, 64M parameters, trained
with kotib.ai), in the app. Measured on 2 Dec 2026 against the current Gemini path on the same 65 phrases of the
AishaSTT recordings: 9.5% of words wrong vs 23.6%, the text of a phrase in 0.6 s vs 3.2 s (NewZip/benchmark).

It runs in a Node process (`tinyasr_worker.mjs`, the library's WebAssembly build with threads), started on first use
and spoken to over stdin / stdout: no native library, no port, no download at run time. Two of them, so a phrase pass
never waits behind live words: one for passes, one for live sessions.

Two ways in:
  `transcribe_pcm` / `transcribe_wav`   one finished phrase, one full pass (greedy): the engine `tinyasr`
  `TinyasrLive`                         words while the caller speaks (/speech/live, engine `tinyasr_live`); its
                                        finish() answers with the phrase pass, started at a 0.4 s pause, so the
                                        LLM gets the full pass, not the live draft

The model writes Uzbek Latin with one letter where the spelling has two (ç ş ö ğ); `standard` puts back ch sh oʻ gʻ.

Files: models/tinyasr/ (or TINYASR_DIR): see its README (GPL-3.0). Env: TINYASR_NODE (default `node` on PATH),
TINYASR_THREADS (passes, default 4), TINYASR_LIVE_THREADS (live words, default 2).
"""

import asyncio
import base64
import contextlib
import itertools
import json
import logging
import math
import shutil
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import numpy as np
import regex as re
from fastapi import APIRouter, FastAPI

from app.config import REPO_ROOT
from app.env import env
from app.speech.wav import wav_to_pcm16k

log = logging.getLogger("callmind.tinyasr")

MODEL = "tinyasr-uz"
LANGS = "uz-Latn"
WORKER = Path(__file__).with_name("tinyasr_worker.mjs")
START_TIMEOUT_S = 60.0
REQUEST_TIMEOUT_S = 60.0

_STANDARD = {"ç": "ch", "Ç": "Ch", "ş": "sh", "Ş": "Sh", "ö": "oʻ", "Ö": "Oʻ", "ğ": "gʻ", "Ğ": "Gʻ"}
_ONE_LETTER = re.compile("[çÇşŞöÖğĞ]")


def standard(text: str) -> str:
    """Uzbek Latin as it is written: the model's ç ş ö ğ back to ch sh oʻ gʻ."""
    return _ONE_LETTER.sub(lambda m: _STANDARD[m.group(0)], text)


def words_text(words: list[dict]) -> str:
    """The words as one line (a word marked `join` follows the previous without a space), spelled as written."""
    out = ""
    for w in words:
        t = str(w.get("text") or "")
        if not t:
            continue
        out += t if (not out or w.get("join")) else " " + t
    return standard(out.strip())


def model_dir() -> Path:
    override = env("TINYASR_DIR")
    return Path(override).resolve() if override else REPO_ROOT / "models" / "tinyasr"


def node_binary() -> str | None:
    return env("TINYASR_NODE") or shutil.which("node")


_failed: dict[str, str] = {}


def tinyasr_available() -> bool:
    """Whether the files and Node are here (and the worker has not failed to start); cheap."""
    if _failed:
        return False
    d = model_dir()
    has = lambda *names: any((d / n).exists() for n in names)  # noqa: E731
    return bool(
        has("tinyasr.wasm", "tinyasr-mt.wasm")
        and has("uz.tzf.gz", "uz.tzf")
        and has("silero_vad.onnx.gz", "silero_vad.onnx")
        and node_binary()
    )


class TinyasrError(Exception):
    pass


def _threads(name: str, default: int) -> int:
    try:
        return max(1, int(env(name) or default))
    except ValueError:
        return default


class _Worker:
    """One Node worker process: requests go in one per line, answers come back by id."""

    def __init__(self, name: str, threads: int) -> None:
        self.name = name
        self.threads = threads
        self.proc: asyncio.subprocess.Process | None = None
        self.reader: asyncio.Task | None = None
        self.pending: dict[int, asyncio.Future] = {}
        self.ids = itertools.count(1)
        self.starting: asyncio.Lock | None = None
        self.write_lock: asyncio.Lock | None = None

    async def _start(self) -> None:
        node = node_binary()
        if not node:
            raise TinyasrError("node_not_found")
        proc = await asyncio.create_subprocess_exec(
            node,
            str(WORKER),
            str(model_dir()),
            str(self.threads),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=16 * 1024 * 1024,  # one answer line can hold a long phrase's words
        )
        assert proc.stdout is not None
        try:
            line = await asyncio.wait_for(proc.stdout.readline(), START_TIMEOUT_S)
            first = json.loads(line.decode("utf-8")) if line else {}
        except Exception as err:  # noqa: BLE001
            proc.kill()
            raise TinyasrError(f"worker did not start: {err}") from err
        if not first.get("ready"):
            err = await proc.stderr.read() if proc.stderr else b""
            proc.kill()
            reason = first.get("error") or err.decode("utf-8", "replace")[-300:] or "no answer"
            _failed[self.name] = reason
            raise TinyasrError(f"worker failed: {reason}")
        log.info(
            "[tinyasr] %s worker up: %s threads, model loaded in %s ms",
            self.name,
            first.get("threads"),
            first.get("load_ms"),
        )
        self.proc = proc
        self.reader = asyncio.get_running_loop().create_task(self._read(proc))

    async def _read(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        try:
            while line := await proc.stdout.readline():
                try:
                    msg = json.loads(line.decode("utf-8"))
                except ValueError:
                    continue
                fut = self.pending.pop(msg.get("id"), None)
                if fut is not None and not fut.done():
                    fut.set_result(msg)
        finally:
            self.proc = None
            for fut in self.pending.values():
                if not fut.done():
                    fut.set_exception(TinyasrError("worker stopped"))
            self.pending.clear()

    async def request(self, op: str, **fields: object) -> dict:
        if self.starting is None:
            self.starting, self.write_lock = asyncio.Lock(), asyncio.Lock()
        async with self.starting:
            if self.proc is None or self.proc.returncode is not None:
                await self._start()
        proc = self.proc
        assert proc is not None and proc.stdin is not None and self.write_lock is not None
        rid = next(self.ids)
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self.pending[rid] = fut
        line = json.dumps({"id": rid, "op": op, **fields}) + "\n"
        async with self.write_lock:
            proc.stdin.write(line.encode("utf-8"))
            await proc.stdin.drain()
        msg = await asyncio.wait_for(fut, REQUEST_TIMEOUT_S)
        if not msg.get("ok"):
            raise TinyasrError(str(msg.get("error") or "failed"))
        return msg

    async def close(self) -> None:
        proc, self.proc = self.proc, None
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(Exception):
                assert proc.stdin is not None
                proc.stdin.close()
                await asyncio.wait_for(proc.wait(), 3)
            if proc.returncode is None:
                proc.kill()


_workers: dict[str, _Worker] = {}


def _worker(name: str) -> _Worker:
    w = _workers.get(name)
    if w is None:
        w = _workers[name] = (
            _Worker("pass", _threads("TINYASR_THREADS", 4))
            if name == "pass"
            else _Worker("live", _threads("TINYASR_LIVE_THREADS", 2))
        )
    return w


async def shutdown() -> None:
    for w in list(_workers.values()):
        await w.close()
    _workers.clear()


async def warm() -> None:
    """Start both workers (model loaded, code compiled) so the first phrase does not wait ~1-2 s for them."""
    if not tinyasr_available():
        return
    try:
        await transcribe_pcm(b"\x00\x00" * 16000)  # one second of quiet through a pass
        await _worker("live").request("close", sid="warm-up")
    except Exception as err:  # noqa: BLE001 - the first real phrase tries again
        log.warning("[tinyasr] warm-up failed: %s", err)


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    task = asyncio.get_running_loop().create_task(warm()) if env("TINYASR_WARM", "1") != "0" else None
    try:
        yield
    finally:
        if task is not None and not task.done():
            task.cancel()
        await shutdown()


# Mounted in app/main.py like the benchmark's: no routes, only the start (workers warmed in the background, when
# the files are here; TINYASR_WARM=0 skips it) and the stop. Tests start apps without it.
startup_router = APIRouter(lifespan=_lifespan)


def _b64(pcm16: bytes) -> str:
    return base64.b64encode(pcm16[: len(pcm16) - len(pcm16) % 2]).decode("ascii")


async def transcribe_pcm(pcm16: bytes, beam: int = 1) -> str:
    """One finished phrase (16 kHz mono 16-bit PCM) → its words, one full pass (greedy unless `beam`)."""
    if len(pcm16) < 2:
        return ""
    msg = await _worker("pass").request("pass", pcm=_b64(pcm16), langs=LANGS, beam=beam)
    return words_text(msg.get("words") or [])


async def transcribe_wav(audio: bytes, beam: int = 1) -> str:
    return await transcribe_pcm(wav_to_pcm16k(audio), beam)


# ── live words, with the phrase pass for the final text ─────────────

FRAME = 320  # 20 ms at 16 kHz
EARLY_PAUSE_MS = 400  # a pause this long starts the phrase pass ahead of finish()
MIN_SPEECH_MS = 300


class TinyasrLive:
    """
    One browser session's live words (the /speech/live protocol: feed, finish, reset, close). feed() streams the
    piece into a live session and answers with the words so far; at a 0.4 s pause the phrase pass of the audio so
    far starts, and finish() answers with it when no speech came after (else with a fresh pass).
    """

    def __init__(self, language: str = "uz") -> None:
        self.language = language
        self.sid = uuid.uuid4().hex
        self.open = False
        self.audio = bytearray()
        self.frames_db: list[float] = []  # loudness of each 20 ms frame of the phrase
        self.quiet_ms = 0
        self.speech_ms = 0
        self.early: tuple[int, asyncio.Task] | None = None  # (audio bytes it covers, its pass)
        self.fixed: list[dict] = []
        self.partial: list[dict] = []
        self.last_used = time.monotonic()

    def _text(self) -> str:
        return words_text(self.fixed + self.partial)

    def _listen(self, pcm16: bytes) -> None:
        """Speech or pause, by loudness over the phrase's own quiet floor (see the threshold below)."""
        x = np.frombuffer(pcm16[: len(pcm16) - len(pcm16) % 2], dtype="<i2").astype(np.float32) / 32768
        new = [
            10 * math.log10(float(np.mean(x[i : i + FRAME] ** 2)) + 1e-12) for i in range(0, len(x) - FRAME + 1, FRAME)
        ]
        if not new:
            return
        self.frames_db.extend(new)
        floor = float(np.percentile(self.frames_db[-150:], 10))  # the last 3 s
        # 12 dB over the room's quiet, at least -50 dBFS; and anything over -35 dBFS is speech (a voice at the
        # microphone is about -24 dBFS), or a phrase that starts without quiet would take its own voice for the floor
        threshold = min(max(floor + 12, -50.0), -35.0)
        for db in new:
            if db > threshold:
                self.quiet_ms = 0
                self.speech_ms += 20
            else:
                self.quiet_ms += 20

    def _start_early(self) -> None:
        """Once per pause: more quiet after it adds no words (and a cancelled pass still runs in the worker)."""
        if self.early is not None:
            return
        task = asyncio.get_running_loop().create_task(transcribe_pcm(bytes(self.audio)))
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
        self.early = (len(self.audio), task)

    async def feed(self, pcm16: bytes) -> str:
        self.last_used = time.monotonic()
        if not pcm16:
            return self._text()
        if not self.open:
            await _worker("live").request("open", sid=self.sid, langs=LANGS)
            self.open = True
        self.audio += pcm16
        speech_before = self.speech_ms
        self._listen(pcm16)
        if self.early is not None and self.speech_ms > speech_before:
            self.early[1].cancel()  # the caller went on: that pass is of an unfinished phrase
            self.early = None
        msg = await _worker("live").request("push", sid=self.sid, pcm=_b64(pcm16))
        self._take(msg.get("events") or [])
        if self.quiet_ms >= EARLY_PAUSE_MS and self.speech_ms >= MIN_SPEECH_MS:
            self._start_early()
        return self._text()

    def _take(self, events: list[dict]) -> None:
        for e in events:
            if e.get("type") == "commit":
                self.fixed.extend(e.get("words") or [])
                self.partial = []
            elif e.get("type") == "partial":
                self.partial = list(e.get("open") or []) + list(e.get("tail") or [])

    async def finish(self, pcm16: bytes = b"") -> str:
        """The phrase is over: its words from the full pass (started at the pause when it held)."""
        self.last_used = time.monotonic()
        if pcm16:
            self.audio += pcm16
            speech_before = self.speech_ms
            self._listen(pcm16)
            if self.early is not None and self.speech_ms > speech_before:
                self.early[1].cancel()
                self.early = None
        heard = ""
        try:
            if self.early is not None and not self.early[1].cancelled():
                try:
                    heard = await self.early[1]
                except Exception:  # noqa: BLE001 - a fresh pass below
                    heard = ""
            if not heard and self.audio:
                heard = await transcribe_pcm(bytes(self.audio))
        finally:
            await self._end_session()
        return heard

    async def _end_session(self) -> None:
        if self.open:
            with contextlib.suppress(Exception):
                await _worker("live").request("close", sid=self.sid)
        self.open = False
        if self.early is not None:
            self.early[1].cancel()
        self.early = None
        self.audio = bytearray()
        self.frames_db = []
        self.quiet_ms = self.speech_ms = 0
        self.fixed, self.partial = [], []

    async def reset(self) -> None:
        """Forget what was heard (the agent's turn, a new phrase)."""
        self.last_used = time.monotonic()
        await self._end_session()

    async def close(self) -> None:
        await self._end_session()
