# Audio pipeline, turn gating and the Audio Processing Lab

What happens to a caller's voice between the microphone (or phone line) and the
speech recogniser, what was wrong with it, what changed on 25 Nov 2026, and
what is still open. Read with `docs/brb-speech-api.md` (the STT/TTS services).

## 1. The audio paths (as found in the code)

| Path | Capture | Format to the server | VAD / endpointing | Where STT runs |
|---|---|---|---|---|
| Playground call, bank demo, logistics demo (hands-free) | `use-voice-session.ts`: one `getUserMedia` stream with browser AEC + NS + AGC; a `MediaRecorder` per utterance | `src/lib/audio.ts`: WebM/Opus → decoded, **75 Hz high-pass + resample to 16 kHz mono** (OfflineAudioContext), peak gain up to 8×, silence trimmed (150 ms padding), WAV | Browser, energy: noise floor over 300 ms, speech ≥ 3× floor for 250 ms, end after 1100 ms quiet (800 ms until 25 Nov), an early "speculative" upload after 350 ms, max 30 s | Server: `playground_voice.heard_in` / `demo.heard_in` → `stt.transcribe(clean=True)` (CleanVoice if `DENOISE_URL`, then the engine) |
| Playground with a streaming model (Zipformer, live Scribe/Gemini) | as above **plus a second mic stream** (`use-live-transcript.ts`) streamed to `/api/speech/live` | text when the stream has it, plus the WAV. With voice isolation or the speaker check on, the call's `call` event says `voiceFilter: true`: the page then does not stream and the server transcribes the filtered WAV (the live words come from the raw microphone, colleagues included) | same browser VAD decides when the phrase ends | streaming sidecar (WAV with `voiceFilter`); WAV fallback |
| Push-to-talk (STT page "Yozib olish", Playground text-mode mic) | `startRecording()` with AEC **off**, NS **off**, AGC on | same `audio.ts` 16 kHz WAV | none (button) | `/api/speech/stt` or `/api/models/stt` |
| STT page uploads | file → browser decode → 16 kHz WAV (no filter, no gain) | WAV | none | `/api/speech/stt` |
| Phone (Asterisk AudioSocket) | `telephony-bridge/bridge.py` (prod still runs `bridge.mjs`): 8 kHz 16-bit mono, 20 ms frames, inbound only (the media path already separates caller and agent audio) | 8 kHz WAV of the utterance | Bridge, energy: floor tracked when idle, speech ≥ 3.5× floor, end after 350 ms, 200 ms preroll, min 200 ms voiced, max 15 s; barge-in ≥ 5× floor for 240 ms | `/api/telephony/bridge/turn` → `stt.transcribe(clean=True)` |

Overlap: the browser has one turn in flight at a time (a new one aborts the
previous request, sequence-numbered); the server answers a second concurrent
turn of one call with 409. While a browser turn is in "processing" the hook's
VAD ignores the mic entirely. CleanVoice (`DENOISE_URL`, off locally) is
**noise** suppression only, with a 3 s timeout and an SNR threshold of 30 dB; it
does not remove other people's voices.

## 2. Root causes of the two problems

**Background speech becoming a turn while the agent is thinking (problem B).**

1. *Phone, the main cause.* The bridge treated any caller audio during a turn
   ("the agent is talking **or thinking**") as a possible barge-in. Loud
   background speech for 240 ms while the answer was still being generated
   **cancelled the caller's real turn** (its STT/LLM request was aborted) and
   became the next utterance itself.
2. *Phone, a race.* The turn object was created inside the spawned task, one
   event-loop step after the utterance ended; frames already in the TCP buffer
   in that gap could start a second utterance.
3. *Phone, stale audio.* Frames gathered during the turn stayed in the preroll
   and were glued to the start of the next utterance.
4. *Browser, end of phrase.* During the end-of-phrase wait (800 ms then, 1100 ms now), anything
   above 0.7 × the start threshold counted as "the caller went on", so a
   quieter voice in the room was **appended to the caller's phrase**.
