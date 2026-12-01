"""
Hands-free call starts that backend/tools/first_speaker_replay.py does not cover: a colleague talking
after the caller's first phrase but before a later phrase confirms the caller, and a caller whose
first replies are all short (under MIN_ENROLL_MS of speech each). Same models, voices, room and
counting as first_speaker_replay.py (its `run`), hands-free only.

    cd backend && python tools/hands_free_gaps_replay.py [--verbose]
"""

import argparse
import asyncio
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

from acceptance_replay import R, db, fit, room, voice  # noqa: E402
from first_speaker_replay import PAIRS, Step, run  # noqa: E402

from app.audio import speaker  # noqa: E402


def scenarios(caller_id: str, other_id: str, babble_ids: tuple[str, str]) -> dict[str, list[Step]]:
    c = voice(caller_id)
    o = room(voice(other_id), seed=2)
    b1, b2 = room(voice(babble_ids[0]), seed=3), room(voice(babble_ids[1]), seed=4)
    n = max(len(b1), len(b2))
    babble = fit(b1, n) + fit(b2, n)
    first, rest = c[: R * 3], c[R * 4 :]

    def bed(k: int, level: float = -26.0, at: int = 0) -> np.ndarray:
        return db(fit(babble, k, at), level)

    def mix(*parts: np.ndarray) -> np.ndarray:
        k = max(len(p) for p in parts)
        return np.sum([np.pad(p, (0, k - len(p))) for p in parts], axis=0).astype(np.float32)

    def said(seconds: float, at: float) -> np.ndarray:  # the caller, from `at` s into the rest of the file
        x = fit(rest, int(R * seconds), int(R * at))
        return mix(x, bed(len(x), at=int(R * at)))

    def colleague(seconds: float, at: float) -> np.ndarray:
        x = fit(o, int(R * seconds), int(R * at))
        return mix(x, bed(len(x), at=int(R * at)))

    return {
        # The caller speaks first; a colleague talks once before the caller speaks again.
        "colleague_once_before_confirm": [
            Step("caller", "caller's first phrase (3 s)", mix(first, bed(len(first)))),
            Step("background", "colleague alone, loud", colleague(2, 1)),
            Step("caller", "caller 0 dB", said(2, 0)),
            Step("background", "colleague alone, loud (again)", colleague(2, 4)),
            Step("caller", "caller -12 dB (quiet)", mix(db(fit(rest, 2 * R, 2 * R), -12), bed(2 * R))),
            Step("caller", "short reply 0.6 s", said(0.6, 4.4)),
        ],
        # Two colleague phrases before the caller speaks again.
        "colleague_twice_before_confirm": [
            Step("caller", "caller's first phrase (3 s)", mix(first, bed(len(first)))),
            Step("background", "colleague alone, loud", colleague(2, 1)),
            Step("background", "colleague alone, loud (again)", colleague(2, 4)),
            Step("caller", "caller 0 dB", said(2, 0)),
            Step("caller", "caller 0 dB (again)", said(2, 2.5)),
            Step("background", "colleague alone, loud (third)", colleague(2, 7)),
        ],
        # The caller's first replies are short; then a colleague, then the caller at length.
        "short_first_replies": [
            Step("caller", "short reply 0.8 s (1)", said(0.8, 0)),
            Step("caller", "short reply 0.9 s (2)", said(0.9, 1.2)),
            Step("caller", "short reply 0.8 s (3)", said(0.8, 2.5)),
            Step("background", "colleague alone, loud", colleague(2, 1)),
            Step("caller", "caller 0 dB", said(2, 3.5)),
            Step("background", "colleague alone, loud (again)", colleague(2, 4)),
            Step("caller", "caller 0 dB (again)", said(2, 6)),
        ],
    }


async def main(verbose: bool) -> None:
    totals: dict[str, dict] = {}
    for caller_id, other_id, babble in PAIRS:
        caller_ref = speaker.embed(voice(caller_id)[R * 4 :])
        colleague_ref = speaker.embed(voice(other_id))
        for name, steps in scenarios(caller_id, other_id, babble).items():
            if verbose:
                print(f"{name} / hands_free: caller {caller_id}, colleague {other_id}")
            stats = await run(f"gap-{name}-{caller_id}", steps, "hands_free", caller_ref, colleague_ref, verbose)
            agg = totals.setdefault(name, {})
            for k, v in stats.items():
                agg[k] = agg.get(k, 0) + v
    print()
    print(
        f"{'scenario':<32} {'bg turns accepted':>18} {'genuine missed':>15} {'wrong voice':>12} {'no voiceprint':>14}"
    )
    for name, a in totals.items():
        print(
            f"{name:<32} {a['bg_kept']:>8}/{a['bg']:<9} {a['caller_missed']:>6}/{a['caller']:<8} "
            f"{a['wrong']:>6}/5     {a['unenrolled']:>6}/5"
        )
    rows = list(totals.values())
    bg, bgk = sum(r["bg"] for r in rows), sum(r["bg_kept"] for r in rows)
    cl, clm = sum(r["caller"] for r in rows), sum(r["caller_missed"] for r in rows)
    wrong = sum(r["wrong"] for r in rows)
    print(
        f"ALL hands_free background turns accepted {bgk}/{bg} ({100 * bgk / bg:.0f}%), genuine speech missed "
        f"{clm}/{cl} ({100 * clm / cl:.0f}%), wrong voice learned {wrong}/{len(rows) * 5} calls"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--verbose", action="store_true")
    asyncio.run(main(parser.parse_args().verbose))
