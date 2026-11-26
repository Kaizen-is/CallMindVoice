# Audio models, measurements and resource requirements

What the browser voice pipeline runs as of 26 Nov 2026, what was removed and why, what was measured,
and what a server needs for 2–3 calls at once. How a call flows: `docs/voice-architecture.md`.

## 1. Summary

| Task | Done | Evidence |
|---|---|---|
| Why clean audio sounded worse | Found and fixed: the 48→16 kHz resampler; gain, high-pass and gap-joining trim were always on | §3 |
| Remove unused heavy models | Inworld isolator (sidecar, venv, weights) removed: **1.35 GB** freed | §2 |
| Lightweight voice isolation | **Nearfield v2.3 `best`**, 2.4 MB, CPU, in the API process | §4 |
| Speech enhancement | DeepFilterNet3 evaluated: **does not help Uzbek STT here**; optional, lab only | §4.3 |
| Lab profiles | Original / Minimal STT / Voice isolation / Enhancement / Combined, each with real audio and facts | §5 |
| Live calls | Nearfield on browser turns (`VOICE_ISOLATION_BROWSER=1`), call state from the first turn; interruptions checked against the caller's voice | §6 |
| 1–3 calls | Measured on one desktop CPU; script for the server: `backend/tools/audio_bench.py` | §7 |

## 2. Model inventory

### What CallMind has now

| Model | Files | Disk | Runtime / memory | Used by | Loaded | Licence |
|---|---|---|---|---|---|---|
| Silero VAD 6.3 | `models/silero-vad/silero_vad.onnx` | 2.2 MB | onnxruntime, a few MB | server VAD, speaker-check segmentation, lab | on first use | MIT |
| Silero VAD (browser copy) | `public/voice/vendor/` (copied from `node_modules` by `scripts/copy-voice-assets.mjs`, gitignored) | 2.2 MB + 14.8 MB wasm | onnxruntime-web in a Web Worker | live browser turn-taking | when a call starts | MIT |
| TitaNet small (NVIDIA NeMo) | `models/speaker/nemo_en_titanet_small.onnx` | 38.4 MB | sherpa-onnx | speaker check, interruption check | on first use | NeMo Toolkit, Apache-2.0 |
| **Nearfield v2.3 `best`** | `models/nearfield/nearfield-v2.3-best.onnx` (+ `LICENSE`, `NOTICE`) | 2.4 MB | onnxruntime, one thread, one session shared by all calls | voice isolation (lab, live browser turns) | on first use | Apache-2.0 (code and weights) |
| Uzbek Zipformer (k2) | `models/uzbek-zipformer/*` | 69 MB | sherpa-onnx | STT engine "local" (streaming STT) | when that engine is used | unchanged, not part of this work |
| DeepFilterNet3 | **not in the repo**: optional `deep-filter` 0.5.6 executable, path in `DEEPFILTER_BIN` | 26 MB (outside the repo) | its own process, per clip | lab "enhancement" and "combined" profiles only | per request | MIT or Apache-2.0 |

All listed models load lazily; none loads at API startup. With Nearfield, TitaNet and Silero loaded,
the API process measured **208 MB** resident (§7).

### Removed (26 Nov)

| What | Where | Size | Why it could go |
|---|---|---|---|
| Inworld voice-isolator sidecar | `backend/tools/voice_isolator_sidecar.py` | 4 KB | No route imported it; replaced by Nearfield. Recoverable: `git show ca45c11:backend/tools/voice_isolator_sidecar.py` |
| Its venv and source clone (PyTorch 2.15 CPU, inworld package) | `.voice-isolator/` (gitignored, local only) | 825 MB | Used only by the sidecar |
| Its weights | `~/.cache/huggingface/hub/models--inworld--voice-isolator` | 467 MB | Downloaded on 26 Nov 09:48 by this work for the sidecar; only that folder was deleted, not the cache |
| Speaker-model candidates from the comparison | session scratch folder (ResNet34-LM, ERes2Net) | 51 MB | Lost to TitaNet (EER table in `docs/audio-pipeline.md`); never in the repo |
| Silero download copy | session scratch folder | 7 MB | Duplicate of `models/silero-vad/` |
| Nearfield `fast` weights | not committed | 2.4 MB | Same speed as `best` here and transcribed worse (§4.1) |
| Config | `VOICE_ISOLATION_{PROVIDER,URL,MODEL,DEVICE,TIMEOUT_MS,LAB_TIMEOUT_MS}`, the `isolator` launch entry, `.voice-isolator/` in `.gitignore` | — | Belonged to the sidecar |

