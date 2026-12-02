"""
End of the caller's turn, replayed: when does the Playground stop listening, with colleagues talking
around the caller? Real models (Nearfield, Silero) on real people: Uzbek from benchmarks/stt-uz (10
speakers) and, with --ru, Russian from PolyAI MInDS-14 ru-RU (phone recordings, CC-BY-4.0; see
--help). Mixed calls: an Uzbek caller with Russian colleagues and the other way round.

Each scenario is the call's second phrase (the first, the caller alone, primes the call as a real
call does). It is replayed three ways over the same audio:

  before      the rule in production: the raw microphone's loudness ends the turn (1.1 s of quiet),
              an STT prefetch at every 350 ms pause
  switch off  the same loudness rule, prefetches capped (src/lib/voice/endpointer.ts mic mode)
  switch on   the server's caller activity ends the turn (caller mode), its answers arriving over
              a network profile: lan, slow (100 ms each way, jitter), stall (no answers for 2.5 s),
              dead (no answers after the first two: the browser's fallback)

The browser part is the real endpointer module, run by Node (tools/endpoint_driver.mjs); the
listening phase before it (when a turn starts) is the voice hook's unchanged rule, ported here. The
server part is app/audio/live_isolation.py, piece by piece, timed.

Measured per turn: the caller's last word -> the turn handed over, and -> the transcript ready
(STT time: Kotib's median in production, 187 ms); false early endings (the turn ended before the
caller's last word); caller speech missed (not in the audio sent); STT requests; processing per
piece and how far the answers lag the audio. What it cannot show: the browser's echo cancellation,
noise suppression and gain control, real rooms and microphones.

    cd backend && python tools/endpoint_replay.py --ru /path/to/minds14-ru-16k   # summary
    cd backend && python tools/endpoint_replay.py --quick                         # Uzbek only, LAN
"""

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["SPEAKER_MODEL"] = "off"
os.environ.pop("SILERO_VAD_MODEL", None)
os.environ.pop("SERVER_VAD", None)

from app.audio import isolation as iso  # noqa: E402
from app.audio import live_isolation as live  # noqa: E402
from app.audio.vad import SileroStream, SileroVad, VadSettings, silero_session  # noqa: E402
from app.config import REPO_ROOT  # noqa: E402
from app.speech.wav import decode_wav  # noqa: E402

R = 16000
PIECE = R // 4
VOICE_RMS = 0.06  # a voice at the microphone (raw level), as in tools/acceptance_replay.py
FRAME_MS = 16
ANALYSER = int(R * 1024 / 48000)  # the hook's analyser: 1024 samples at 48 kHz
STT_MS = 187.0  # Kotib, median of 340 requests in production, 1-2 Dec 2026
PREROLL_MS = 300
DRIVER = Path(__file__).with_name("endpoint_driver.mjs")

# The voice hook's listening rule (src/hooks/use-voice-session.ts), unchanged by this work.
CALIBRATION_MS, MIN_VOICE_RMS, NOISE_MULTIPLIER, RELEASE_RATIO, MIN_SPEECH_MS = 300, 0.012, 3, 0.7, 250

NETWORKS = {
    "lan": {"up": 15, "down": 15, "jitter": 5},
    "slow": {"up": 100, "down": 100, "jitter": 50},
    "stall": {"up": 30, "down": 30, "jitter": 10, "stall_after": 1000, "stall_ms": 2500},
    "dead": {"up": 30, "down": 30, "jitter": 10, "answers": 2},
}


# ── audio ───────────────────────────────────────────────────────────


def norm(x: np.ndarray, rms: float = VOICE_RMS) -> np.ndarray:
    return (x / max(1e-9, float(np.sqrt(np.mean(x**2)))) * rms).astype(np.float32)


def load(path: Path) -> np.ndarray:
    x, rate = decode_wav(path.read_bytes())
    assert rate == R, path
    return norm(x)