5. *Browser, while the agent speaks.* A barge-in needed only 320 ms of energy
   above the echo-adjusted threshold: a nearby person could interrupt the agent
   and become the next turn.
6. *Browser, streaming STT.* The live transcript collected room talk between
   turns and sent it with the next phrase (it was only reset when a turn
   started/ended).

**Competing speakers (problem A).** Nothing in any path separated voices: the
only "cleaning" is CleanVoice (noise) and the browser's NS (noise). A second
person close enough to pass the energy VAD is transcribed with the caller.

## 3. What changed

### Turn gating (priority 1, on by default)

- **Phone** (`telephony-bridge/bridge.py`): explicit states `LISTENING →
  CAPTURING → THINKING → SPEAKING → REARMING`, derived from what is actually
  happening (`Connection.state`). While THINKING (turn in flight, reply audio
  not started, filler included) caller audio is **dropped**: it can neither
  cancel nor extend the turn. Barge-in only while the reply is playing. The turn
  is created in the same step that finalizes the utterance (race closed); each
  turn has an id and only the current turn may release the line; after a reply
  the line rearms for `VAD_REARM_MS` (200 ms) with an empty preroll.
  `VAD_BARGE_WHILE_THINKING=1` restores the old behaviour.
  **Production still runs `bridge.mjs`, which does not have this.** It reaches
  calls when the server switches to `bridge.py` (handoff.md).
- **Browser** (`src/lib/voice/turn-gate.ts`, `use-voice-session.ts`; all three
  call pages share the hook):
  - *Dominant-speaker gate*: the caller's own speech level is learned from the
    turns they make. A new turn must reach −12 dB of it, going on after a pause
    −10.5 dB, and an interruption −6 dB. Until the first turn everything passes.
  - *Barge-in*: 250 ms of the caller's sound above the echo-adjusted threshold,
    with breaks between words of up to 400 ms ("stop, stop"). Clicks, thumps and
    coughs are too short. (Until 27 Nov 2026 only frames that looked like a voice
    counted — most energy in 250–4000 Hz, a harmonic spectrum — toward 320 ms with
    120 ms breaks. Measured on a real browser recording only 26% of speech frames
    passed, and barge-in did not fire even on a full sentence; `speechLikeness`
    in turn-gate.ts is kept but no longer decides.)
  - *One submission per finalized utterance*, by turn id (`TurnLedger`); stale
    speculative results are dropped; `resumeListening` from a superseded turn
    cannot cancel a capture in progress.
  - *Streaming transcript*: reset after 1.5 s of listening with nobody speaking
    to the agent, so room talk is not prefixed to the next phrase.
  - *Debug view*: `?voiceDebug=1` on the Playground shows the phase, turn id,
    mic level, learned caller level and every accept/reject with its reason
    (`thinking`, `below_primary_level`, `not_speech_like`, `too_short`,
    `stale_turn`…). No audio, no transcript. `?voiceDebug=0` turns it off.

### Preprocessing pipeline (backend `app/audio/`)

Profiles since 26 Nov: original (true bypass), minimal STT, voice isolation, enhancement,
combined (`docs/audio-resource-requirements.md` §5). `decode → [high-pass] → [gain] →
[noise suppression] → [voice isolation, 16 kHz] → [enhancement, 48 kHz] → STT branch: 16 kHz →
VAD → [trim edges]`; high-pass, gain and trim are off unless asked for, and the audio stays at its
own rate until a model needs another (the 26 Nov quality audit: §3 of that document). Every stage
returns a `StageResult` whose `status` is the
truth: `ran`, `bypassed` (ran, changed nothing), `disabled`, `unavailable`,
`failed`. Noise suppression (`cleanvoice`) and voice isolation are separate
stages. Interfaces (`app/audio/types.py`): `AudioFrame`,
`AudioStreamProcessor`, `NoiseSuppressionProcessor`, `VoiceIsolationProcessor`,
`VADProcessor`, `TurnStateController`, `AudioProcessingResult`.

