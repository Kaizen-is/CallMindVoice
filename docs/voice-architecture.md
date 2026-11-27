# Browser voice calls: architecture, what was added, constraints

How a caller's voice travels through a browser call (Playground, bank demo, logistics demo) as
of 26 Nov 2026, what was added on 25–26 Nov, and the limits that still apply.
Measurements and history: `docs/audio-pipeline.md`. One-page tool list: `docs/audio-technologies.md`.
Models, benchmarks and server sizing: `docs/audio-resource-requirements.md`.
The phone line is out of scope for now (section 6).

## 1. The two problems and what answers each

| Problem | Answered by | Where |
|---|---|---|
| **B. Background speech becomes a turn** (while the agent thinks, in pauses, as fake interruptions) | Turn gating + Silero speech detection in the browser | `src/hooks/use-voice-session.ts`, `src/lib/voice/` |
| **A. A colleague's words get transcribed with the caller's** | Nearfield voice isolation, then the speaker check, on the server before STT | `backend/app/audio/{nearfield,isolation,speaker}.py` |
| A colleague's voice stops the agent | The server checks an interruption against the caller's voice first | `/api/playground/verify`, `use-voice-session.ts` |
| Seeing what really reaches STT | Audio Processing Lab on "Nutqni matnga" | `src/app/app/dev/stt/`, `/api/audio/*` |

## 2. The flow of one turn

```mermaid
flowchart TD
  mic["Microphone<br/>getUserMedia: echo cancel, noise suppr., auto gain"] --> ctx["AudioContext"]
  ctx --> an["Analyser (UI thread, every frame)<br/>level, echo guard, caller-level gate"]
  ctx --> wk["AudioWorklet (audio thread)<br/>16 kHz, 32 ms frames"]
  wk -- MessagePort --> sil["Web Worker<br/>Silero VAD on onnxruntime-web"]
  sil -- "speech probability" --> hook["Voice hook: turn decisions<br/>start / continue / end / interrupt"]
  an --> hook
  ctx --> rec["MediaRecorder (one per phrase)"]
  hook -- "phrase finished (turn id)" --> rec
  rec --> wav["audio.ts: decode, 75 Hz high-pass,<br/>16 kHz, gain ≤ 8x, trim → WAV"]
  wav -- "POST /api/playground/turn" --> prep["prepare_live()<br/>Nearfield isolation (VOICE_ISOLATION_BROWSER)"]
  prep --> spk["Speaker check<br/>mute other voices (SPEAKER_CHECK=browser)"]
  spk --> stt["transcribe(): CleanVoice if set, then the STT engine"]
  stt --> llm["Turn engine (LLM, knowledge)"] --> tts["TTS stream → browser plays it"]
  tts -- "agent speaking: interruptions watched" --> hook
  hook -- "interruption: agent turned down, POST /api/playground/verify" --> spk
```

### 2.1 In the browser

1. **Capture.** One mic stream per call with the browser's echo cancellation, noise suppression and
   auto gain. Two taps on it:
   - an **analyser** read every animation frame (level, echo estimate);
   - an **AudioWorklet** (`public/voice/vad-capture.worklet.js`) that downsamples to 16 kHz and sends
     512-sample (32 ms) frames over a MessagePort straight to a **Web Worker**
     (`public/voice/vad.worker.mjs`) running **Silero VAD** on onnxruntime-web. The page only
     receives a speech probability per frame (`src/lib/voice/neural-vad.ts`). Neural inference
     never runs on the UI thread.
