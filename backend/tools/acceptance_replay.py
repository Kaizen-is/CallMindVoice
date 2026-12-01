"""
Replay of the turn-acceptance scenarios through the live server pipeline (real models, CPU only).

Each phrase is what the browser would stream while someone speaks: 16 kHz pieces of a quarter
second into app/audio/live_isolation.py, then `prepare_streamed` as a Playground turn does
(voice isolation -> background check -> speaker check). Voices: benchmarks/stt-uz (10 speakers,
one file each). The caller's first 3 s are their first phrase; their test phrases come from the
rest of the file, so no test phrase repeats audio the voiceprint was learned from.

Room: other people's voices go through a synthetic room (RT60 0.5 s) and a babble of two more voices
plays under every phrase. Levels are relative to the caller's normal voice (0 dB = RMS 0.06, the
raw microphone level of a voice at the mic). What it cannot show: real microphones, real rooms,
the browser's gates (tests/web), a background voice at the same distance as the caller.

    cd backend && python tools/acceptance_replay.py            # all scenarios, summary
    cd backend && python tools/acceptance_replay.py --verbose  # every phrase with its reasons
"""

import argparse
import asyncio
import os
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["VOICE_ISOLATION_BROWSER"] = "1"
os.environ["SPEAKER_CHECK"] = "browser"
os.environ["SERVER_VAD"] = "off"

from app.audio import isolation as iso  # noqa: E402
from app.audio import live_isolation, speaker  # noqa: E402
from app.audio.dsp import to_wav  # noqa: E402
from app.config import REPO_ROOT  # noqa: E402
from app.speech.wav import decode_wav  # noqa: E402

try:  # develop: the streamed Playground turn
    from app.audio.pipeline import prepare_streamed  # noqa: E402
except ImportError:  # main: the Playground's voice isolation switch (isolate_turn) is the same path
    from app.audio.pipeline import isolate_turn  # noqa: E402

    async def prepare_streamed(wav: bytes, route: str, call_id: str, seq: int, samples: int) -> bytes:  # noqa: ARG001
        return await isolate_turn(wav, call_id, (seq, samples))


try:  # the acceptance decision, where this version of the server has one
    from app.audio import acceptance  # noqa: E402
except ImportError:  # pragma: no cover - the replay also runs on older versions, for before/after
    acceptance = None

R = 16000
VOICE_RMS = 0.06
ENROLL_S = 3.0
PIECE = R // 4


def voice(n: str) -> np.ndarray:
    x, _ = decode_wav((REPO_ROOT / f"benchmarks/stt-uz/{n}.wav").read_bytes())
    return (x / np.sqrt(np.mean(x**2)) * VOICE_RMS).astype(np.float32)


def room(x: np.ndarray, rt60: float = 0.5, seed: int = 1) -> np.ndarray:
    rng = np.random.default_rng(seed)
    t = np.arange(int(R * 0.6)) / R
    tail = rng.standard_normal(len(t)) * np.exp(-6.9 * t / rt60)
    tail[:64] = 0
    tail *= 10 ** (3 / 20) / np.sqrt(np.sum(tail**2))
    tail[0] = 1
    return np.convolve(x, tail)[: len(x)].astype(np.float32)


def db(x: np.ndarray, gain_db: float) -> np.ndarray:
    return (x * 10 ** (gain_db / 20)).astype(np.float32)


def fit(x: np.ndarray, n: int, at: int = 0) -> np.ndarray:
    """`x` from sample `at`, looped or cut to `n` samples."""
    x = x[at:] if at < len(x) else x
    reps = int(np.ceil(n / max(1, len(x))))
    return np.tile(x, reps)[:n].astype(np.float32)


@dataclass
class Phrase:
    label: str
    expect: str  # keep | drop
    mic: np.ndarray


@dataclass
class Outcome:
    label: str
    expect: str
    kept: bool
    reason: str


