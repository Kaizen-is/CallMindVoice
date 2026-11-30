"""
The Audio Processing Lab behind For developers ▸ STT ("Nutqni matnga").

  GET  /audio/capabilities   which stages and models this server can really run
  POST /audio/process        multipart {file: a 16-bit WAV at its own rate, options: JSON}
                             → JSON: every profile's version (original, minimal, isolation,
                               enhance, combined) with its quality facts and clip tokens; the
                               selected profile also has per-stage results, stage clips and VAD
  GET  /audio/clip/{token}   one of those clips as a WAV (its owner only, for CLIP_TTL_S)

The page decodes MP3/M4A/OGG in the browser and uploads WAV at the file's own sample rate, so the
server sees the full band. Clips live in memory only (app/audio/store.py). Off with AUDIO_LAB=0.
A profile whose model is missing is reported as unavailable, never replaced by another method.
"""

import asyncio
import json
import logging
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from starlette.datastructures import UploadFile

from app.audio import enhancement as enh
from app.audio import isolation as iso
from app.audio import nearfield, simulation, store
from app.audio.dsp import audio_stats, to_wav
from app.audio.pipeline import MAX_LAB_SECONDS, PROFILES, PipelineOutput, ProcessingOptions, flag, run_pipeline
from app.audio.vad import VADS
from app.auth import LoggedIn
from app.env import env
from app.speech.denoise import denoise_configured
from app.speech.wav import decode_wav

log = logging.getLogger("callmind.audio.lab")

router = APIRouter()

MAX_UPLOAD_BYTES = 40 * 1024 * 1024
CHANGING_STAGES = ("highpass", "gain", "noise_suppression", "voice_isolation", "enhancement")


def _error(code: str, status: int) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status)


def _lab_enabled() -> bool:
    return env("AUDIO_LAB", "1").strip().lower() not in ("0", "false", "no", "off")


def _owner(session) -> str:  # noqa: ANN001
    return f"{session.tenant['id']}:{session.user['id']}"


@router.get("/audio/capabilities")
async def capabilities(session: LoggedIn) -> JSONResponse:
    return JSONResponse(
        {
            "enabled": _lab_enabled(),
            "profiles": list(PROFILES),
            "noiseSuppression": {"provider": "cleanvoice", "available": denoise_configured()},
            "voiceIsolation": iso.describe(),
            "enhancement": enh.describe(),
            "vad": [{"id": name, "available": v.available()} for name, v in VADS.items()],
            "live": {
                "browserIsolation": flag("VOICE_ISOLATION_BROWSER"),
                "serverVad": env("SERVER_VAD", "off"),
                "fallback": env("VOICE_ISOLATION_FALLBACK", "original"),
            },
            "sttRate": 16000,
            "maxSeconds": MAX_LAB_SECONDS,
        }
    )


def _why_unavailable(profile: str, opts: ProcessingOptions) -> str:
    """Empty when the profile can run here, else the reason (shown instead of a substitute)."""
    info = iso.describe()
    if profile in ("isolation", "combined"):
        if not info["available"]:
            return "isolation_not_installed"
        if opts.isolation_model not in info["models"]:
            return "isolation_model_not_installed"
    if profile in ("enhance", "combined") and not enh.describe()["available"]:
        return "enhancement_not_configured"
    return ""


def _changed(result: PipelineOutput) -> bool:
    """Did any stage before the STT branch change the audio?"""
    return any(s.status == "ran" for s in result.stages if s.name in CHANGING_STAGES)


def _stage_brief(result: PipelineOutput, name: str) -> dict | None:
    s = result.stage(name)
    if s is None:
        return None
    return {"status": s.status, "model": s.model, "ms": round(s.ms, 1), "error": s.error}