def room(x: np.ndarray, seed: int = 2) -> np.ndarray:
    """A voice across the room (synthetic RT60 0.5 s), as in tools/acceptance_replay.py."""
    rng = np.random.default_rng(seed)
    t = np.arange(int(R * 0.6)) / R
    tail = rng.standard_normal(len(t)) * np.exp(-6.9 * t / 0.5)
    tail[:64] = 0
    tail *= 10 ** (3 / 20) / np.sqrt(np.sum(tail**2))
    tail[0] = 1
    return np.convolve(x, tail)[: len(x)].astype(np.float32)


def loop(x: np.ndarray, n: int) -> np.ndarray:
    return np.tile(x, int(np.ceil(n / max(1, len(x)))))[:n].astype(np.float32)


def segments(x: np.ndarray, min_silence_ms: float = 200.0) -> list[tuple[float, float]]:
    """Speech in a clean track (ms): Silero with short gaps kept apart, no padding."""
    s = VadSettings(threshold=0.5, neg_threshold=0.35, min_speech_ms=100, min_silence_ms=min_silence_ms, pad_ms=0)
    return [(seg.start_ms, seg.end_ms) for seg in SileroVad().detect(x, R, s).segments]


def speech_only(x: np.ndarray, max_s: float) -> np.ndarray:
    """From the first word to the last within `max_s` seconds (whole words, 40 ms margins)."""
    segs = [s for s in segments(x[: int(max_s * R)])]
    if not segs:
        return x[: int(max_s * R)]
    a, b = max(0, int((segs[0][0] - 40) * R / 1000)), int((segs[-1][1] + 40) * R / 1000)
    return x[a:b]


@dataclass
class Voice:
    name: str
    lang: str
    first: np.ndarray  # the call's first phrase (primes it)
    talk: np.ndarray  # what this caller says in the scenarios


def voice_of(name: str, lang: str, x: np.ndarray) -> Voice:
    split = int(len(x) * 0.55)
    return Voice(name, lang, speech_only(x[split:], 4.0), speech_only(x[:split], 5.0))


@dataclass
class Scenario:
    name: str
    pair: str
    mix: np.ndarray
    caller: np.ndarray  # the caller's part of the mix alone (ground truth)
    first: np.ndarray
    truth: list[tuple[float, float]] = field(default_factory=list)


def build(kind: str, c: Voice, o1: np.ndarray, o2: np.ndarray) -> Scenario:
    """One scenario: `o1`, `o2` are other people's voices, already through the room."""
    total = 32 * R  # long enough for the 30 s limit to show
    caller = np.zeros(total, np.float32)
    other = np.zeros(total, np.float32)
    bed = norm(loop(o2, total), VOICE_RMS) * 10 ** (-30 / 20)  # the room's murmur under everything

    def put(track: np.ndarray, x: np.ndarray, at_s: float, gain_db: float = 0.0) -> None:
        a = int(at_s * R)
        seg = x[: max(0, total - a)] * 10 ** (gain_db / 20)
        track[a : a + len(seg)] += seg

    u = c.talk
    us = len(u) / R
    if kind == "user_then_background":
        put(caller, u, 0.8)
        put(other, loop(o1, total), 0.8 + us - 1.0, -6.0)
    elif kind == "quiet_caller_loud_colleagues":
        put(caller, u, 1.2, -12.0)
        put(other, loop(o1, total), 0.0, -4.0)
    elif kind == "natural_pauses":
        parts = split3(u)
        at = 0.8
        for i, p in enumerate(parts):
            put(caller, p, at)
            at += len(p) / R + (0.6, 0.9, 0.0)[i]
        put(other, loop(o1, total), 0.0, -10.0)
    elif kind == "background_only":
        put(other, loop(o1, total), 0.5, -3.0)
        put(other, loop(o2, total)[R:], 1.5, -6.0)
    elif kind == "simultaneous":
        put(caller, u, 0.8)
        put(other, loop(o1, total), 0.8, -3.0)
    else:
        raise ValueError(kind)
    mix = (caller + other + bed).astype(np.float32)
    truth = segments(caller) if np.any(caller) else []
    return Scenario(kind, f"{c.name}", mix, caller, c.first, truth)