**Disk recovered: about 1.35 GB** (825 + 467 + 51 + 7 MB). No Python package was removed from
`backend/pyproject.toml`: torch was never a backend dependency, only the sidecar venv's.

**Left alone (ownership not certain):** `~/.cache/huggingface/hub/datasets--google--fleurs` (496 MB,
Uzbek test set) and `datasets--rustam1221--uzbek-asr-benchmark-spontaneous` (161 KB). They may serve
STT benchmarking; delete them by hand if nothing else uses them.

## 3. Why clean audio sounded worse (fixed)

Traced from the uploaded file to the WAV the lab produced, one transformation at a time:

| Step | Before | Measured effect | Now |
|---|---|---|---|
| Decode (browser) | M4A/MP3 decoded at 48 kHz, WAV at its own rate, channels averaged | none audible | unchanged |
| **Resample 48→16 kHz** (server) | the streaming TTS filter (24 taps per phase) used for whole clips | **−2.3 dB at 6 kHz, −4.8 dB at 7 kHz, −6.5 dB at 7.5 kHz**; 9 kHz folded back at −14 dB, 10 kHz at −22 dB | FFT band-limit for clips: flat to 7.5 kHz (0.0 dB), nothing folded back (−160 dB); 1.1 s per 120 s clip |
| Whole pipeline at 16 kHz | the processed copy was always 16 kHz | everything above 8 kHz gone (the "phone" sound) | the listening copy keeps the original rate; only the STT copy is 16 kHz (the engines need it: several pick every third sample without a filter) |
| Gain | always on: peak-normalise up to **8×** (+18 dB) | louder noise along with the voice | off by default; when on, only clips peaking below −12 dBFS, at most +12 dB, to −3 dBFS, never turned down |
| High-pass 75 Hz | always on | −6 dB at 75 Hz, removes chest resonance of low voices | off by default (a switch) |
| Trim | cut every pause, joined the pieces with **120 ms gaps** | shortened pauses, the 2.7 s "removed" in your screenshot | off by default; when on, only silence before the first and after the last speech |
| Encode | 16-bit WAV | none | unchanged |

Live browser turns are not affected by these: `src/lib/audio.ts` resamples in the browser
(OfflineAudioContext), and its high-pass and peak gain are tuned for STT, not for listening.

## 4. Isolation and enhancement benchmark

