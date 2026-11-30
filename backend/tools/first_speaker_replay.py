"""
First-speaker acquisition, replayed: the start of a call with room talk around, hands-free (the
first voice heard becomes the candidate) vs tap to speak (only the caller's tapped, clean phrase is
learned, and locked). Real models (Nearfield, Silero, TitaNet) on CPU; voices from benchmarks/stt-uz,
phrases streamed through app/audio/live_isolation.py and decided as a Playground turn is
(app/audio/pipeline.py prepare_streamed). See backend/tools/acceptance_replay.py for the room model.

What the browser does is modelled, not run: in tap mode, before the caller's voice is locked, the
page starts no turn on its own, so room talk before the tap never reaches the server (the live
Playground check in docs/voice-architecture.md shows the page doing so). After a failed enrollment
the page asks the caller to tap again; the next step of the scenario is that retry.

Measured per mode:
  background turns accepted   room/colleague phrases that reached STT as the caller's
  genuine speech missed       the caller's phrases dropped
  wrong voice learned         calls whose voiceprint ends closer to the colleague than to the caller
  enrollment retries          taps that did not enrol (the caller had to tap again)

    cd backend && python tools/first_speaker_replay.py [--verbose]
"""

import argparse
import asyncio
import os
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ["VOICE_ISOLATION_BROWSER"] = "1"
os.environ["SPEAKER_CHECK"] = "browser"
os.environ["SERVER_VAD"] = "off"

from acceptance_replay import PIECE, R, db, fit, heard, room, voice  # noqa: E402

from app.audio import acceptance, live_isolation, speaker  # noqa: E402
from app.audio import isolation as iso  # noqa: E402
from app.audio.dsp import to_wav  # noqa: E402
from app.audio.pipeline import prepare_streamed  # noqa: E402


@dataclass
class Step:
    who: str  # caller | background
    label: str
    mic: np.ndarray
    tapped: bool = False  # tap mode: the caller pressed "tap to speak" for it


async def send(call_id: str, seq: int, mic: np.ndarray, cue: acceptance.Cue) -> tuple[bool, str]:
    pad = np.zeros(int(R * 0.3), np.float32)
    x = np.concatenate([pad, mic, pad]).astype(np.float32)
    for offset in range(0, len(x), PIECE):
        err = live_isolation.feed_sync(call_id, "replay", seq, offset, x[offset : offset + PIECE])
        if err:
            raise RuntimeError(err)
    with acceptance.using(cue):
        out = await prepare_streamed(to_wav(x, R), "browser", call_id, seq, len(x))
    a = acceptance.last(call_id)
    return heard(out), f"{a.decision}:{a.reason}" if a else "-"


async def run(call_id: str, steps: list[Step], mode: str, caller_ref, colleague_ref, verbose: bool) -> dict:  # noqa: ANN001
    stats = {"bg": 0, "bg_kept": 0, "caller": 0, "caller_missed": 0, "retries": 0, "wrong": 0, "unenrolled": 0}
    for seq, step in enumerate(steps, start=1):
        locked = speaker.reference(call_id) == "locked"
        if mode == "tap" and not locked and not step.tapped:
            # The page waits for the tap: this sound starts no turn and never reaches the server.
            kept, why = False, "browser:awaiting_first_user"
        else:
            tapped = mode == "tap" and step.tapped
            cue = acceptance.Cue(
                first_turn="tap" if mode == "tap" else "hands_free",
                deliberate=tapped,
                enroll=tapped and not locked,
            )
            kept, why = await send(call_id, seq, step.mic, cue)
            if tapped and not locked and speaker.reference(call_id) != "locked":
                stats["retries"] += 1
        if step.who == "background":
            stats["bg"] += 1
            stats["bg_kept"] += kept
        else:
            stats["caller"] += 1
            stats["caller_missed"] += not kept
        if verbose:
            ok = kept == (step.who == "caller")
            print(f"    {'ok ' if ok else 'BAD'} {step.label:<46} {'kept' if kept else 'dropped':<8} {why}")
    known = speaker._prints.get(call_id)  # noqa: SLF001
    if known is None:
        stats["unenrolled"] = 1
    elif float(known.vector @ colleague_ref) > float(known.vector @ caller_ref):
        stats["wrong"] = 1
    for forget in (acceptance.forget, iso.forget, speaker.forget, live_isolation.forget):
        forget(call_id)
    return stats


