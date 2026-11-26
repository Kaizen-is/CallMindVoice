"""
Voice isolation / enhancement on real speech: word errors, background words let through, voice
quality. The numbers in docs/audio-resource-requirements.md §4 came from this method.

    cd backend && .venv/Scripts/python tools/isolation_bench.py                 # Nearfield as shipped
    .venv/Scripts/python tools/isolation_bench.py --posts none,level,default    # compare post-processing
    DEEPFILTER_BIN=/path/deep-filter .venv/Scripts/python tools/isolation_bench.py --dfn

Scenes from benchmarks/stt-uz (10 real Uzbek speakers with checked transcripts, 5 caller/other
pairs): the caller alone; another talker at the same distance (dry); another talker across the room
(synthetic room: RT60 0.5 s, direct-to-reverberant -3 dB) at -6/0/+6 dB; the other talker alone;
fan noise (10 dB SNR), hiss (20 dB), babble of 4 room talkers (5 dB). "primed" runs the clip from
the state the model reached on the caller's own (time-reversed) voice: what a live call's later
turns get (app/audio/isolation.py). STT is the local Zipformer; ~44 reference words per scene, so
one word is 2.3 points of WER. Writes nothing; prints the tables.
"""

import argparse
import asyncio
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.audio import enhancement, nearfield  # noqa: E402
from app.audio.dsp import level_db, to_wav  # noqa: E402
from app.config import REPO_ROOT  # noqa: E402
from app.speech.stt import transcribe_one  # noqa: E402
from app.speech.wav import decode_wav  # noqa: E402

SR = 16000
PAIRS = [("01", "06"), ("02", "07"), ("03", "08"), ("04", "09"), ("05", "10")]
SET = {c["file"][:2]: c for c in json.loads((REPO_ROOT / "benchmarks/stt-uz/set.json").read_text("utf-8"))["clips"]}
rng = np.random.default_rng(7)


def clip(n: str) -> np.ndarray:
    x, rate = decode_wav((REPO_ROOT / "benchmarks" / "stt-uz" / f"{n}.wav").read_bytes())
    assert rate == SR
    return x.astype(np.float32)


def at(x: np.ndarray, rms: float = 0.06) -> np.ndarray:
    return (x / max(1e-9, float(np.sqrt(np.mean(x**2)))) * rms).astype(np.float32)


def room(x: np.ndarray) -> np.ndarray:
    n = int(SR * 0.6)
    t = np.arange(n) / SR
    tail = rng.standard_normal(n) * np.exp(-6.9 * t / 0.5)
    tail[: int(0.004 * SR)] = 0
    tail *= 10 ** (3 / 20) / np.sqrt(np.sum(tail**2))
    tail[0] = 1.0
    return np.convolve(x, tail)[: len(x)].astype(np.float32)


def fan(n: int) -> np.ndarray:
    f = np.fft.rfftfreq(n, 1 / SR)
    spec = (rng.standard_normal(len(f)) + 1j * rng.standard_normal(len(f))) / np.sqrt(np.maximum(f, 20))
    spec[f > 4000] *= 0.3
    return np.fft.irfft(spec, n).astype(np.float32)


def scenes() -> list[dict]:
    out = []
    for c, b in PAIRS:
        cal = at(clip(c))
        n = len(cal)
        other = np.resize(clip(b), n)
        far = room(other)
        babble = sum(room(np.resize(clip(k), n)) for k in [k for k in SET if k not in (c, b)][:4])

        def mix(x: np.ndarray, snr_db: float, cal: np.ndarray = cal) -> np.ndarray:
            return (cal + at(x) * 10 ** (-snr_db / 20)).astype(np.float32)

        for name, x in {
            "clean": cal,
            "same_distance_0": mix(other, 0),
            "room_-6": mix(far, 6),
            "room_0": mix(far, 0),
            "room_+6": mix(far, -6),
            "other_alone_room": at(far, 0.03),
            "other_alone_same": at(other, 0.03),
            "fan_10": mix(fan(n), 10),
            "hiss_20": mix(rng.standard_normal(n).astype(np.float32), 20),
            "babble_5": mix(babble, 5),
        }.items():
            out.append({"scene": name, "caller": c, "x": x, "clean": cal, "prime": at(clip(c)[::-1].copy())})
    return out