**Method.** 10 real Uzbek speakers (`benchmarks/stt-uz`, checked transcripts), 5 caller/other pairs.
Scenes: the caller alone; another talker at the same distance (dry); another talker "across the
room" (synthetic room, RT60 0.5 s, direct-to-reverberant −3 dB) at −6 / 0 / +6 dB; the other talker
alone; fan noise 10 dB SNR; hiss 20 dB SNR; babble of 4 room talkers at 5 dB. STT: the local Uzbek
Zipformer. "Primed" = the model first heard the caller's own voice (the live design, §6). The
comparison of all configurations (§4.1–4.2) ran with one-off scripts; the shipped setup is
re-measured by `backend/tools/isolation_bench.py` (`--posts none,level,default`, `--dfn` for more),
whose "primed" uses the exact live mechanism (the call's saved state). Its run on 26 Nov:

| WER % | clean | same distance 0 dB | room −6 dB | room 0 dB | room +6 dB | fan | hiss | babble | other talker alone (room), words |
|---|---|---|---|---|---|---|---|---|---|
| Original | 18.2 | 90.9 | 52.3 | 84.1 | 93.2 | 27.3 | 20.5 | 50.0 | 52 |
| Nearfield best, none | 15.9 | 102.3 | 40.9 | 50.0 | 77.3 | 38.6 | 22.7 | 52.3 | 52 |
| Same, call state from the caller's voice | 20.5 | 111.4 | 43.2 | **45.5** | **59.1** | 45.5 | 29.5 | 47.7 | **0** (−55.9 dB) |

**How precise.** About 44 reference words per scene, so one word = 2.3 points of WER; differences
under ~7 points are noise. Read speech, synthetic rooms: real calls will differ.

### 4.1 Word error rate (%) — lower is better

| Version | clean | same-distance talker 0 dB | room talker −6 dB | room 0 dB | room +6 dB (louder) | fan | hiss | babble |
|---|---|---|---|---|---|---|---|---|
| Original | 18.2 | 90.9 | 50.0 | 84.1 | 93.2 | 29.5 | 22.7 | 52.3 |
| **Nearfield best, post none** | **15.9** | 102.3 | 40.9 | 59.1 | 81.8 | 40.9 | 25.0 | 52.3 |
| Nearfield best, post level | 18.2 | 104.5 | 40.9 | 54.5 | 79.5 | 43.2 | 22.7 | 47.7 |
| Nearfield best, post default | 18.2 | 104.5 | 38.6 | 50.0 | 70.5 | 40.9 | 25.0 | 50.0 |
| Nearfield fast, post none | 20.5 | 111.4 | 50.0 | 54.5 | 72.7 | 43.2 | 25.0 | 61.4 |
| Nearfield fast, post level | 22.7 | 106.8 | 52.3 | 59.1 | 75.0 | 45.5 | 25.0 | 52.3 |
| **Primed** best, post none | — | 97.7 | **34.1** | **40.9** | **70.5** | — | — | 59.1 |
| Primed best, post level | 20.5 | 104.5 | 34.1 | 38.6 | 65.9 | 47.7 | 31.8 | 54.5 |
| DeepFilterNet3 (no cap) | 20.5 | | | 90.9 | | 45.5 | 27.3 | 81.8 |
| DeepFilterNet3, 18 dB cap | 22.7 | | | 84.1 | | 31.8 | **15.9** | 59.1 |
| Nearfield + DFN3 (18 dB cap) | 20.5 | | | 61.4 | | 38.6 | 25.0 | 68.2 |

### 4.2 Other voices, voice quality, level

| | Other talker alone (room), words heard in 5 clips | Other talker alone (same distance) | Clean voice: 4–8 kHz band vs original | Clean voice: level change |
|---|---|---|---|---|
| Original | 52 | 55 | 0 | 0 |
| Nearfield best none, fresh | 55 (−0.8 dB) | 53 | **−0.0 dB** | −0.3 dB |
| Nearfield best level, fresh | 54 (**+8.9 dB**: levelling lifts it) | 55 | −0.5 dB | +3.2 dB |
| Nearfield best default, fresh | 57 | 55 | **−4.2 dB** (the duller sound) | +3.2 dB |
| **Primed** best none | **0 (−52.7 dB)** | 57 | | |
| DeepFilterNet3 | 46 (−5.9 dB) | | 0 | −0.2 dB |

No version clipped (0 samples at full scale).

### 4.3 What this means

- **Choice: Nearfield `best`, post `none`.** It left clean speech as it was (WER 18.2 → 15.9, top
  band unchanged, level unchanged). "default" softened the top end by 4.2 dB — the "less natural"
  sound; "level" pumped a lone background voice up by 9 dB. `fast` ran at the same speed here and
  transcribed worse, so only `best` is shipped.
- **It works on voices from further away, not on voices at the same distance.** A colleague across
  the room: 84 → 59% WER, 41% once the call has heard the caller, and a colleague talking alone after
  the caller's first turn is silenced (0 words). A second voice at the same distance (two people at
  one headset or phone) is not separated at all; that is what the speaker check is for (§6).
- **Noise: it made the fan scene worse** (29.5 → 40.9%; 27.3 → 38.6 / 45.5% in the re-run). Steady
  low noise at 10 dB SNR loses words.
  This is why live isolation is a switch, not a default for production (§8).
