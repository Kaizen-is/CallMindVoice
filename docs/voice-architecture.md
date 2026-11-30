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
   | Start | A loud frame, not much quieter than the caller's own learned level, starts recording (so the first syllable is kept). It becomes a turn once it has lasted 250 ms and Silero has heard speech in it. Loud sound Silero never confirms within 0.9 s is dropped (`not_speech`). Where the server checks the voice (Playground, voice filter on, a voiceprint learned), quieter speech that Silero hears is **not** dropped for being quiet: it starts a phrase and the server's acceptance decides (`admitStart`; debug note "quiet: the server checks the voice"). |
   | Continue | The caller "still speaks" only while Silero hears speech and the level matches the caller, so typing or a quieter colleague in the pause can't hold the turn open or be glued on. Where the server checks the voice, the phrase may also go on at its own speaker's level (a quiet caller is no longer cut off after the first words). |
   | End | 1.1 s without caller speech. After 0.35 s the phrase is already sent ahead ("prefetch") so STT starts early. |
   | While thinking | The mic is ignored: no recording, no new turn. |
   | Interrupt the agent | 250 ms of Silero speech (breaks up to 400 ms) louder than the agent's predicted echo and at least half the caller's level. Once the server knows a voice, interruptions go in **two stages** (Playground): A, the agent is turned down (not stopped) and the interruption recorded; B, at 0.8 s the server says whose voice it is (`/api/playground/verify`, `interruptionOutcome` in `turn-gate.ts`). The caller's stops the agent (their first syllables are in the recording); anyone else's lets it go on at full volume (`false_interruption` in the debug view) and nothing of it becomes a turn or is learned. Too short to judge: 0.5 s more and one more look. Still unknown (or no answer in 1.5 s): it stops the agent only if it reached the caller's own level. Quieter speech than that is still checked when Silero hears it, so a quiet caller can interrupt by voice. The browser's own fallback voice can't be interrupted (no echo reference). |
   | After the agent | A 450 ms guard so the agent's last syllable and the room don't open a turn. |

   **Greeting and guarded start (Playground, 27 Nov):** until the caller has made a turn, room talk
   must not become the call's first phrase, from which the caller's voice and level are learned.
   The agent's opening is its own phase, `greeting` (debug view): nothing interrupts it
   (`before_first_phrase`; a verified interruption of the greeting would be a separate option, not
   built). It ends when its audio has actually played out (the output queue drained), then the
   450 ms rearm guard runs and the pre-roll is cleared, so no sound from the greeting starts the
   first phrase. A first phrase must reach 6x the room's noise floor and 0.03 RMS
   (`first_phrase_bar`; a voice at the microphone is ~0.05-0.07 with the browser's gain control).
   `GUARDED_START` in `turn-gate.ts`; the demos keep the old gate. The caller's level is learned
   from a phrase only once the server has taken it as the caller's (`levelAwaitsServer`): a
   rejected phrase teaches nothing, and when the server reassigns the caller the level starts
   over from their phrase (otherwise a loud colleague heard first sets a level the real caller
   never reaches).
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
   - **First turn of the call:** the longest piece defines a **candidate** voiceprint (TitaNet
     small); pieces that agree are enrolled with it. Nothing is muted. A first phrase whose judged
     speech mostly disagrees with its longest piece (two voices at once) enrolls nothing.
   - **Candidate → confirmed (27 Nov):** the first voice may be a colleague's, so the candidate
     mutes no one. A later phrase that matches it confirms it. One that does not is kept
     ("uncertain") and remembered as a challenger; when the next mismatching phrase matches the
     challenger, those two phrases become the voiceprint ("reassigned") and isolation re-learns
     its near voice from the caller's next phrase. Interruption checks never say "other" against
     an unconfirmed voiceprint.
   - **Fixed reference (30 Nov):** a confirmed or locked voiceprint is never refreshed by later
     phrases, so a louder voice cannot drift it; it changes only by a deliberate re-enrollment.
   - **Confirmed:** each piece of 0.8 s or more is scored (cosine). Below 0.40 it is muted; shorter
     pieces follow their nearest scored neighbour. If no piece is the caller, the phrase becomes
     silence, so STT hears nothing and no LLM turn starts.
   - A phrase of short pieces only ("yaxshi", "yoki") is scored as a whole (0.5 s of speech or
     more) and muted only when clearly someone else (score below threshold - 0.10).
   - **Turn acceptance** (`backend/app/audio/acceptance.py`, `pipeline.decide_phrase`): see 2.2.1.
   - A prefetch (the phrase sent ahead at a pause) runs isolation and the speaker check in full but
     changes no call state: what it would learn (the voiceprint, a refresh, the isolation snapshot,
     the decision shown) is held (`app/audio/callstate.py`) and applied only when the turn uses
     that very prefetch. A prefix holding a colleague's words is never learned as the caller.
   - The decision (pieces, scores, kept/muted time) goes back to the page with the `heard` event
     and shows in the Playground debug view.
6. **STT:** `transcribe(clean=True)` → CleanVoice noise suppression if `DENOISE_URL` is set → the
   chosen engine. Then the turn engine and the streamed TTS reply, unchanged.

### 2.2.1 Turn acceptance (27 Nov)

Separate questions, separate evidence: is there speech (Silero, browser and server VAD); has
isolation turned other voices down (Nearfield: a processing stage that keeps the **nearest**
voice, not a speaker selector); is it the caller's voice (the speaker check, when there is a
voiceprint and enough speech to judge). Loudness supports a decision; it identifies no one.