def heard(out: bytes) -> bool:
    x, _ = decode_wav(out)
    return len(x) > 0 and float(np.sqrt(np.mean(x**2))) >= 1e-4


def reasons(call_id: str) -> str:
    """What decided the phrase: the acceptance's gates where this version has them."""
    a = acceptance.last(call_id) if acceptance is not None else None
    if a is None:  # older versions: what isolation and the speaker check last reported
        info = iso.last_turn(call_id) or {}
        sp = speaker.last_decision(call_id)
        scores = [round(p.score, 2) for p in sp.pieces if p.score is not None] if sp else []
        return f"below={info.get('belowCallerDb')} background={info.get('background')} speaker={scores}"
    g = a.gates
    parts = []
    i = g.get("isolation", {})
    if i.get("belowCallerDb") is not None:
        parts.append(f"below={i['belowCallerDb']:.0f}dB" + (" suppressed" if i.get("suppressed") else ""))
    if "voice" in g:
        parts.append(f"voice={g['voice']['verdict']}:{g['voice']['score']}")
        parts.append(f"isolated_voice={g['voiceIsolated']['score']}")
    if "speaker" in g:
        parts.append(f"speaker={g['speaker']['verdict']}:{g['speaker']['score']}")
    parts.append(f"=> {a.decision} ({a.reason})")
    return " ".join(parts)