- **DeepFilterNet3 did not help Uzbek STT**: worse with fan noise and much worse with babble
  (52 → 82%); only hiss improved, with the 18 dB cap. After Nearfield it made things worse too. It
  does not remove voices. Kept as an optional lab profile (`DEEPFILTER_BIN`), not used live.
- **Hush and VoxLock were not installed.** Hush: PyTorch, 8 MB, the GitHub licence field reads
  "NOASSERTION" though its README says Apache-2.0 (needs checking before any use). VoxLock: 74 MB
  int8 model, 0.6–1.1 CPU cores per call, passes audio through until it has heard 3 s of the caller.
  Nearfield met the requirements, so the heavier candidates were not needed.
- **Speaker check on isolated audio** (TitaNet, 0.8 s clips): caller's lowest score 0.40 (0.37 on
  the raw voice), other speakers' highest 0.50 (0.60 raw): isolation first is no worse for it.

## 5. The Audio Processing Lab (For developers ▸ STT)

Profiles, in Uzbek on the page: **Asl audio**, **Minimal STT**, **Ovozni ajratish**, **Shovqinni
tozalash**, **Birlashtirilgan**. One run processes all of them; for each the page shows sample rate
(listening copy → STT copy), duration, peak, RMS, clipping, gain, processing time, the model that
actually ran, and whether isolation / enhancement ran. Every play button plays that version's real
WAV, and switching version keeps the playhead. The selected profile also has every stage's audio
("after format conversion", "after high-pass", "after gain", "after voice isolation", "after
enhancement", "STT-ready"). A profile whose model is missing shows "not configured" with the reason
and is never replaced by something else. Before/after STT: the original at its own rate (true
bypass) against the selected version's STT copy; WER/CER only with a human reference.

## 6. Live browser calls

1. **Turn-taking** in the browser is unchanged: Silero in a Web Worker, the turn gate, turn ids,
   echo guard, strict ignoring of the mic while the agent thinks.
2. **Voice isolation** (`VOICE_ISOLATION_BROWSER=1`): every turn goes through Nearfield before the
   speaker check and STT. The call keeps the model's state from the end of its first turn (~130 KB in
   memory, dropped when the call ends or after 30 min) and starts later turns from it, so the model
   knows who the caller is: that is the "primed" row above. One model session for all calls.
3. **Speaker check** (`SPEAKER_CHECK=browser`): unchanged, now on the isolated audio.
4. **Interruptions are checked.** When someone talks over the agent and the call already has a
   voiceprint, the agent is turned down (not stopped) and the first 0.8 s goes to
   `POST /api/playground/verify`. Only a confident "not the caller" (score below 0.30) keeps the
   agent talking; anything uncertain stops it as before. On 0.8 s clips of the 10 speakers: the
   caller was **never** held back (0 of 68); other people were held back in 75% of clips (1032 of
   1368), 14% passed as the caller, 11% too short to judge. The agent stops 0.8–1.5 s after the
   interruption starts instead of 0.3 s (it is quiet meanwhile). Playground only so far.
5. **Latency.** Turns are still sent whole when the caller stops. Nearfield adds ~0.15 s per second
   of speech (§7); the prefetch at 0.35 s of silence hides about 0.75 s of it. Streaming isolation
   while the caller speaks needs a streaming transport (not built; §7 shows it would keep up).

## 7. Resources: 1, 2 and 3 calls (measured)

Machine: Intel Core i5-14400 (10 cores / 16 threads), 23.7 GB RAM, Windows 11, Python 3.12,
onnxruntime 1.32, no GPU. `backend/tools/audio_bench.py`, Nearfield `best` / post `none`.

**Per turn as live calls run today** (isolation from the call's state + speaker check, ~6 s phrases,
8 per call, all calls finishing phrases at the same moment — the worst case):

