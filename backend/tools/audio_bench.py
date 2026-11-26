"""
CPU and memory of the live audio stages with 1, 2 and 3 calls at once: Nearfield voice isolation,
the speaker check and Silero VAD, as the API process runs them (threads, one shared model each).

    cd backend && .venv/Scripts/python tools/audio_bench.py            # Windows
    cd backend && .venv/bin/python tools/audio_bench.py --json out.json  # Linux server

Two measurements per number of calls:
  turns   each call processes a turn the way a browser turn is processed today (the whole phrase
          at its end: isolation from the call's learned state, then the speaker check), 8 turns
          per call, all calls at the same time (worst case: everyone finishes a phrase together)
  stream  each call feeds Nearfield 20 ms chunks at real-time pace for 20 s (what a streaming
          transport would do); a chunk is late when the call falls behind real time

Needs onnxruntime and sherpa-onnx (`pip install -e ".[vad,zipformer]"`) and the models in models/.
Uses benchmarks/stt-uz (real speech); writes nothing else. No GPU is used.
"""

import argparse
import json
import os
import platform
import sys
import threading
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.audio import isolation, nearfield, speaker  # noqa: E402
from app.audio.dsp import to_wav  # noqa: E402
from app.audio.vad import VADS  # noqa: E402
from app.config import REPO_ROOT  # noqa: E402
from app.speech.wav import decode_wav  # noqa: E402

RATE = 16000


# ── process memory without extra packages ───────────────────────────