async def play(call_id: str, seq: int, mic: np.ndarray) -> tuple[bool, str]:
    pad = fit(mic[: R // 10], int(R * 0.3)) * 0.0  # the page streams from 300 ms before the phrase
    x = np.concatenate([pad, mic, pad]).astype(np.float32)
    for offset in range(0, len(x), PIECE):
        err = live_isolation.feed_sync(call_id, "replay", seq, offset, x[offset : offset + PIECE])
        if err:
            raise RuntimeError(err)
    out = await prepare_streamed(to_wav(x, R), "browser", call_id, seq, len(x))
    return heard(out), reasons(call_id)


async def run_call(call_id: str, phrases: list[Phrase], verbose: bool) -> list[Outcome]:
    results = []
    for seq, p in enumerate(phrases, start=1):
        kept, why = await play(call_id, seq, p.mic)
        results.append(Outcome(p.label, p.expect, kept, why))
        if verbose:
            mark = "ok " if (kept == (p.expect == "keep")) else "BAD"
            print(f"  {mark} {p.label:<44} {'kept' if kept else 'dropped':<8} {why}")
    if acceptance is not None:
        acceptance.forget(call_id)
    iso.forget(call_id)
    speaker.forget(call_id)
    live_isolation.forget(call_id)
    return results


def scenarios(caller_id: str, other_id: str, babble_ids: tuple[str, str]) -> dict[str, list[Phrase]]:
    c = voice(caller_id)
    o = room(voice(other_id), seed=2)
    b1, b2 = room(voice(babble_ids[0]), seed=3), room(voice(babble_ids[1]), seed=4)
    babble = fit(b1, max(len(b1), len(b2))) + fit(b2, max(len(b1), len(b2)))
    first, rest = c[: int(R * ENROLL_S)], c[int(R * ENROLL_S) :]

    def bed(n: int, level_db: float, at: int = 0) -> np.ndarray:
        return db(fit(babble, n, at), level_db)

    def mic(*parts: np.ndarray) -> np.ndarray:
        n = max(len(p) for p in parts)
        return np.sum([np.pad(p, (0, n - len(p))) for p in parts], axis=0).astype(np.float32)

    two = fit(rest, 2 * R)
    short = fit(rest, int(R * 0.6), int(R * 0.4))
    o2 = fit(o, 2 * R, int(R * 1.0))
    o_short = fit(o, int(R * 0.6), int(R * 2.0))
    n2 = 2 * R
    quiet_room = -26.0  # the babble under every phrase
    loud_room = -14.0

    normal = [Phrase("first phrase: caller", "keep", mic(first, bed(len(first), quiet_room)))]
    normal += [
        Phrase("caller 0 dB, quiet room", "keep", mic(two, bed(n2, quiet_room, R))),
        Phrase("caller -12 dB, quiet room", "keep", mic(db(two, -12), bed(n2, quiet_room, R))),
        Phrase("caller -12 dB, loud room", "keep", mic(db(two, -12), bed(n2, loud_room, R))),
        Phrase("caller -18 dB, loud room", "keep", mic(db(two, -18), bed(n2, loud_room, R))),
        Phrase("caller -12 dB + colleague -6 dB together", "keep", mic(db(two, -12), db(o2, -6), bed(n2, quiet_room))),
        Phrase("caller 0 dB + colleague 0 dB together", "keep", mic(two, o2, bed(n2, quiet_room))),
        Phrase("short reply 0.6 s, caller 0 dB", "keep", mic(short, bed(len(short), quiet_room))),
        Phrase("short reply 0.6 s, caller -12 dB, loud room", "keep", mic(db(short, -12), bed(len(short), loud_room))),
        Phrase("colleague alone 0 dB (loud)", "drop", mic(o2, bed(n2, quiet_room, 2 * R))),
        Phrase("colleague alone -6 dB", "drop", mic(db(o2, -6), bed(n2, quiet_room, 2 * R))),
        Phrase("colleague alone -12 dB", "drop", mic(db(o2, -12), bed(n2, quiet_room, 2 * R))),
        Phrase("colleague short word 0.6 s, 0 dB", "drop", mic(o_short, bed(len(o_short), quiet_room))),
        Phrase("room babble alone, loud", "drop", bed(n2, loud_room + 6, 3 * R)),
    ]

    o_first = fit(o, int(R * ENROLL_S))
    bg_first = [
        Phrase("first phrase: colleague 0 dB (spoke first)", "drop", mic(o_first, bed(len(o_first), quiet_room))),
        Phrase("caller 0 dB (1)", "keep", mic(fit(rest, 2 * R), bed(n2, quiet_room, R))),
        Phrase("caller 0 dB (2)", "keep", mic(fit(rest, 2 * R, int(R * 0.7)), bed(n2, quiet_room, 2 * R))),
        Phrase("caller -6 dB (3)", "keep", mic(db(fit(rest, 2 * R, int(R * 1.3)), -6), bed(n2, quiet_room, 3 * R))),
        Phrase("colleague again 0 dB", "drop", mic(o2, bed(n2, quiet_room, 2 * R))),
        Phrase("caller -12 dB, loud room", "keep", mic(db(two, -12), bed(n2, loud_room, R))),
    ]
    return {"normal": normal, "background_first": bg_first}


PAIRS = [
    ("03", "08", ("05", "10")),
    ("04", "01", ("07", "09")),
    ("06", "02", ("05", "08")),
    ("09", "10", ("01", "02")),
    ("07", "05", ("03", "04")),
]


async def main(verbose: bool) -> None:
    totals: dict[str, dict[str, list[bool]]] = {}
    for caller_id, other_id, babble in PAIRS:
        for name, phrases in scenarios(caller_id, other_id, babble).items():
            if verbose:
                print(f"{name}: caller {caller_id}, colleague {other_id}")
            call_id = f"replay-{name}-{caller_id}"
            for o in await run_call(call_id, phrases, verbose):
                row = totals.setdefault(name, {}).setdefault(o.label, [])
                row.append(o.kept == (o.expect == "keep"))
    print()
    for name, rows in totals.items():
        print(f"== {name} (right / calls)")
        for label, oks in rows.items():
            print(f"  {sum(oks)}/{len(oks)}  {label}")
    print(
        f"\nall phrases right: {sum(ok for rows in totals.values() for oks in rows.values() for ok in oks)}"
        f"/{sum(len(oks) for rows in totals.values() for oks in rows.values())}"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--verbose", action="store_true")
    asyncio.run(main(parser.parse_args().verbose))