- Until 27 Nov a phrase that isolation left 15 dB below the caller's first phrase was silenced on
  that alone. Replayed (below), that dropped most quiet callers: Nearfield turns a quiet near
  voice down as hard as a far one. Now such a phrase is asked again **by voice**, on the audio as
  recorded and on what isolation left; it is kept if either clearly matches the caller (the full
  0.40, not the interruption check's margin), rejected if the voice is someone else's, and dropped
  as `uncertain` if it cannot be judged.
- What a phrase teaches the call (the voiceprint, isolation's near voice and the caller's level) is
  held until it is decided (`callstate.held`) and dropped when the phrase is not kept: a voice that
  was turned away never becomes the caller. A prefetch holds it one level further out, as before.
- Every phrase gets one decision and reason, sent with the `heard` event and shown in the debug
  view with the evidence per gate (`acceptance`):

| Decision | Reason | Meaning |
|---|---|---|
| accept | `speaker_match` | the voice matches the caller |
| accept | `others_muted` | the caller, with other voices in the phrase muted |
| accept | `quiet_caller_by_voice` | isolation buried it (quiet), the voice says caller |
| accept | `caller_reassigned` | agreed with the previous unverified phrase: they are the caller now |
| accept | `no_speaker_check` | speaker check off, isolation did not object |
| reject | `not_the_caller` | the voice clearly does not match a confirmed voiceprint |
| reject | `isolation_suppressed` | only the room left, and no speaker check can say otherwise |
| reject | `no_speech` | the server VAD found no speech |
| uncertain · keep | `first_voice_candidate` | the call's first voice, not yet confirmed |
| uncertain · keep | `unconfirmed_voiceprint_mismatch` | does not match a voiceprint that may be the wrong person's |
| uncertain · keep | `too_short_to_verify` | under ~0.5 s of speech ("ha"): a voiceprint cannot judge it |
| uncertain · keep | `too_little_speech_to_enroll`, `overlapped_first_phrase`, `speaker_unavailable`, `speaker_heard_no_speech` | no voice evidence either way |
| uncertain · drop | `suppressed_unverified` | isolation suppressed it and its voice could not be checked |
| accept | `enrolled_deliberate` | the caller's tapped phrase, clean: their voice is now **locked** (2.2.2) |
| accept · learns nothing | `deliberate_turn` | the caller tapped to speak after a rejection (recovery): kept whatever the voice check says |
| uncertain · keep · learns nothing | `enrollment_failed` | a tapped phrase too short or not clean to learn from (`too_short`, `two_voices`, `contaminated`): answered, the page asks to tap again |
| uncertain · drop | `awaiting_first_user` | tap-to-speak mode, no voice learned yet, a phrase the caller did not tap |

Policy for `uncertain`: kept when nothing speaks against the phrase (in a conversation waiting for
the caller's answer, turning a genuine caller away is the worse mistake); dropped when isolation
spoke against it and the voice could not speak for it.

**Replay** (`backend/tools/acceptance_replay.py`, real models, 5 caller/colleague pairs from
`benchmarks/stt-uz`, streamed as the browser does, a two-voice babble under every phrase; 0 dB =
the caller's normal level): right decisions 49/100 before (main at fd4dd65) → 81/100 after.

| Phrases (5 calls each) | Before | After |
|---|---|---|
| caller -12 dB, quiet room | 1/5 | 5/5 |
| caller -12 dB, room as loud as the caller | 1/5 | 3/5 |
| caller -18 dB, room louder than the caller | 0/5 | 2/5 |
| short reply 0.6 s, caller -12 dB, loud room | 3/5 | 4/5 |
| caller and colleague at once, colleague 6 dB louder | 0/5 | 1/5 |
| colleague alone (0 / -6 / -12 dB), room babble alone | 20/20 | 20/20 |
| colleague's short word 0.6 s at the caller's level | 4/5 | 4/5 |
| colleague spoke first: the caller's next 3 phrases kept | 0/15 | 15/15 |
| colleague spoke first: the colleague's next phrase rejected | 0/5 | 4/5 |
| colleague spoke first: that first phrase itself | 0/5 | 0/5 (no server check can tell; the greeting guard is the defence) |

### 2.2.2 First-speaker acquisition: tap to speak (30 Nov, Playground)

The weak point left by 2.2.1: before any voice is learned, nothing can tell the caller from a loud
colleague, so whoever speaks first after the greeting became the call's first phrase and voice
candidate. Raising loudness bars only trades that for missed quiet callers. Instead the caller gives
a **target cue**: the safe default is a deliberate first turn.

1. **GREETING**: nothing interrupts the agent's opening and nothing heard creates a turn
   (`before_first_phrase`).
2. **AWAITING_FIRST_USER** (`awaiting_first_user` phase): after the greeting has played out, the mic
   starts no turn on its own and nothing interrupts the agent (`awaiting_first_user` in the debug
   view); the page shows **Tap to speak**.
3. **Pending enrollment**: the caller taps and talks (the phrase ends on silence after their words,
   or on **Done**). The turn carries `deliberate=1, enroll=1, firstTurn=tap`. The server learns the
   voice only if the phrase is clean (`speaker.enroll_deliberate`): at least 1.5 s of speech, its
   two halves the same voice (cosine ≥ 0.35) and the voice as recorded the same as what isolation
   kept (≥ 0.60). The phrase is answered either way.
4. **Speaker lock**: a clean phrase gives a **locked** voiceprint (`enrolled_deliberate`); the page
   switches hands-free on, and every later phrase and interruption is checked against it (2.2.1,
   two-stage interruptions). A failed enrollment (`enrollment_failed`: too short, two voices,
   contaminated) teaches nothing (no voiceprint, no isolation state, no level), and the page asks to
   tap again.
5. **Recovery**: **Tap to speak** stays available. A tapped turn after the lock is kept whatever
   the voice check says (`deliberate_turn`, never learned from); **Re-learn my voice** makes the
   next tapped phrase enroll again (only if clean). Short replies stay `too_short_to_verify` (kept).

Thresholds were measured on 10 speakers with 4 s first phrases (`backend/tools/first_speaker_replay.py`
reuses them):

| Tapped first phrase | Enrolled | Of those, a voiceprint that misses the caller |
|---|---|---|
| clean / quiet room babble | 10/10 / 10/10 | 0 |
| loud room babble | 7/10 | 0 |
| a colleague at the same time, 12 / 6 dB below the caller | 9/10 / 6/10 | 0 |
| a colleague at the same time, as loud / 6 dB louder | 3/10 / 1/10 | 0 |
| the colleague's words, then the caller's | 1/10 | 1 |
| only a colleague speaks after the tap | 5/10 | 4 |

The last row is the limit of any cue short of a voice memo: a tap says who is about to speak, not
who did.

**Before / after** (`first_speaker_replay.py`: 5 caller/colleague pairs, 4 startup scenarios, real
models, a babble under every phrase; hands-free = the first voice heard becomes the candidate):

| Scenario | Hands-free: background turns / genuine missed / wrong voice | Tap to speak |
|---|---|---|
| colleague talks twice before the caller | 20/20 / 22/25 / 5 of 5 calls | 1/20 / 2/25 / 0 |
| loud colleague over the first phrase (then a retry) | 2/10 / 2/30 / 0 | 2/10 / 1/30 / 0 (3 retries) |
| colleague's words, then the caller's, in the first phrase | 5/10 / 2/30 / 0 | 2/10 / 1/30 / 0 (4 retries) |
| clean start | 1/10 / 2/25 / 0 | 1/10 / 2/25 / 0 |
| **all** | **28/50 (56%) / 28/110 (25%) / 5 of 20** | **6/50 (12%) / 6/110 (5%) / 0 of 20** |

What still gets through in tap mode: a colleague's 0.6 s word (`too_short_to_verify`, kept by policy),
one pair whose voices score alike, and a caller talking at the very moment a colleague does.

Live Playground (fake microphone feeding the benchmark voices into the real page, 30 Nov): room talk
over the greeting and while waiting → `awaiting_first_user`, no turn; a tap with a colleague over it →
`enrollment_failed: two_voices` (0.17), answered, asked again; a clean tap → locked (consistency
0.55, clean 0.89), hands-free on; the colleague alone → `not_the_caller`; the caller at -16 dB →
`quiet_caller_by_voice` (0.48); the colleague over the agent → `false_interruption` (985 ms, agent
went on); the caller over the agent → `barge_in [confirmed]` (969 ms).

**Optional hands-free start** (`?firstTurn=auto`): the 2.2.1 behaviour (first voice = candidate,
confirmed or reassigned by later phrases). Convenient in a quiet room; **without a reliable target
cue the caller's identity cannot be guaranteed** (replay: a colleague who speaks twice before the
caller is learned as the caller in 5 of 5 calls). Tap to speak stays the default, and the safe
choice for noisy rooms.

**Real-microphone check (not done yet: needs a person and a room)**, with `?voiceDebug=1`:
1. Background-only start: a colleague talks during and after the greeting → no turn, phase stays
   `awaiting_first_user`.
2. Tap, speak 3-4 s alone → `enrolled_deliberate`, "Your voice is learned".
3. Tap while a colleague talks over you → `enrollment_failed`, asked again; then alone → locked.
4. Speak quietly (lean back) → `speaker_match` or `quiet_caller_by_voice`, not dropped.
5. Colleague alone, loud → `not_the_caller`; colleague over the agent → `false_interruption`, the
   agent goes on; you say "stop" over the agent → `barge_in [confirmed]`.
6. Short replies "ha", "yo'q" → kept (`too_short_to_verify` or `speaker_match`).
7. Both talking at once → note what happens (a known weak case).
8. Hang up and call again → the tap is asked for again (nothing carried over).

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
| Lab call simulation (27 Nov) | A file played as a live call: first phrase learned, each later phrase through isolation from the call state, the speaker check and the acceptance decision; what the agent hears, per phrase | `backend/app/audio/simulation.py`, `/api/audio/simulate`, `call-simulation.tsx` |
| Speaker-aware acceptance (27 Nov) | Accept / reject / uncertain per phrase with reason codes; quiet callers kept by voice; candidate voiceprint with reassignment; nothing learned from rejected phrases; two-stage interruptions; greeting phase; caller level learned only from accepted phrases | `backend/app/audio/acceptance.py`, `pipeline.py`, `speaker.py`, `turn-gate.ts`, `use-voice-session.ts`, `voice-debug-panel.tsx`, `backend/tools/acceptance_replay.py` |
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
| `VOICE_ISOLATION_BACKGROUND_DB` | `15` | How far below the caller's level isolation must leave a phrase to count as suppressed; the voice then decides (2.2.1). `0`/`off`: never |
| `NEARFIELD_POST` / `NEARFIELD_MODEL` | `none` / repo model | Post-processing (`none`, `level`, `default`); another weights file or `off` |
| `DEEPFILTER_BIN` | unset | The DeepFilterNet3 executable for the lab's enhancement profiles |
| `AUDIO_LAB` | `1` | `0` hides the lab |
| URL `?vad=energy` | — | This page uses the energy VAD only |
| URL `?voiceDebug=1` / `0` | off | Show / hide the Playground debug view |
| URL `?firstTurn=auto` | tap | Playground: hands-free from the start instead of tap to speak (no guaranteed caller identity) |

## 5. Constraints and limits

**Who is speaking**
- Nothing *proves* who the caller is. The first voice heard is only a candidate: if a colleague
  speaks first, the caller's next two phrases take the voiceprint over (replay: 15/15 caller
  phrases kept), but that first phrase itself is answered: no server check can tell whose it is.
  If the colleague also speaks **second**, before the caller, they are confirmed as the caller.
- A voice at the caller's own level in a phrase under ~0.5 s ("ha" from a colleague) cannot be
  judged by voice and is kept as `too_short_to_verify`.
- When the room is louder than the caller (the replay's -18 dB caller under two voices), the voice
  in the recording really is the room's: such phrases are mostly dropped.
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
  second turn on) and only in the Playground. The agent is turned down after ~0.25 s and stops
  ~1.2 s after the interruption starts when it is the caller (measured in the Playground: 1189 ms;
  +0.5 s when the first look was too short); a colleague was held back in 1250 ms and the agent
  went on. Before any voiceprint, interruptions stop the agent at once on level, as before.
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