2. **Turn decisions** (`use-voice-session.ts` with `src/lib/voice/turn-gate.ts`):

   | Moment | Rule |
   |---|---|
   | Start | A loud frame, not much quieter than the caller's own learned level, starts recording (so the first syllable is kept). It becomes a turn once it has lasted 250 ms and Silero has heard speech in it. Loud sound Silero never confirms within 0.9 s is dropped (`not_speech`). |
   | Continue | The caller "still speaks" only while Silero hears speech and the level matches the caller, so typing or a quieter colleague in the pause can't hold the turn open or be glued on. |
   | End | 1.1 s without caller speech. After 0.35 s the phrase is already sent ahead ("prefetch") so STT starts early. |
   | While thinking | The mic is ignored: no recording, no new turn. |
   | Interrupt the agent | 320 ms of Silero speech that is louder than the agent's predicted echo and at least half the caller's level. Once the server knows the caller's voice, the agent is first turned down and the first 0.8 s is checked (`/api/playground/verify`): only a confident "not the caller" lets the agent go on (Playground). The browser's own fallback voice can't be interrupted (no echo reference). |
   | After the agent | A 450 ms guard so the agent's last syllable and the room don't open a turn. |

   **Guarded start (Playground, 27 Nov):** until the caller has made a turn, room talk must not
   become the call's first phrase, from which the caller's voice and level are learned (a
   colleague heard first would then be "the caller"). So nothing interrupts the agent's opening
   before the caller has spoken (`before_first_phrase`), and a first phrase must reach 6x the
   room's noise floor and 0.03 RMS (`first_phrase_bar`; a voice at the microphone is ~0.05-0.07
   with the browser's gain control). `GUARDED_START` in `turn-gate.ts`; the demos keep the old gate.
   Each phrase gets a **turn id**; it is submitted once (`TurnLedger`), and results of older turns
   are dropped. When Silero isn't live (loading, failed, or stalled for 250 ms) the energy rules
   decide alone.
3. **Recording to WAV** (`src/lib/audio.ts`): WebM/Opus → decode → 75 Hz high-pass → 16 kHz mono →
   peak gain up to 8x → silence trimmed (150 ms padding) → 16-bit WAV.

### 2.2 On the server