@router.post("/audio/process")
async def process(request: Request, session: LoggedIn) -> Response:
    if not _lab_enabled():
        return _error("lab_disabled", 404)
    try:
        form = await request.form()
    except Exception:  # noqa: BLE001
        return _error("bad_request", 400)
    file = form.get("file")
    if not isinstance(file, UploadFile):
        return _error("no_audio", 400)
    data = await file.read()
    if len(data) > MAX_UPLOAD_BYTES:
        return _error("too_large", 413)
    try:
        samples, rate = decode_wav(data)
    except ValueError as err:
        return _error(str(err), 415)
    if not rate or len(samples) / rate > MAX_LAB_SECONDS:
        return _error("too_long", 413)
    raw_opts = form.get("options")
    try:
        opts = ProcessingOptions.from_json(json.loads(raw_opts) if isinstance(raw_opts, str) and raw_opts else {})
    except ValueError:
        return _error("bad_options", 400)

    owner = _owner(session)
    original_token = store.put(owner, to_wav(samples, rate))
    versions: dict[str, dict] = {}
    selected: PipelineOutput | None = None
    clips: dict[str, dict] = {}
    started = time.perf_counter()

    # All profiles at once, each model stage once: isolation and enhancement run side by side, and
    # "combined" reuses the isolation result (a 60 s file: ~47 s one after another, ~17 s like this).
    shared: dict = {}
    runnable: list[tuple[str, dict, object]] = []
    for profile in PROFILES:
        p_opts = opts.for_profile(profile)
        why = _why_unavailable(profile, p_opts)
        if why:
            versions[profile] = {"profile": profile, "status": "unavailable", "error": why}
            continue
        stage_clips: dict[str, dict] = {}

        def keep(stage: str, audio, sample_rate: int, _clips: dict = stage_clips) -> None:  # noqa: ANN001
            token = original_token if stage == "raw" else store.put(owner, to_wav(audio, sample_rate))
            _clips[stage] = {"token": token, "sampleRate": sample_rate}

        task = run_pipeline(
            samples, rate, p_opts, keep=keep if profile == opts.profile else None, lab=True, shared=shared
        )
        runnable.append((profile, stage_clips, task))
    results = await asyncio.gather(*(task for _, _, task in runnable))

    for (profile, stage_clips, _), result in zip(runnable, results, strict=True):
        is_selected = profile == opts.profile
        changed = _changed(result)
        listen_token = original_token
        if changed and result.listen is not None:
            listen_token = store.put(owner, to_wav(result.listen, result.listen_rate))
        if "final" in stage_clips:
            stt_token = stage_clips["final"]["token"]
        elif profile == "original":
            stt_token = original_token
        else:
            stt_token = store.put(owner, to_wav(result.samples, result.sample_rate))
        gain_stage = result.stage("gain")
        listen = result.listen if result.listen is not None else result.samples
        versions[profile] = {
            "profile": profile,
            "status": "ok",
            "changed": changed,
            "listen": {"token": listen_token, **audio_stats(listen, result.listen_rate or result.sample_rate)},
            "stt": {"token": stt_token, **audio_stats(result.samples, result.sample_rate)},
            "gain": gain_stage.notes[0] if gain_stage and gain_stage.status == "ran" else None,
            "isolation": _stage_brief(result, "voice_isolation"),
            "enhancement": _stage_brief(result, "enhancement"),
            "applied": [s.name for s in result.stages if s.status == "ran" and s.name != "vad"],
            "totalMs": round(result.total_ms, 1),
        }
        if is_selected:
            selected = result
            for stage in result.stages:
                if stage.name in stage_clips:
                    stage.clip = stage_clips[stage.name]["token"]
            clips = stage_clips

    if selected is None:
        return JSONResponse({"error": versions[opts.profile]["error"], "versions": versions}, status_code=409)

    vad = selected.vad
    log.info(
        "[lab] %.1f s at %d Hz: profile=%s, all profiles %.0f ms",
        selected.input_duration_ms / 1000,
        rate,
        opts.profile,
        (time.perf_counter() - started) * 1000,
    )
    return JSONResponse(
        {
            "profile": opts.profile,
            "versions": versions,
            "original": {"token": original_token, **audio_stats(samples, rate)},
            "stages": [s.as_json() for s in selected.stages],
            "clips": clips,
            "vad": None
            if vad is None
            else {
                "engine": vad.engine,
                "scoreKind": vad.score_kind,
                "hopMs": vad.hop_ms,
                "scores": [round(x, 3) for x in vad.scores],
                "segments": [{"startMs": round(s.start_ms), "endMs": round(s.end_ms)} for s in vad.segments],
            },
            "metrics": {
                "inputDurationMs": round(selected.input_duration_ms),
                "inputSampleRate": selected.input_sample_rate,
                "outputSampleRate": selected.sample_rate,
                "outputDurationMs": round(len(selected.samples) / selected.sample_rate * 1000),
                "totalMs": round(selected.total_ms, 1),
            },
            "options": opts.as_json(),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/audio/simulate")
async def simulate(request: Request, session: LoggedIn) -> Response:
    """
    A live call over the file (app/audio/simulation.py): one stretch is the caller's first phrase,
    the rest is cut into phrases and checked as a call would check them. multipart {file: WAV at
    its own rate, options: JSON {callerFromMs?, callerToMs?, isolationModel?, isolationPost?}}.
    """
    if not _lab_enabled():
        return _error("lab_disabled", 404)
    try:
        form = await request.form()
    except Exception:  # noqa: BLE001
        return _error("bad_request", 400)
    file = form.get("file")
    if not isinstance(file, UploadFile):
        return _error("no_audio", 400)
    data = await file.read()
    if len(data) > MAX_UPLOAD_BYTES:
        return _error("too_large", 413)
    try:
        samples, rate = decode_wav(data)
    except ValueError as err:
        return _error(str(err), 415)
    if not rate or len(samples) / rate > MAX_LAB_SECONDS:
        return _error("too_long", 413)
    raw_opts = form.get("options")
    try:
        o = json.loads(raw_opts) if isinstance(raw_opts, str) and raw_opts else {}
        a, b = o.get("callerFromMs"), o.get("callerToMs")
        caller = (float(a), float(b)) if a is not None and b is not None and float(b) > float(a) else None
    except (ValueError, TypeError):
        return _error("bad_options", 400)
    model = o.get("isolationModel") if o.get("isolationModel") in nearfield.LOOKAHEAD else nearfield.DEFAULT_MODEL
    post = o.get("isolationPost") if o.get("isolationPost") in nearfield.POSTS else nearfield.DEFAULT_POST

    sim = await asyncio.to_thread(simulation.simulate, samples, rate, caller, model, post)
    owner = _owner(session)
    rate16 = simulation.RATE
    return JSONResponse(
        {
            "isolation": {"used": sim.isolation_used, "model": f"nearfield-v2.3-{model}", "post": post},
            "speakerCheck": {"used": sim.speaker_used},
            "backgroundDb": iso.background_below_db(),
            "phrases": [
                {
                    "startMs": round(p.start_ms),
                    "endMs": round(p.end_ms),
                    "outcome": p.outcome,
                    "isolation": p.isolation,
                    "speaker": p.speaker,
                    "acceptance": p.acceptance,
                    "raw": store.put(owner, to_wav(p.raw, rate16)),
                    "heard": store.put(owner, to_wav(p.heard, rate16)),
                }
                for p in sim.phrases
            ],
            "heard": {"token": store.put(owner, to_wav(sim.heard, rate16)), **audio_stats(sim.heard, rate16)},
            "totalMs": round(sim.total_ms),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/audio/clip/{token}")
async def clip(token: str, session: LoggedIn) -> Response:
    wav = store.get(_owner(session), token)
    if wav is None:
        return _error("not_found", 404)
    return Response(wav, media_type="audio/wav", headers={"Cache-Control": "private, no-store"})