def scenarios(caller_id: str, other_id: str, babble_ids: tuple[str, str]) -> dict[str, list[Step]]:
    c = voice(caller_id)
    o = room(voice(other_id), seed=2)
    b1, b2 = room(voice(babble_ids[0]), seed=3), room(voice(babble_ids[1]), seed=4)
    n = max(len(b1), len(b2))
    babble = fit(b1, n) + fit(b2, n)
    first, rest = c[: R * 4], c[R * 4 :]

    def bed(k: int, level: float = -26.0, at: int = 0) -> np.ndarray:
        return db(fit(babble, k, at), level)

    def mix(*parts: np.ndarray) -> np.ndarray:
        k = max(len(p) for p in parts)
        return np.sum([np.pad(p, (0, k - len(p))) for p in parts], axis=0).astype(np.float32)

    two = fit(rest, 2 * R)
    short = fit(rest, int(R * 0.6), int(R * 0.4))
    o2, o_short = fit(o, 2 * R, R), fit(o, int(R * 0.6), 2 * R)
    first_clean = mix(first, bed(len(first)))
    later = [
        Step("caller", "caller 0 dB", mix(two, bed(2 * R, at=R))),
        Step("caller", "caller -12 dB (quiet)", mix(db(two, -12), bed(2 * R, at=R))),
        Step("background", "colleague alone, loud", mix(o2, bed(2 * R, at=2 * R))),
        Step("caller", "caller + colleague at once (0 dB)", mix(two, o2, bed(2 * R))),
        Step("caller", "short reply 0.6 s", mix(short, bed(len(short)))),
        Step("background", "colleague short word 0.6 s", mix(o_short, bed(len(o_short)))),
    ]
    return {
        # The colleague talks first, twice, while the caller is silent; then the caller.
        "background_only_startup": [
            Step("background", "colleague talks after the greeting (1)", mix(fit(o, 3 * R), bed(3 * R))),
            Step("background", "colleague talks again (2)", mix(fit(o, 3 * R, R), bed(3 * R, at=R))),
            Step("caller", "caller's first phrase", first_clean, tapped=True),
            *later,
        ],
        # A loud colleague over the caller's first phrase; the caller then repeats it.
        "loud_background_first_turn": [
            Step(
                "caller", "caller first + colleague 0 dB at once", mix(first, fit(o, len(first)), bed(len(first))), True
            ),
            Step("caller", "caller repeats (retry)", mix(fit(c, R * 4, R), bed(R * 4)), True),
            *later,
        ],
        # The colleague's words, then the caller's, in the same first phrase.
        "first_turn_contamination": [
            Step("caller", "colleague then caller, one phrase", np.concatenate([fit(o, 2 * R), first[: 2 * R]]), True),
            Step("caller", "caller repeats (retry)", mix(fit(c, R * 4, R), bed(R * 4)), True),
            *later,
        ],
        # A clean start, to show nothing is lost when there is no room talk.
        "clean_start": [Step("caller", "caller's first phrase", first_clean, tapped=True), *later],
    }


PAIRS = [
    ("03", "08", ("05", "10")),
    ("04", "01", ("07", "09")),
    ("06", "02", ("05", "08")),
    ("09", "10", ("01", "02")),
    ("07", "05", ("03", "04")),
]


async def main(verbose: bool) -> None:
    totals: dict[tuple[str, str], dict] = {}
    for caller_id, other_id, babble in PAIRS:
        caller_ref = speaker.embed(voice(caller_id)[R * 4 :])
        colleague_ref = speaker.embed(voice(other_id))
        for name, steps in scenarios(caller_id, other_id, babble).items():
            for mode in ("hands_free", "tap"):
                if verbose:
                    print(f"{name} / {mode}: caller {caller_id}, colleague {other_id}")
                stats = await run(f"fs-{name}-{mode}-{caller_id}", steps, mode, caller_ref, colleague_ref, verbose)
                agg = totals.setdefault((name, mode), {})
                for k, v in stats.items():
                    agg[k] = agg.get(k, 0) + v
    print()
    print(
        f"{'scenario':<28} {'mode':<11} {'bg turns accepted':>18} {'genuine missed':>15} {'wrong voice':>12} "
        f"{'no voiceprint':>14} {'retries':>8}"
    )
    for (name, mode), a in totals.items():
        print(
            f"{name:<28} {mode:<11} {a['bg_kept']:>8}/{a['bg']:<9} {a['caller_missed']:>6}/{a['caller']:<8} "
            f"{a['wrong']:>6}/5     {a['unenrolled']:>6}/5    {a['retries']:>6}"
        )
    for mode in ("hands_free", "tap"):
        rows = [a for (_, m), a in totals.items() if m == mode]
        bg, bgk = sum(r["bg"] for r in rows), sum(r["bg_kept"] for r in rows)
        cl, clm = sum(r["caller"] for r in rows), sum(r["caller_missed"] for r in rows)
        wrong = sum(r["wrong"] for r in rows)
        print(
            f"ALL {mode:<10} background turns accepted {bgk}/{bg} ({100 * bgk / bg:.0f}%), genuine speech missed "
            f"{clm}/{cl} ({100 * clm / cl:.0f}%), wrong voice learned {wrong}/{len(rows) * 5} calls"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--verbose", action="store_true")
    asyncio.run(main(parser.parse_args().verbose))