4. **`prepare_live(audio, "browser", call_id)`** (`backend/app/audio/pipeline.py`): with
   `VOICE_ISOLATION_BROWSER=1` the phrase goes through **Nearfield** (16 kHz, in the API process,
   ~0.15 s per second of speech on one CPU thread). The call keeps the model's state from the end
   of its first turn and starts later turns from it, so the model knows the caller is the near
   voice; a colleague across the room is turned down, and one talking alone is silenced. With the
   flag off the audio passes unchanged. `SERVER_VAD` can add trimming of the edges (off).
   - **Isolated while spoken (27 Nov):** with isolation on (the call's first event says
     `voiceIsolation: true`) the page also streams each phrase to `POST /api/playground/listen`
     while the caller speaks: 16 kHz PCM from its own AudioWorklet (`pcm16k-capture.worklet.js`,
     a real low-pass, not the VAD's boxcar), quarter-second pieces, from 300 ms before the phrase
     starts (`src/lib/voice/phrase-stream.ts`). The server isolates each piece as it arrives
     (`backend/app/audio/live_isolation.py`, same model and call state as a clip; the output is the
     same to 1e-4). The turn (and the prefetch at a pause) names the phrase (`phraseSeq`,
     `phraseSamples`), and `prepare_streamed` only computes the model's last ~50 ms. Measured on
     the local API at real-time pace: isolation's wait after speech 860-1220 ms → 17-19 ms, the
     phrase heard after 1.43 s → 0.30 s (median). Any lost piece, gap, or missing phrase: the
     turn's uploaded WAV goes through `prepare_live` as before. The level reference of the
     background check is kept per source (stream vs uploaded clip, which the browser levels up to 8x).
5. **Speaker check** (`backend/app/audio/speaker.py`, when `SPEAKER_CHECK=browser`):
   - The phrase is split into speech pieces (server Silero, else the energy VAD).
   - **First turn of the call:** the longest piece defines the caller; pieces that agree are
     enrolled into the caller's voiceprint (TitaNet small). Nothing is muted.
   - **Later turns:** each piece of 0.8 s or more is scored against the voiceprint (cosine). Below
     0.40 it is muted; shorter pieces follow their nearest scored neighbour. If no piece is the
     caller, the phrase becomes silence, so STT hears nothing and no LLM turn starts.
   - Clear matches refresh the voiceprint slowly.
   - A phrase of short pieces only ("yaxshi", "yoki") is scored as a whole (0.5 s of speech or
     more) and muted only when clearly someone else (score below threshold - 0.10).
   - Background level check (with isolation on): the first phrase sets the caller's voice level
     after isolation. A later phrase whose voice is 15 dB or more below it
     (`VOICE_ISOLATION_BACKGROUND_DB`) is the room, so STT hears nothing. Measured on short words
     (0.4-1 s): background removed 26% → 73%, the caller's own short words 1 of 90 removed.
   - A prefetch (the phrase sent ahead at a pause) runs isolation and the speaker check in full but
     changes no call state: what it would learn (the voiceprint, a refresh, the isolation snapshot,
     the decision shown) is held (`app/audio/callstate.py`) and applied only when the turn uses
     that very prefetch. A prefix holding a colleague's words is never learned as the caller.
   - The decision (pieces, scores, kept/muted time) goes back to the page with the `heard` event
     and shows in the Playground debug view.
6. **STT:** `transcribe(clean=True)` → CleanVoice noise suppression if `DENOISE_URL` is set → the
   chosen engine. Then the turn engine and the streamed TTS reply, unchanged.

### 2.3 Audio Processing Lab (For developers ▸ STT)

`POST /api/audio/process` runs the same stages on an uploaded or recorded file at its own sample
rate: high-pass, gain, noise suppression, voice isolation, resample, VAD, trim. Each stage reports
`ran / bypassed / disabled / unavailable / failed`, and the page shows original vs processed
waveforms, every stage's audio, timings, and an explicit before/after transcription.
Clips live in server memory for 15 minutes, owner only.

## 3. What was added (25–26 Nov)

| Piece | What it is | Files |
|---|---|---|
| Turn gating (browser) | Caller-level gate, voice-shape check, turn ids, one submission per phrase, live-transcript reset | `src/lib/voice/turn-gate.ts`, `use-voice-session.ts` |
| Silero VAD in the browser | AudioWorklet → Web Worker → onnxruntime-web, 1.9 ms per 32 ms frame | `public/voice/*`, `src/lib/voice/neural-vad.ts`, `scripts/copy-voice-assets.mjs` |
| Silero VAD on the server | onnxruntime, for the lab, server VAD and the speaker check | `backend/app/audio/vad.py`, `models/silero-vad/` |
| Speaker check | Per-call voiceprint from the first turn, other voices muted before STT | `backend/app/audio/speaker.py`, `models/speaker/` |
| Preprocessing pipeline | Stages with honest status, flags for live use | `backend/app/audio/{pipeline,dsp,types,isolation,store}.py` |
| Voice isolation (Nearfield, 26 Nov) | In process, CPU, call state from the first turn; replaced the Inworld sidecar (removed) | `backend/app/audio/{nearfield,isolation}.py`, `models/nearfield/` |
| Isolated while spoken (27 Nov) | Phrases streamed to the server as spoken, isolated piece by piece | `live_isolation.py`, `/api/playground/listen`, `phrase-stream.ts`, `pcm16k-capture.worklet.js` |
| Interruption check (26 Nov) | Agent turned down, interruption checked against the caller's voice | `speaker.verify`, `/api/playground/verify`, `use-voice-session.ts`, `voice-out.ts` |
| Lab profiles (26 Nov) | Original / Minimal STT / Isolation / Enhancement / Combined, native-rate listening copies | `backend/app/routers/audio_lab.py`, `audio-lab.tsx` |
| Audio Processing Lab | Waveforms, stages, metrics, before/after STT | `src/app/app/dev/stt/audio-lab.tsx`, `backend/app/routers/audio_lab.py` |
| Live debug view | `?voiceDebug=1` on the Playground | `src/components/console/voice-debug-panel.tsx` |
| Lab call simulation (27 Nov) | A file played as a live call: first phrase learned, each later phrase through isolation from the call state, the background check and the speaker check; what the agent hears, per phrase | `backend/app/audio/simulation.py`, `/api/audio/simulate`, `call-simulation.tsx` |
| Tests | Browser: 23 (`npm test`); backend: bridge turns, pipeline, speaker check, real Silero and real voices | `tests/web/`, `backend/tests/test_{audio_pipeline,speaker_check,bridge_turns}.py` |

## 4. Settings

| Variable | Default | Effect |
|---|---|---|
| `SPEAKER_CHECK` | `off` | `browser`: run the speaker check on browser turns |
| `SPEAKER_CHECK_THRESHOLD` | `0.40` | Lower keeps more (fewer caller words lost), higher mutes more |
| `SPEAKER_MODEL` | repo model | Another TitaNet-style ONNX file, or `off` |
| `SILERO_VAD_MODEL` | repo model | Server Silero; `off` disables it |
| `SERVER_VAD` | `off` | `energy` / `silero`: also trim live turns on the server |
| `VOICE_ISOLATION_BROWSER` | `0` | `1`: Nearfield on live browser turns |
| `NEARFIELD_POST` / `NEARFIELD_MODEL` | `none` / repo model | Post-processing (`none`, `level`, `default`); another weights file or `off` |
| `DEEPFILTER_BIN` | unset | The DeepFilterNet3 executable for the lab's enhancement profiles |
| `AUDIO_LAB` | `1` | `0` hides the lab |
| URL `?vad=energy` | — | This page uses the energy VAD only |
| URL `?voiceDebug=1` / `0` | off | Show / hide the Playground debug view |

## 5. Constraints and limits

**Who is speaking**
- Nothing *proves* who the caller is. The speaker check trusts the **first turn**: if a colleague
  speaks first and longest, their voice is learned instead. That first turn itself is not filtered.
- Two people speaking **at the same instant** fall into one piece for the speaker check. Nearfield
  turns down the further one under the caller (about 16 dB, not gone) but cannot separate two
  voices at the **same distance** (two people at one phone).
- Pieces shorter than 0.8 s ("ha", "yo'q") can't be scored alone and follow their neighbour.
- The threshold was calibrated on 10 benchmark speakers, each on their **own microphone**. Two
  people at one mic in one room will score closer; tune `SPEAKER_CHECK_THRESHOLD` with real office
  recordings.
- **Not authentication.** Voiceprints live in memory for one call (30 min at most), are never
  stored or reused, and must never decide anything about identity or access.

**Interruptions**
- An interruption is checked against the caller's voice only once a voiceprint exists (from the
  second turn on) and only in the Playground. Anything uncertain stops the agent as before; a
  colleague is held back in about 3 of 4 cases (0.8 s clips, 10 speakers). The agent now stops
  0.8–1.5 s after the interruption starts (turned down meanwhile) instead of 0.3 s.