| Calls | Latency p50 | p95 | max | Real-time factor p50 | CPU cores busy |
|---|---|---|---|---|---|
| 1 | 0.90 s | 1.18 s | 1.22 s | 0.15 | 1.0 |
| 2 | 1.00 s | 1.37 s | 1.65 s | 0.16 | 1.9 |
| 3 | 1.11 s | 1.68 s | 1.82 s | 0.18 | 2.9 |

The CPU column is for back-to-back phrases; in a real call the caller speaks perhaps half the time,
so the average is far lower (~0.1 core per call), but the peak is one core per call finishing a phrase.

**Streaming** (20 ms chunks at real-time pace, 20 s per call):

| Calls | Per chunk p50 | p99 | max | Late chunks | CPU cores |
|---|---|---|---|---|---|
| 1 | 6.7 ms | 10.6 ms | 11.5 ms | 0 of 1000 | 0.33 |
| 2 | 5.2 ms | 8.1 ms | 11.3 ms | 0 of 2000 | 0.48 |
| 3 | 5.3 ms | 8.3 ms | 10.6 ms | 0 of 3000 | 0.76 |

**Fast and slow cores.** The i5-14400 has 6 fast and 4 slow cores; one Nearfield thread runs at
0.14 s per second of audio on a fast core and up to 0.35 s on a slow one, depending on where Windows
puts it. The tables above ran on fast cores. Server CPUs with one kind of core don't vary like this.

**The lab** runs all five profiles of a file at once and computes each model once. A 59 s, 48 kHz
file took 24 s in the browser (it took over 45 s one profile after another). The site's proxy now
waits up to 180 s for the API (`proxyTimeout` in `next.config.ts`); at the 30 s default, a minute-long
file failed with HTTP 500.

**Memory:** 48 MB at start, **208 MB** with the three models loaded, **478 MB peak** after the
3-call runs (onnxruntime and sherpa-onnx keep per-thread buffers). The call state itself is ~130 KB.
**Disk:** Nearfield 2.4 MB, TitaNet 38.4 MB, Silero 2.1 MB.

### Requirements

| | Minimum (local, 1 call) | Recommended (production, 2–3 calls) |
|---|---|---|
| CPU | 2 cores / 4 threads, x86-64 with AVX2 | **4 vCPUs** dedicated to the API (3 calls can each need a core at the same moment, plus the web app) |
| RAM for the audio stages | 512 MB | **1 GB** headroom on top of the API's usual use |
| Disk | 45 MB of models (+ 17 MB browser runtime copied at build) | same |
| GPU | none | **none needed.** No GPU path was tested; the shared GPU stays free |

Not measured: the production server itself (different CPU), and these stages together with STT,
LLM and TTS traffic in one process. Run the script on the server:

```bash
cd ~/callmind/backend
.venv/bin/pip install -e ".[vad,zipformer]"     # onnxruntime + sherpa-onnx
.venv/bin/python tools/audio_bench.py --json /tmp/audio-bench.json
```

Production `.env` for the full live setup: `VOICE_ISOLATION_BROWSER=1`, `SPEAKER_CHECK=browser`
(Nearfield and the speaker models are already in the repository). Restart `callmind.service` after
installing (a restart is the operator's).

## 8. Implemented, tested, and still to validate

| | Status |
|---|---|
| Clip resampler, conservative gain, edge-only trim, profiles, honest stage status | implemented, unit-tested (`backend/tests/test_audio_pipeline.py`) |
| Nearfield in process, call state, failure fallback | implemented, tested with the real model on real voices |
| Interruption check (`speaker.verify`, `/playground/verify`, the hook's duck-and-check) | implemented; server part tested on real voices; the browser flow type-checks but **was not tried with a microphone** |
| Lab UI | checked in the browser: all five profiles ran, no sideways scrolling at desktop width |
| Benchmarks | synthetic mixtures of real read speech; local Zipformer only |
| **Needs real recordings** | iPhone and headset recordings, Russian and Uzbek/Russian mixing, real offices, two people at one phone, fan and street noise; blind A/B listening was not done |
| **Needs a decision** | whether production turns on `VOICE_ISOLATION_BROWSER` given the fan-noise result; whether the demos get the interruption check too |
| Phone line | out of scope (unchanged) |
