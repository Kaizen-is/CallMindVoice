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
- **Used for:** Silero VAD.

## Inworld voice-isolator — suppressing other voices

- **What:** a neural network (Apache-2.0, 48 kHz) that keeps the main voice and
  suppresses others. It keeps the **loudest** voice; it does not know who the caller is.
- **Where:** a separate service, `backend/tools/voice_isolator_sidecar.py`; the backend
  calls it at `VOICE_ISOLATION_URL`.
- **Needs:** PyTorch and the model weights (about 490 MB, downloaded from Hugging Face on first
  start, checksum-checked). Setup steps: top of `backend/tools/voice_isolator_sidecar.py`.
- **Status:** installed and measured on the dev PC (26 Nov, `.voice-isolator/`). Word errors
  with a quieter second voice fell from 68% to 32%; no harm to a lone caller; a *louder*
  second voice wins; a second voice alone is not removed. **6.6× slower than real time on a
  CPU**: live calls need an NVIDIA GPU. Results: `docs/audio-pipeline.md`.
- **Settings:** `VOICE_ISOLATION_URL`, `VOICE_ISOLATION_BROWSER=1` / `VOICE_ISOLATION_PHONE=1`
  for live calls, `VOICE_ISOLATION_FALLBACK=original|reject`.

## Speaker check — the caller's voice, not the loudest one

- **What:** learns the caller's voice from their own first turn (no voice memo) and mutes
  pieces of later phrases spoken by someone else, before speech recognition. Unlike voice
  isolation it asks *who* speaks, so a louder colleague does not win. CPU only, ~11 ms per
  second of audio.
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
- **Shows:** original and processed waveforms, playback of every stage, the exact audio
  sent to STT, timings, and a before/after comparison with the chosen STT model
  (two requests, only when you press the button).
- **API:** `GET /api/audio/capabilities`, `POST /api/audio/process`, `GET /api/audio/clip/{token}`.

## Not added (checked)

- **Krisp VIVA:** needs access through the Krisp developer portal.
- **NVIDIA Speaker Focus:** needs an NVIDIA GPU; early access.