def memory_mb() -> tuple[float, float]:
    """(resident now, peak resident) of this process, in MB."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        c = Counters()
        c.cb = ctypes.sizeof(c)
        kernel32, psapi = ctypes.WinDLL("kernel32"), ctypes.WinDLL("psapi")
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
        psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(c), c.cb)
        return c.WorkingSetSize / 2**20, c.PeakWorkingSetSize / 2**20
    now = peak = 0.0
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            now = int(line.split()[1]) / 1024
        elif line.startswith("VmHWM:"):
            peak = int(line.split()[1]) / 1024
    return now, peak


def cpu_name() -> str:
    if sys.platform == "win32":
        import subprocess

        try:
            out = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "(Get-CimInstance Win32_Processor | Select-Object -First 1).Name",
                ],
                capture_output=True,
                text=True,
                timeout=20,
            )
            return out.stdout.strip() or platform.processor()
        except Exception:  # noqa: BLE001
            return platform.processor()
    for line in Path("/proc/cpuinfo").read_text().splitlines():
        if line.startswith("model name"):
            return line.split(":", 1)[1].strip()
    return platform.processor()


# ── the work ────────────────────────────────────────────────────────


def speech() -> list[np.ndarray]:
    clips = []
    for i in range(1, 11):
        x, rate = decode_wav((REPO_ROOT / "benchmarks" / "stt-uz" / f"{i:02d}.wav").read_bytes())
        assert rate == RATE
        clips.append(x.astype(np.float32))
    return clips


def pct(values: list[float], q: float) -> float:
    return float(np.percentile(values, q)) if values else 0.0


def run_turns(n_calls: int, clips: list[np.ndarray], model: str, turns: int = 8) -> dict:
    latencies: list[float] = []
    audio_s: list[float] = []
    lock = threading.Lock()
    start_gate = threading.Barrier(n_calls)

    def call(k: int) -> None:
        cid = f"bench-{n_calls}-{k}-{time.time_ns()}"
        start_gate.wait()
        for t in range(turns):
            x = clips[(k * 3 + t) % len(clips)]
            began = time.perf_counter()
            out, _ = isolation.isolate_sync(x, RATE, model, nearfield.DEFAULT_POST, call_id=cid)
            speaker.check(cid, to_wav(out, RATE))
            took = time.perf_counter() - began
            with lock:
                latencies.append(took * 1000)
                audio_s.append(len(x) / RATE)
        isolation.forget(cid)
        speaker.forget(cid)

    cpu0, wall0 = time.process_time(), time.perf_counter()
    threads = [threading.Thread(target=call, args=(k,)) for k in range(n_calls)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    cpu, wall = time.process_time() - cpu0, time.perf_counter() - wall0
    rtf = [lat / 1000 / s for lat, s in zip(latencies, audio_s, strict=True)]
    return {
        "calls": n_calls,
        "turns": len(latencies),
        "turn_audio_s_median": round(float(np.median(audio_s)), 2),
        "latency_ms_p50": round(pct(latencies, 50)),
        "latency_ms_p95": round(pct(latencies, 95)),
        "latency_ms_max": round(max(latencies)),
        "rtf_p50": round(pct(rtf, 50), 3),
        "rtf_p95": round(pct(rtf, 95), 3),
        "cpu_cores_busy": round(cpu / wall, 2),
        "wall_s": round(wall, 1),
    }


def run_stream(n_calls: int, clips: list[np.ndarray], model: str, seconds: float = 20.0) -> dict:
    chunk = RATE // 50  # 20 ms
    per_chunk: list[float] = []
    late = [0]
    total = [0]
    lock = threading.Lock()
    start_gate = threading.Barrier(n_calls)

    def session(k: int) -> None:
        s = nearfield.NearfieldStream(model, nearfield.DEFAULT_POST)
        audio = np.concatenate([clips[(k + i) % len(clips)] for i in range(4)])
        audio = np.resize(audio, int(seconds * RATE))
        start_gate.wait()
        t0 = time.perf_counter()
        times, behind = [], 0
        for i in range(0, len(audio) - chunk + 1, chunk):
            due = t0 + (i + chunk) / RATE  # the chunk is complete at this moment in a live call
            wait = due - time.perf_counter()
            if wait > 0:
                time.sleep(wait)
            began = time.perf_counter()
            s.process(audio[i : i + chunk])
            done = time.perf_counter()
            times.append((done - began) * 1000)
            if done - due > chunk / RATE:  # more than one chunk behind real time
                behind += 1
        with lock:
            per_chunk.extend(times)
            late[0] += behind
            total[0] += len(times)

    cpu0, wall0 = time.process_time(), time.perf_counter()
    threads = [threading.Thread(target=session, args=(k,)) for k in range(n_calls)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    cpu, wall = time.process_time() - cpu0, time.perf_counter() - wall0
    return {
        "calls": n_calls,
        "chunk_ms_p50": round(pct(per_chunk, 50), 2),
        "chunk_ms_p99": round(pct(per_chunk, 99), 2),
        "chunk_ms_max": round(max(per_chunk), 2),
        "late_chunks": late[0],
        "chunks": total[0],
        "cpu_cores_busy": round(cpu / wall, 2),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", help="also write the results here")
    ap.add_argument("--model", default=nearfield.DEFAULT_MODEL, choices=sorted(nearfield.LOOKAHEAD))
    ap.add_argument("--calls", default="1,2,3")
    args = ap.parse_args()
    os.environ.setdefault("SPEAKER_CHECK", "browser")

    result: dict = {
        "cpu": cpu_name(),
        "logical_cpus": os.cpu_count(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "model": f"nearfield-v2.3-{args.model}",
        "post": nearfield.DEFAULT_POST,
    }
    result["rss_mb_start"] = round(memory_mb()[0])
    assert nearfield.available(args.model), "Nearfield model missing (models/nearfield)"
    assert speaker.available(), "speaker model or sherpa-onnx missing"
    silero = VADS["silero"].available()
    clips = speech()
    # Load everything once (the first call of each model pays it), then measure.
    isolation.isolate_sync(clips[0], RATE, args.model, nearfield.DEFAULT_POST)
    speaker.embed(clips[0][: RATE * 2])
    result["silero"] = silero
    result["rss_mb_models_loaded"] = round(memory_mb()[0])
    disk = {
        "nearfield": (REPO_ROOT / "models" / "nearfield" / nearfield.MODEL_FILES[args.model]).stat().st_size,
        "titanet": (REPO_ROOT / "models" / "speaker" / "nemo_en_titanet_small.onnx").stat().st_size,
        "silero": (REPO_ROOT / "models" / "silero-vad" / "silero_vad.onnx").stat().st_size,
    }
    result["model_disk_mb"] = {k: round(v / 2**20, 1) for k, v in disk.items()}

    calls = [int(c) for c in args.calls.split(",")]
    result["turns"], result["stream"] = [], []
    for n in calls:
        before = memory_mb()[0]
        r = run_turns(n, clips, args.model)
        r["rss_mb_after"] = round(memory_mb()[0])
        r["rss_mb_delta"] = round(memory_mb()[0] - before, 1)
        result["turns"].append(r)
        print("turns ", r, flush=True)
    for n in calls:
        r = run_stream(n, clips, args.model)
        result["stream"].append(r)
        print("stream", r, flush=True)
    result["rss_mb_peak"] = round(memory_mb()[1])
    print(json.dumps(result, indent=1))
    if args.json:
        Path(args.json).write_text(json.dumps(result, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