- **Voice isolation**: Nearfield v2.3 `best` in the API process (`app/audio/nearfield.py`,
  `isolation.py`, `models/nearfield/`, Apache-2.0, 2.4 MB, onnxruntime). It keeps the voice
  **nearest** the microphone; its output is 16 kHz and is reported as 16 kHz. Measurements,
  choice of post-processing and what it cannot do: `docs/audio-resource-requirements.md` §4.
  (Until 26 Nov: the Inworld sidecar, removed; its measurement stays below for the record.)
- **VAD**: `energy` (always available) and `silero` (Silero VAD 6.3, MIT,
  `models/silero-vad/silero_vad.onnx`, 2.2 MB, on onnxruntime — no torch; model
  loaded once per process, state per stream; tensors as in silero-vad's
  `OnnxWrapper`). Hysteresis 0.5 / 0.35, min speech, min silence and 250 ms
  pre-roll/post-roll padding. The lab recommends Silero when the server has it.

  Measured 25 Nov on `benchmarks/stt-uz/01.wav` (a real speaker, 6.7 s, padded
  with 1 s of silence each side; segments in seconds, padding included):

  | Scene | Energy VAD | Silero VAD |
  |---|---|---|
  | Clean speech | 1.49–7.89 | 1.64–4.31, 4.61–7.83 |
  | Quiet speaker (−24 dB) | 1.69–4.19, 4.63–7.67 | 1.70–4.35, 4.61–7.83 |
  | Fan noise, SNR 0 dB | 1.75–7.75 | 1.70–4.31, 4.61–7.77 |
  | Speech + keyboard clicks | 0.05–8.66 (all of it) | 1.64–4.31, 4.61–7.83 |
  | Keyboard clicks only | 0.05–8.66 | none |
  | Fan noise only | none | none |
  | Another person only (−12 dB) | 0.99–6.77 | 1.00–6.39 |

  Silero ignores typing that the energy VAD takes for speech, and stays put in
  noise and on a quiet speaker. Neither tells the caller from another person.
  Speed: 86.6 s of audio in 238 ms on one CPU thread (RTF 0.003).
- **Live turns**: `prepare_live()` runs before STT in the phone, Playground and
  demo routes. With the flags off (default) it returns the bytes untouched; with
  `VOICE_ISOLATION_BROWSER=1` browser turns go through Nearfield from the call's saved state.
- **Fallback**: `VOICE_ISOLATION_FALLBACK=original` passes the original audio
  when isolation cannot run (the stage says `failed`/`unavailable`);
  `reject` turns that utterance into "nothing heard", so audio of uncertain
  origin never becomes trusted input in sensitive flows.

### Audio Processing Lab (For developers ▸ STT, "Nutqni matnga")

Below the unchanged upload/record/transcribe flow:
original vs processed panels with real waveforms (zoomable, click to seek),
optional spectrogram, VAD segments and the score line, play/pause, durations,
sample rates, download of the exact WAV that would go to STT, a status banner
when no cleaning ran, per-stage results with timings and level change, playback
of every intermediate stage (raw / after filter-gain / denoised / isolated /
final), metrics, and an explicit **before/after STT comparison** with the
selected engine (two requests to `/api/models/stt`, word diff, latencies,
WER/CER only when a human reference is typed). Settings (not audio) are kept in
`localStorage`. Clips live in server memory for 15 minutes, owner-only.

API: `GET /api/audio/capabilities`, `POST /api/audio/process` (multipart `file`
= 16-bit WAV at its own rate, `options` = JSON), `GET /api/audio/clip/{token}`.
`POST /api/speech/stt` is unchanged.

### Voice isolation measured (26 Nov, Inworld — since removed)