- Silero hears the agent's own echo as speech too; the echo guard (loudness against what is being
  played) is what keeps the agent from interrupting itself.

**Voice isolation**
- Nearfield keeps the **nearest** voice. A voice that speaks before the caller in the first turn is
  let through until the caller starts. It made a steady fan-noise scene worse (27% → 39% word
  errors), so production should switch it on only after trying it with real office recordings.
- It runs while the caller speaks (streamed phrases), so it adds ~20-40 ms after the phrase. It
  still costs the same CPU (0.15-0.35 s per second of speech on one thread), and the page sends
  four small requests a second while someone speaks. Interruption checks still send their clip.
- DeepFilterNet3 (noise reduction) did not help Uzbek STT and is lab only.

**Speech detection**
- Silero detects speech, not *whose* speech.
- The browser downloads a 14.8 MB WebAssembly runtime on the first call (then cached). Browsers
  without AudioWorklet / module workers fall back to the energy VAD.

**Cost and speed**
- Browser Silero: 1.9 ms per 32 ms frame, in a worker. Speaker check: about 11 ms per second of
  speech plus segmentation; the exact time per phrase is in the debug view.
- Nearfield + speaker check for 1 / 2 / 3 calls finishing a 6 s phrase at the same moment: 0.9 /
  1.0 / 1.1 s median on an i5-14400, 208 MB with the models loaded, 478 MB peak; no GPU
  (`docs/audio-resource-requirements.md` §7; `backend/tools/audio_bench.py` measures a server).
- The BRB TTS/STT proxy allows 20 requests per minute per endpoint (`docs/brb-speech-api.md`):
  about one live call at a time with BRB engines.

**Deployment**
- The production server needs `onnxruntime` (Silero and Nearfield, `pip install -e ".[vad]"`) and
  `sherpa-onnx` (speaker check, already the `zipformer` extra), and `SPEAKER_CHECK=browser` /
  `VOICE_ISOLATION_BROWSER=1` in its `.env`. None of this is installed or verified on the server yet.
- The models are in the repository: Silero 2.2 MB (MIT), TitaNet small 40 MB (NeMo Toolkit licence,
  Apache-2.0), Nearfield v2.3 best 2.4 MB (Apache-2.0).
- `npm run dev` / `npm run build` copy the browser runtime and model into `public/voice/vendor/`.

**Not measured yet**
- Everything was tested on benchmark recordings, generated mixtures and the code's own tests. Real
  office calls (two people at one desk, Uzbek/Russian mixing, phone headsets) still need to be
  recorded and checked in the lab and the debug view.

## 6. The phone line (not in scope now)

`telephony-bridge/bridge.py` has the same turn states (caller audio ignored while the agent thinks,
interruptions only while it speaks, a 200 ms re-arm), but production still runs `bridge.mjs`, which
has none of this. The speaker check and Silero are not used on phone calls.