def split3(u: np.ndarray) -> list[np.ndarray]:
    """The phrase in three parts, cut in its own short gaps nearest a third and two thirds."""
    segs = segments(u, min_silence_ms=80)
    gaps = [((a[1] + b[0]) / 2) for a, b in zip(segs, segs[1:], strict=False)]
    n_ms = len(u) / R * 1000
    cuts = []
    for target in (n_ms / 3, 2 * n_ms / 3):
        best = min(gaps, key=lambda g: abs(g - target)) if gaps else target
        cuts.append(int(best * R / 1000))
    cuts = sorted(set(cuts))
    if len(cuts) < 2:
        cuts = [len(u) // 3, 2 * len(u) // 3]
    return [u[: cuts[0]], u[cuts[0] : cuts[1]], u[cuts[1] :]]


# ── the browser's microphone ───────────────────────────────────────


def mic_frames(mix: np.ndarray) -> tuple[list[float], list[float], list[bool]]:
    """Per 16 ms frame: time (ms), the analyser's RMS, and the browser Silero's speech state."""
    times, rms = [], []
    for t in range(FRAME_MS, len(mix) * 1000 // R, FRAME_MS):
        end = t * R // 1000
        w = mix[max(0, end - ANALYSER) : end]
        times.append(float(t))
        rms.append(float(np.sqrt(np.mean(w.astype(np.float64) ** 2))) if len(w) else 0.0)
    # Silero over the raw microphone (the browser worker's 32 ms windows), with its hysteresis.
    stream = SileroStream(silero_session(), R)
    states, speaking = [], False
    for i in range(len(mix) // 512):
        p = stream.prob(mix[i * 512 : (i + 1) * 512])
        speaking = p >= 0.35 if speaking else p >= 0.5
        states.append(speaking)
    neural = [states[min(len(states) - 1, int(t * R / 1000) // 512 - 1)] if states else False for t in times]
    return times, rms, neural


def listening(
    times: list[float], rms: list[float], since: float = 0.0, floor: float | None = None
) -> tuple[float, float, float] | None:
    """The hook's listening rule from `since`: (candidate began, speech started, noise floor) or None.
    With `floor` it goes on from a floor already learned (listening again after a dropped turn)."""
    calibrate = floor is None
    floor = 0.004 if floor is None else floor
    cand, cand_last = 0.0, 0.0
    for t, r in zip(times, rms, strict=True):
        if t < since:
            continue
        if calibrate and t < CALIBRATION_MS:
            floor = floor * 0.85 + min(r, 0.04) * 0.15
            continue
        threshold = max(MIN_VOICE_RMS, floor * NOISE_MULTIPLIER)
        if r >= threshold:
            if not cand:
                cand = t
            cand_last = t
            if t - cand >= MIN_SPEECH_MS:
                return cand, t, floor
        elif cand and t - cand_last > 120:
            cand = 0.0
        else:
            floor = floor * 0.98 + min(r, 0.04) * 0.02
    return None


# ── the server ──────────────────────────────────────────────────────


def server_answers(sc: Scenario, phrase_at: float, primed: bool = True) -> list[dict]:
    """The phrase streamed from `phrase_at` (ms): each piece's answer, as POST /listen gives it."""
    iso.reset()
    live.reset()
    call = f"replay-{sc.name}-{sc.pair}"
    if primed:
        first = sc.first
        for at in range(0, len(first), PIECE):
            assert live.feed_sync(call, "replay", 0, at, first[at : at + PIECE]) is None
        assert live.take_sync(call, 0, len(first)) is not None
    x = sc.mix[int(phrase_at * R / 1000) :]
    answers = []
    for k, at in enumerate(range(0, len(x), PIECE)):
        assert live.feed_sync(call, "replay", 1, at, x[at : at + PIECE]) is None
        a = live.report(call, 1)
        answers.append({"turnId": 1, "seq": 1, "chunk": k, **a})
    live.forget(call)
    iso.forget(call)
    return answers


def arrivals(answers: list[dict], phrase_at: float, begin: float, net: dict, seed: int) -> list[list]:
    """When each answer reaches the page: pieces go one after another (the next after the last answer)."""
    rng = np.random.default_rng(seed)
    out, last_arrival = [], 0.0
    stall_from = begin + net.get("stall_after", 1e12)
    for k, a in enumerate(answers):
        if k >= net.get("answers", 1e12):
            break
        complete = max(begin, phrase_at + (k + 1) * 250)
        post = max(complete, last_arrival)
        proc = a.get("isolationMs", 0) + a.get("vadMs", 0)
        arrive = post + net["up"] + proc + net["down"] + abs(rng.normal(0, net["jitter"]))
        if stall_from <= post < stall_from + net.get("stall_ms", 0):
            arrive = max(arrive, stall_from + net["stall_ms"] + net["down"])
        last_arrival = arrive
        out.append([arrive, a])
    return out


def spoke_after(answers: list[dict], after_ms: float, until_ms: float) -> bool | None:
    """live_isolation.spoke_after over the answers: the caller heard after `after_ms` by `until_ms`."""
    covering = [a for a in answers if a.get("processedMs") is not None and a["processedMs"] >= until_ms - 150]
    if not covering:
        return None
    end = covering[0].get("lastSpeechEndMs")
    return end is not None and end > after_ms


# ── one replay ──────────────────────────────────────────────────────


def drive(runs: list[dict]) -> list[dict]:
    res = subprocess.run(
        ["node", "--no-warnings", str(DRIVER)],
        input=json.dumps({"runs": runs}),
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        check=True,
    )
    return json.loads(res.stdout)["results"]


@dataclass
class Row:
    scenario: str
    pair: str
    variant: str
    net: str
    silence_ms: int
    started: bool
    end_ms: float | None = None  # the turn handed over (mix time)
    reason: str = ""
    latency_ms: float | None = None  # caller's last word -> handed over
    ready_ms: float | None = None  # caller's last word -> transcript ready
    early: bool = False
    missed_ms: float = 0.0
    stt: int = 0
    open_ms: float | None = None  # speech started -> handed over
    modes: str = ""
    drops: int = 0  # room-only turns dropped unsent before this one
    first_drop_ms: float | None = None  # speech started -> the first drop


def evaluate(sc: Scenario, variant: str, net: str, silence: int, result: dict, ctx: dict) -> Row:
    row = Row(sc.name, sc.pair, variant, net, silence, True)
    final = result["final"]
    last_word = sc.truth[-1][1] if sc.truth else None
    up = NETWORKS[net]["up"] if variant == "on" else NETWORKS["lan"]["up"]
    row.modes = ">".join(m["mode"] for m in result["modes"])
    offers = result["offers"]
    if not final or final["reason"] == "drop":
        row.reason = "open" if not final else "dropped"
        if last_word is not None:  # the caller's words were never sent
            row.missed_ms = sum(b - a for a, b in sc.truth)
        return row
    t_end = final["t"]
    row.end_ms, row.reason = t_end, final["reason"]
    row.open_ms = t_end - ctx["start"]
    sent_end = offers[-1]["t"] if final["useOffered"] and offers else t_end
    if last_word is not None:
        row.latency_ms = t_end - last_word
        row.early = t_end < last_word - 50
        row.missed_ms = sum(max(0.0, b - max(a, sent_end)) for a, b in sc.truth if b > sent_end)
        row.missed_ms += sum(max(0.0, min(b, ctx["phrase_at"]) - a) for a, b in sc.truth if a < ctx["phrase_at"])
    # STT requests: every offer, unless the server keeps the last one's words (switch on: nothing
    # said between), and the turn itself unless it is the offer or reuses its words.
    stt, prev_mark, ready_offer = 0, None, None
    for off in offers:
        mark = off["t"] - ctx["phrase_at"]
        same = variant == "on" and prev_mark is not None and spoke_after(ctx["answers"], prev_mark, mark) is False
        if not same:
            stt += 1
            ready_offer = off["t"] + up + STT_MS
        prev_mark = mark
    reused = final["useOffered"] and bool(offers)
    if not reused and variant == "on" and offers:
        reused = spoke_after(ctx["answers"], prev_mark, t_end - ctx["phrase_at"]) is False
    if not reused:
        stt += 1
    row.stt = stt
    arrive = t_end + up
    ready = max(arrive, ready_offer or 0) if reused else arrive + STT_MS
    if last_word is not None:
        row.ready_ms = ready - last_word
    return row


def frames_from(times: list[float], rms: list[float], neural: list[bool], start: float, floor: float) -> list:
    release = max(MIN_VOICE_RMS, floor * NOISE_MULTIPLIER) * RELEASE_RATIO
    return [[t, int(r >= release), int(n)] for t, r, n in zip(times, rms, neural, strict=True) if t >= start]


def replay(sc: Scenario, nets: list[str], sweep: list[int], primed: bool = True) -> tuple[list[Row], dict]:
    times, rms, neural = mic_frames(sc.mix)
    heard = listening(times, rms)
    if heard is None:
        return [Row(sc.name, sc.pair, v, "lan", 1100, False) for v in ("before", "off", "on")], {}
    cand, start, floor = heard
    phrase_at = max(0.0, cand - PREROLL_MS)
    answers = server_answers(sc, phrase_at, primed)
    base = {"turnId": 1, "seq": 1, "startAt": start, "phraseStartAt": phrase_at}
    base["frames"] = frames_from(times, rms, neural, start, floor)
    ctx = {"start": start, "phrase_at": phrase_at, "answers": answers, "drops": 0, "first_drop": None}
    old_rule = {"maxOffersLocal": 10**9, "reofferVoiceMs": 0}
    rows = []
    for variant, config in (("before", old_rule), ("off", {})):
        got = drive([{**base, "id": variant, "callerAware": False, "config": config}])[0]
        rows.append(evaluate(sc, variant, "lan", 1100, got, ctx))
    jobs = [(net, 1100, i) for i, net in enumerate(nets)] + [("lan", s, 0) for s in sweep]
    lan_lags: list[float] = []
    for net, silence, seed in jobs:
        # Switch on: a room-only turn is dropped unsent and listening re-arms; the next phrase streams
        # from the end of what the server checked (the page's 1 s ring allowing).
        c_cand, c_start, c_floor, c_at, c_answers = cand, start, floor, phrase_at, answers
        drops, first_drop, got = 0, None, None
        for _ in range(12):
            timeline = arrivals(c_answers, c_at, c_cand, NETWORKS[net], seed=seed)
            if net == "lan" and silence == 1100 and drops == 0:
                lan_lags = [a - (c_at + x["processedMs"]) for a, x in timeline if x.get("processedMs") is not None]
            run = {
                "id": f"on-{net}-{silence}",
                "turnId": 1,
                "seq": 1,
                "startAt": c_start,
                "phraseStartAt": c_at,
                "frames": frames_from(times, rms, neural, c_start, c_floor),
                "callerAware": True,
                "config": {"silenceMs": silence},
                "answers": timeline,
            }
            got = drive([run])[0]
            final = got["final"]
            if not final or final["reason"] != "drop":
                break
            drops += 1
            first_drop = first_drop if first_drop is not None else final["t"] - start
            again = listening(times, rms, final["t"], c_floor)
            if again is None:
                break
            c_cand, c_start, c_floor = again
            c_at = max(c_cand - 1000, min(final["from"], c_cand - PREROLL_MS))
            c_answers = server_answers(sc, c_at, primed)
        c_ctx = {"start": start, "phrase_at": c_at, "answers": c_answers}
        row = evaluate(sc, "on", net, silence, got, c_ctx)
        row.drops, row.first_drop_ms = drops, first_drop
        rows.append(row)
    procs = [a.get("isolationMs", 0) + a.get("vadMs", 0) for a in answers[1:]]
    return rows, {"lag": lan_lags, "proc": procs}


# ── voices and pairs ────────────────────────────────────────────────

UZ_PAIRS = [("03", "08", "05"), ("04", "01", "07"), ("06", "02", "08"), ("09", "10", "01"), ("07", "05", "03")]


def voices(ru_dir: Path | None) -> list[tuple[Voice, np.ndarray, np.ndarray, str]]:
    """(caller, colleague, murmur, label) for every pair."""
    uz = {n: load(REPO_ROOT / "benchmarks" / "stt-uz" / f"{n}.wav") for n in [f"{i:02d}" for i in range(1, 11)]}
    pairs = []
    for c, o, b in UZ_PAIRS:
        pairs.append((voice_of(f"uz{c}", "uz", uz[c]), room(uz[o], 2), room(uz[b], 3), f"uz{c}+uz{o}"))
    if ru_dir is None:
        return pairs
    index = json.loads((ru_dir / "index.json").read_text())
    long_ones = sorted((e for e in index if e["dur"] >= 7.0), key=lambda e: -e["dur"])[:15]
    ru = [load(Path(e["wav"])) for e in long_ones]
    for i, (c, _o, b) in enumerate(UZ_PAIRS):
        # An Uzbek caller with a Russian colleague; a Russian caller with an Uzbek colleague.
        pairs.append((voice_of(f"uz{c}", "uz", uz[c]), room(ru[5 + i], 2), room(ru[10 + i], 3), f"uz{c}+ru{5 + i}"))
        pairs.append((voice_of(f"ru{i}", "ru", ru[i]), room(uz[c], 2), room(uz[b], 3), f"ru{i}+uz{c}"))
    return pairs


KINDS = ["user_then_background", "quiet_caller_loud_colleagues", "natural_pauses", "background_only", "simultaneous"]


def pct(values: list[float], q: float) -> float:
    v = sorted(values)
    return v[min(len(v) - 1, int(round(q * (len(v) - 1))))] if v else float("nan")


def summarize(rows: list[Row], timing: dict) -> str:
    out = []

    def line(*cells: object) -> None:
        out.append(" | ".join(str(c) for c in cells))

    out.append("\n== turn end at 1.1 s: before vs switch off vs switch on ==")
    line(
        "scenario",
        "variant",
        "net",
        "turns",
        "last word->end p50/p90 (s)",
        "->transcript p50",
        "early",
        "missed s",
        "STT/turn mean/max",
        "held open p50 (s)",
        "room-only drops",
    )
    variants = [("before", "lan"), ("off", "lan"), ("on", "lan"), ("on", "slow"), ("on", "stall"), ("on", "dead")]
    for kind in KINDS:
        for variant, net in variants:
            rs = [
                r
                for r in rows
                if (r.scenario, r.variant, r.net, r.silence_ms) == (kind, variant, net, 1100) and r.started
            ]
            if not rs:
                continue
            lat = [r.latency_ms / 1000 for r in rs if r.latency_ms is not None]
            ready = [r.ready_ms / 1000 for r in rs if r.ready_ms is not None]
            # How long the microphone was held for this turn: to the hand-over, or to the first drop.
            held = [
                (r.first_drop_ms if r.first_drop_ms is not None else r.open_ms) / 1000
                for r in rs
                if r.first_drop_ms is not None or r.open_ms is not None
            ]
            never = sum(1 for r in rs if r.end_ms is None and r.first_drop_ms is None)
            line(
                kind,
                variant,
                net,
                len(rs),
                f"{pct(lat, 0.5):.2f}/{pct(lat, 0.9):.2f}" if lat else "-",
                f"{pct(ready, 0.5):.2f}" if ready else "-",
                sum(r.early for r in rs),
                f"{sum(r.missed_ms for r in rs) / 1000:.2f} ({sum(r.missed_ms > 0 for r in rs)} turns)",
                f"{statistics.mean(r.stt for r in rs):.1f}/{max(r.stt for r in rs)}",
                (f"{pct(held, 0.5):.1f}" if held else "-") + (f" ({never} never ended)" if never else ""),
                f"{sum(r.drops for r in rs)} in {sum(r.drops > 0 for r in rs)} turns",
            )
    out.append("\n== switch on, LAN: the silence setting ==")
    line("silence", "turns", "last word->end p50/p90 (s)", "early (natural pauses)", "early (all)", "missed s")
    for s in sorted({r.silence_ms for r in rows}, reverse=True):
        rs = [r for r in rows if r.variant == "on" and r.net == "lan" and r.silence_ms == s and r.started]
        lat = [r.latency_ms / 1000 for r in rs if r.latency_ms is not None]
        line(
            s,
            len(rs),
            f"{pct(lat, 0.5):.2f}/{pct(lat, 0.9):.2f}",
            sum(r.early for r in rs if r.scenario == "natural_pauses"),
            sum(r.early for r in rs),
            f"{sum(r.missed_ms for r in rs) / 1000:.2f}",
        )
    out.append("\n== processing ==")
    out.append(
        f"per piece (Nearfield + Silero, 250 ms of audio): p50 {pct(timing['proc'], 0.5):.1f} ms, "
        f"p95 {pct(timing['proc'], 0.95):.1f} ms; answers behind the audio on LAN: "
        f"p50 {pct(timing['lag'], 0.5):.0f} ms, p95 {pct(timing['lag'], 0.95):.0f} ms"
    )
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ru", type=Path, help="16 kHz WAVs of MInDS-14 ru-RU with index.json (wav, dur)")
    ap.add_argument("--quick", action="store_true", help="Uzbek only, LAN only")
    ap.add_argument("--out", type=Path, help="write every row as JSON here")
    ap.add_argument("--kinds", help="only these scenarios (comma-separated)")
    args = ap.parse_args()
    if silero_session() is None or not live.enabled():
        sys.exit("needs models/silero-vad and models/nearfield")
    nets = ["lan"] if args.quick else list(NETWORKS)
    sweep = [] if args.quick else [900, 800, 700]
    rows: list[Row] = []
    timing: dict[str, list[float]] = {"lag": [], "proc": []}
    started = time.perf_counter()
    for c, o1, o2, label in voices(None if args.quick else args.ru):
        for kind in args.kinds.split(",") if args.kinds else KINDS:
            sc = build(kind, c, o1, o2)
            sc.pair = label
            got, t = replay(sc, nets, sweep)
            rows.extend(got)
            for k in timing:
                timing[k].extend(t.get(k, []))
        # The limit: the call's very first phrase, before it knows the caller.
        sc = build("user_then_background", c, o1, o2)
        sc.pair, sc.name = label, "first_phrase_unprimed"
        got, _ = replay(sc, ["lan"], [], primed=False)
        rows.extend(got)
        print(f"  {label} done ({time.perf_counter() - started:.0f} s)", file=sys.stderr)
    print(summarize(rows, timing))
    first = [r for r in rows if r.scenario == "first_phrase_unprimed" and r.started]
    for variant in ("before", "on"):
        rs = [r for r in first if r.variant == variant]
        lat = [r.latency_ms / 1000 for r in rs if r.latency_ms is not None]
        print(
            f"first phrase of a call (unprimed), user then background, {variant}: "
            f"last word->end p50 {pct(lat, 0.5):.2f} s, early {sum(r.early for r in rs)}/{len(rs)}"
        )
    if args.out:
        args.out.write_text(json.dumps([r.__dict__ for r in rows], indent=1))


if __name__ == "__main__":
    main()