Inworld Voice Isolator v1 (offline model), installed on the dev PC (`.voice-isolator/`,
CPU PyTorch 2.15) and run through the backend's own provider and sidecar. Three pairs of
real speakers from `benchmarks/stt-uz` at the same speech level, the "other voice" mixed
over the whole caller phrase at the given level; WER by the local Zipformer STT against the
checked transcripts:

| Scene | Word error rate before → after | SI-SDR to the caller before → after |
|---|---|---|
| Caller alone | 20.4% → 20.4% (no harm) | identical → 34 dB (near-transparent) |
| Other voice 6 dB quieter | **68% → 32%** | 6.0 → 15.3 dB |
| Other voice equally loud | 84% → 71% (1 of 3 pairs fixed) | 0.1 → 4.3 dB |
| Other voice 6 dB louder | 112% → 117% (worse: it kept the other voice) | −5.9 → −16.4 dB |
| Other voice alone (caller silent) | level −0.1 dB; STT heard 28 → 28 words | — |

- It helps clearly when the caller is the louder voice, which is the usual case at the mic.
- It keeps the **loudest** voice: a louder background speaker wins, and a background speaker
  on their own is kept, not removed. Speech while the caller is silent is the turn gate's job,
  not isolation's.
- Speed: **6.6× slower than real time** on this 16-core CPU (37 s for a 5.6 s phrase; the
  realtime model and 16 threads are no faster). Live use needs an NVIDIA GPU; on a CPU the
  live 1.5 s limit falls back to the original audio every time. The lab waits up to 180 s
  (`VOICE_ISOLATION_LAB_TIMEOUT_MS`).
- Caveats: three pairs only, and both voices are close-mic recordings; a real background
  speaker is farther and reverberant, which the model is trained to treat as background, so
  room recordings may do better. Measure them in the lab.

### Speaker check (26 Nov)

Without a GPU, the first answer to competing speakers was a speaker check rather than isolation
(Nearfield was added later the same day and runs before it)
(`backend/app/audio/speaker.py`, `SPEAKER_CHECK=browser`). It runs after the browser has sent a
finished phrase and before STT:

1. Split the phrase into speech pieces (Silero, else the energy VAD; a phrase that is speech
   end to end is judged whole).
2. First turn of the call: the longest piece defines the caller; pieces that agree with it
   (score ≥ threshold) are enrolled together; nothing is muted.
3. Later turns: each piece of ≥ 0.8 s gets a TitaNet voiceprint, compared with the caller's
   (cosine). Below the threshold it is muted (15 ms fades). Shorter pieces follow the nearest
   judged one. If nothing was the caller, the phrase becomes true silence, so STT hears nothing
   and no LLM turn starts. Clear matches refresh the voiceprint slowly (20%).
4. The prefetch and the turn send the same audio: the result is reused, enrollment happens once.

Model choice, measured on the 10 benchmark speakers (equal error rate, 1 s / 1.5 s / 2 s pieces
against an enrollment from the first half of each recording): TitaNet small 0.2% / 0% / 0%,
ERes2Net 6.3% / 4.2% / 0.4%, ResNet34-LM 12.9% / 5.3% / 6.7%, CAM++-LM 23.8% / 16% / 14%.
Caveat: each benchmark speaker used their own microphone, which helps; two people at one mic
will score closer. Tune `SPEAKER_CHECK_THRESHOLD` with real office recordings.

### Silero in live browser calls (26 Nov)

The same model now runs **in the browser** during Playground, demo and logistics calls, off
the UI thread: an AudioWorklet taps the mic, downsamples to 16 kHz and sends 32 ms frames
over a MessagePort straight to a Web Worker that runs Silero on onnxruntime-web
(WebAssembly, one thread). The page only receives probabilities (`src/lib/voice/neural-vad.ts`,
`public/voice/*`). The voice hook then decides:

- **Start:** the recorder still starts on the first loud frame (no clipped onset), but a turn
  begins only once Silero heard speech in it. A loud candidate it never confirms within 900 ms
  (typing, a fan, music) is dropped (`not_speech`), and for 800 ms a new one needs Silero first.