def norm(t: str) -> list[str]:
    t = t.lower().replace("ʻ", "'").replace("‘", "'").replace("’", "'").replace("`", "'")
    return re.sub(r"[^\w' ]+", " ", t).split()


def errors(ref: str, hyp: str) -> tuple[int, int]:
    r, h = norm(ref), norm(hyp)
    d = list(range(len(h) + 1))
    for i in range(1, len(r) + 1):
        prev, d[0] = d[0], i
        for j in range(1, len(h) + 1):
            cur = min(d[j] + 1, d[j - 1] + 1, prev + (r[i - 1] != h[j - 1]))
            prev, d[j] = d[j], cur
    return d[len(h)], len(r)


def top_band(x: np.ndarray) -> float:
    spec = np.abs(np.fft.rfft(x)) ** 2
    f = np.fft.rfftfreq(len(x), 1 / SR)
    return float(
        10 * np.log10((spec[(f >= 4000) & (f < 7800)].sum() + 1e-12) / (spec[(f >= 300) & (f < 4000)].sum() + 1e-12))
    )


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--posts", default=nearfield.DEFAULT_POST)
    ap.add_argument("--dfn", action="store_true", help="also DeepFilterNet3 (needs DEEPFILTER_BIN)")
    args = ap.parse_args()
    model = nearfield.DEFAULT_MODEL
    assert nearfield.available(model), "models/nearfield missing"
    rows: dict[tuple[str, str], list[dict]] = defaultdict(list)

    async def score(version: str, s: dict, y: np.ndarray) -> None:
        text = (await transcribe_one("local", to_wav(y, SR), "uz"))["text"]
        r = {"level": level_db(y) - level_db(s["x"]), "clipped": int(np.count_nonzero(np.abs(y) >= 0.999))}
        if s["scene"].startswith("other_alone"):
            r["words"] = len(norm(text))
        else:
            r["err"], r["ref"] = errors(SET[s["caller"]]["text"], text)
            r["top"] = top_band(y) - top_band(s["clean"])
        rows[(s["scene"], version)].append(r)

    for s in scenes():
        await score("original", s, s["x"])
        for post in args.posts.split(","):
            await score(f"nearfield {post}", s, nearfield.clean(s["x"], model, post)[0])
            _, primed = nearfield.clean(s["prime"], model, post)
            await score(f"primed {post}", s, nearfield.clean(s["x"], model, post, start=primed)[0])
        if args.dfn:
            y, stage = await enhancement.enhance(s["x"], SR)
            assert stage.status == "ran", stage.error
            await score("deepfilternet3", s, y)
        print(".", end="", flush=True)

    names = ["clean", "same_distance_0", "room_-6", "room_0", "room_+6", "fan_10", "hiss_20", "babble_5"]
    versions = sorted({v for _, v in rows}, key=lambda v: (v != "original", v))
    print("\n\nWER % (top band dB vs the clean voice)")
    print(f"{'version':22s}" + "".join(f"{n:>17s}" for n in names))
    for v in versions:
        cells = []
        for n in names:
            rs = rows.get((n, v), [])
            w = 100 * sum(r["err"] for r in rs) / max(1, sum(r["ref"] for r in rs))
            cells.append(f"{w:6.1f} ({np.mean([r['top'] for r in rs]):+5.1f})".rjust(17) if rs else " " * 17)
        print(f"{v:22s}" + "".join(cells))
    print("\nother talker alone: words heard in 5 clips (level change dB)")
    for v in versions:
        cells = []
        for n in ("other_alone_room", "other_alone_same"):
            rs = rows[(n, v)]
            cells.append(f"{n}: {sum(r['words'] for r in rs):3d} ({np.mean([r['level'] for r in rs]):+6.1f} dB)")
        clips = sum(r["clipped"] for k, rs in rows.items() if k[1] == v for r in rs)
        print(f"{v:22s} " + " | ".join(cells) + f" | clipped samples: {clips}")


if __name__ == "__main__":
    asyncio.run(main())
