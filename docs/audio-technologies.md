# Audio technologies (added 25 Nov 2026)

A short guide. Details, measurements and limits: `docs/audio-pipeline.md`.

## Silero VAD — speech detection

- **What:** a small neural network (2.2 MB, MIT licence) that tells speech from
  non-speech. It ignores keyboard typing, clicks and fan noise, which the old
  energy-based detector counted as speech.
- **Where:** `models/silero-vad/silero_vad.onnx`, code in `backend/app/audio/vad.py`.
- **Needs:** `onnxruntime` — in `backend/`: `pip install -e ".[vad]"`.
- **Settings:** used automatically when onnxruntime is installed.
  `SILERO_VAD_MODEL=off` turns it off; `SERVER_VAD=silero` also applies it to live calls.
- **Speed:** about 87 s of audio in 0.24 s on one CPU thread.
- **Live browser calls:** also runs in the browser during calls (AudioWorklet + Web Worker,
  onnxruntime-web), so typing, clicks and fans cannot start, stretch or interrupt a turn.
  `?vad=energy` turns it off for a page; `?voiceDebug=1` shows it working.
- **Limit:** detects speech, not *whose* speech.

## onnxruntime / onnxruntime-web

- **What:** runs neural models without PyTorch: `onnxruntime` on the server (Python),
  `onnxruntime-web` in the browser (WebAssembly, 14.8 MB, cached after the first call).
- **Used for:** Silero VAD (server and browser) and Nearfield (server).

## Nearfield v2.3 — turning down the voices further away (26 Nov)

- **What:** a small recurrent network (2.4 MB, Apache-2.0, Ground State Foundry) that keeps the
  voice nearest the microphone and turns down people talking further away, and noise. 16 kHz,
  causal, 80 ms delay (`best` weights). It decides "the caller is the nearest voice heard so far",
  so each call keeps the model's state from its first turn.
- **Where:** in the API process: `backend/app/audio/nearfield.py` (adapted runtime, one shared
  onnxruntime session) and `isolation.py`; weights `models/nearfield/nearfield-v2.3-best.onnx`.
- **Needs:** `onnxruntime` only (the `vad` extra). No GPU, no PyTorch.
- **Speed:** 0.14 s of CPU per second of audio on one thread (i5-14400); 3 calls at once fit easily.
- **Measured** (10 Uzbek speakers, `docs/audio-resource-requirements.md`): a colleague across the
  room at equal loudness 84% → 46% word errors once the call knows the caller; a colleague talking
  alone after that is silenced; clean speech unchanged. **Not** separated: a second voice at the same
  distance; steady fan noise got worse (27% → 39%).
- **Settings:** `VOICE_ISOLATION_BROWSER=1` (live browser turns), `NEARFIELD_POST=none` (default),
  `NEARFIELD_MODEL=off` to disable. The lab's "Ovozni ajratish" profile runs it on any file.

## DeepFilterNet3 — noise reduction (lab only)

- **What:** speech enhancement at 48 kHz (MIT or Apache-2.0). Removes noise, not voices.
- **Where:** its official `deep-filter` executable, outside the repository; `DEEPFILTER_BIN` points
  at it. Lab profiles "Shovqinni tozalash" and "Birlashtirilgan".
- **Measured:** did not help Uzbek STT (babble 52% → 82%, fan worse; only hiss better with the
  18 dB cap), so live calls do not use it.

The Inworld voice-isolator sidecar (PyTorch, ~490 MB of weights, 6.6× slower than real time on a
CPU) was removed on 26 Nov; what was removed: `docs/audio-resource-requirements.md` §2.

## Speaker check — the caller's voice, not the loudest one

- **What:** learns the caller's voice from their own first turn (no voice memo) and mutes
  pieces of later phrases spoken by someone else, before speech recognition. Unlike voice
  isolation it asks *who* speaks, so a louder colleague does not win. CPU only, ~11 ms per
  second of audio. It also checks interruptions: a colleague talking over the agent only turns
  it down (`POST /api/playground/verify`).
- **Model:** NVIDIA NeMo TitaNet small (40 MB, NeMo Toolkit licence, Apache-2.0), on sherpa-onnx:
  `models/speaker/nemo_en_titanet_small.onnx`; code `backend/app/audio/speaker.py`.
- **Accuracy (10 Uzbek speakers, 1 s pieces):** caller lowest score 0.47, others highest 0.52;
  at the 0.40 threshold no caller speech muted, ~3% of other-voice pieces kept.
- **Settings:** `SPEAKER_CHECK=browser` (off by default), `SPEAKER_CHECK_THRESHOLD=0.40`.
  The Playground debug view (`?voiceDebug=1`) shows each phrase's pieces and scores.
- **Limits:** the first turn only enrolls (nothing muted yet); two people speaking at the same
  instant fall in one piece, kept or muted whole; pieces under 0.8 s follow their neighbour;
  the voiceprint lives in memory for the call only. **Not authentication.**

## Turn gating — no turns from background speech

- **Phone** (`telephony-bridge/bridge.py`): while the agent is thinking, the line is
  ignored; interrupting works only while the agent speaks; 200 ms pause after each
  reply (`VAD_REARM_MS`). `VAD_BARGE_WHILE_THINKING=1` restores the old behaviour.
  Production still runs `bridge.mjs` until the switch.
- **Browser** (`src/lib/voice/turn-gate.ts`): learns the caller's voice level and rejects
  much quieter voices; only voice-like sound can interrupt the agent; each phrase is sent
  once. Debug view: add `?voiceDebug=1` to the Playground address.

## Audio Processing Lab

- **Where:** For developers ▸ STT ("Nutqni matnga"), below the normal transcription.
- **Shows:** five profiles (original, minimal STT, voice isolation, noise reduction, combined)
  with each version's real audio and facts (rate, peak, RMS, clipping, gain, time, model),
  playback after every stage, and a before/after comparison with the chosen STT model
  (two requests, only when you press the button).
- **API:** `GET /api/audio/capabilities`, `POST /api/audio/process`, `GET /api/audio/clip/{token}`.

## Not added (checked)

- **Krisp VIVA:** needs access through the Krisp developer portal.
- **NVIDIA Speaker Focus:** needs an NVIDIA GPU; early access.