- **End:** the caller "still speaks" only while Silero hears speech, so typing or a fan in the
  pause no longer holds the turn open.
- **Interrupting the agent:** only time Silero calls speech counts toward the 320 ms; the echo
  guard and the caller-level gate still apply (the agent's own echo *is* speech to Silero).
- **Fallback:** until the model is live (it loads in the background), if it fails, or if its
  probabilities stop arriving for 250 ms, the energy rules decide alone. `?vad=energy` in the
  address forces the energy VAD; the debug view (`?voiceDebug=1`) shows which one decides and
  the live probability.

Measured in Chrome (48 kHz context) on `benchmarks/stt-uz/01.wav` after 2 s of typing: assets
loaded in 0.6 s, 1.9 ms per 32 ms window on the worker, no frames dropped, typing peaked at
p = 0.02, speech found from the speaker's real onset to within 50 ms of its end.

Assets: `scripts/copy-voice-assets.mjs` (run by `predev`/`prebuild`) copies the onnxruntime-web
runtime (14.8 MB wasm, cached by the browser after the first call) and the model into
`public/voice/vendor/` (gitignored).

## 4. Configuration

All in `.env.example`: `AUDIO_LAB`, `NEARFIELD_{MODEL,QUALITY,POST}`, `VOICE_ISOLATION_BROWSER`,
`VOICE_ISOLATION_PHONE`, `VOICE_ISOLATION_FALLBACK`, `DEEPFILTER_BIN`, `DEEPFILTER_ATTEN_DB`,
`SILERO_VAD_MODEL`, `SERVER_VAD`, `SPEAKER_CHECK*`, and for the bridge
`VAD_BARGE_WHILE_THINKING`, `VAD_REARM_MS` (plus the existing `VAD_*`).

Needs installing: `onnxruntime` and `sherpa-onnx` (`pip install -e ".[vad,zipformer]"` in
`backend/`); the models are in the repo. Optional for the lab: the `deep-filter` executable.

## 5. Running and testing

- Unit tests: `npm test` (tsc + `tests/web/*.test.mjs`: the gate, WER/CER,
  waveform maths) and in `backend/`: `pytest tests/test_bridge_turns.py
  tests/test_audio_pipeline.py` (plus the whole suite).
- Lab: start `api` and `site`, open For developers ▸ STT, upload a file or
  record, press "Qayta ishlash".
- Live debug: Playground with `?voiceDebug=1`.

**Measuring.** `backend/tools/isolation_bench.py` (isolation on real speech, synthetic rooms)
and `backend/tools/audio_bench.py` (CPU and memory for 1-3 calls). Still to do with real audio: record (a) caller alone, (b) background
speaker alone, (c) both at once, (d) background louder, (e) quiet caller, in
Uzbek, Russian and mixed, in the office and on a phone line; run them through
the lab with isolation on/off and compare WER with a reference; for live calls
count false barge-ins and wrong-speaker turns in the debug view.

## 6. Limitations (be explicit)

- Only the speaker check asks **which** speaker is the caller, and only from the first turn on.
  The browser gate prefers the loudest voice, Nearfield the nearest one. Browser AGC narrows
  level differences after long silences.
- Silero runs live in the browser (above), but voice isolation does not (no in-browser model): live
  browser turns use it server-side after the browser VAD has decided the turn
  (`VOICE_ISOLATION_BROWSER`); interruptions are checked against the caller's voice by the server
  (`/api/playground/verify`, Playground only).
- The phone fix is in `bridge.py` only; production uses `bridge.mjs` until the
  switch. No 8 kHz isolation model is configured.
- Nearfield made a steady-fan-noise scene worse (`docs/audio-resource-requirements.md` §4) and
  does not separate two voices at the same distance.
- Voice isolation or speaker similarity is never authentication.
