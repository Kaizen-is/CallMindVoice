'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import {
  VOICE_MIC_CONSTRAINTS,
  joinRecordings,
  preRollPiece,
  startRecording,
  type RawAudio,
  type Recording,
  type RecordingResult,
} from '@/lib/audio';
import {
  DEFAULT_GATE,
  interruptionOutcome,
  phaseOf,
  SpeakerLevel,
  TurnLedger,
  type BargeInCheck,
  type BargeInVerdict,
  type GateConfig,
  type RejectReason,
  type TurnPhase,
  type VoiceDebugEvent,
} from '@/lib/voice/turn-gate';
import { NeuralVad, type NeuralVadSnapshot } from '@/lib/voice/neural-vad';
import { PhraseStream, type PostPiece } from '@/lib/voice/phrase-stream';
import { PreRoll } from '@/lib/voice/preroll';

/**
 * This much quiet ends the caller's turn. It was 800 ms, which cut callers off when they paused
 * mid-sentence on a phone ("…valyutasini ber…", 25 Nov 2026); the speculative STT below still starts
 * at EARLY_SILENCE_MS, so the longer wait costs about 0.3 s per turn.
 */
export const SILENCE_TIMEOUT_MS = 1100;
/**
 * A pause this long is usually the end of the phrase, so the utterance is
 * handed to `onSpeculate` while the rest of SILENCE_TIMEOUT_MS runs out: the
 * STT works during the wait instead of after it. Speech that resumes in time
 * is recorded on and joined, so nothing is cut off.
 */
export const EARLY_SILENCE_MS = 350;
/** How much sound before a phrase was detected goes in front of its recording (Q10). */
const PRE_ROLL_MS = 400;
/** Posts the mic's samples from the audio thread in ~21 ms frames (at 48 kHz) for the pre-roll. */
const PRE_ROLL_WORKLET = `
class PreRollTap extends AudioWorkletProcessor {
  constructor() { super(); this.buf = new Float32Array(1024); this.n = 0; }
  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (ch) for (let i = 0; i < ch.length; i++) {
      this.buf[this.n++] = ch[i];
      if (this.n === this.buf.length) { this.port.postMessage(this.buf.slice()); this.n = 0; }
    }
    return true;
  }
}
registerProcessor('pre-roll-tap', PreRollTap);
`;
export const MIN_SPEECH_MS = 250;
/** A tapped turn waits this long for the caller's first words before it gives up. */
const MANUAL_START_WAIT_MS = 6_000;
export const MAX_UTTERANCE_MS = 30_000;
/**
 * Talking over the agent: this much of the caller's sound, with breaks between words of up to
 * BARGE_IN_GAP_MS, stops it. 320 ms with 120 ms breaks never stopped it on "stop, stop" (each word
 * has ~250 ms of loud sound and a longer break between them); replayed through this detector on
 * 27 Nov 2026, 250 ms / 400 ms stops it on "stop!", "stop, stop" and a sentence, not on coughs.
 */
export const BARGE_IN_SPEECH_MS = 250;
const BARGE_IN_GAP_MS = 400;
/*
 * Voice-likeness (turn-gate.ts speechLikeness) does not decide anything here. Measured on 27 Nov
 * 2026 on a real browser recording and 16 voices, only 7–91% of the loud frames of real speech
 * passed it (26% for the real recording: a voice's fundamental lies below its 250 Hz band). Asked of
 * every frame, it cut phrases into pieces, stopped them from starting and made barge-in impossible.
 */

const CALIBRATION_MS = 300;
const BARGE_IN_CALIBRATION_MS = 400;
const MIN_VOICE_RMS = 0.012;
const MIN_BARGE_IN_RMS = 0.02;
const NOISE_MULTIPLIER = 3;
const BARGE_IN_NOISE_MULTIPLIER = 3.5;
const RELEASE_RATIO = 0.7;
const ERROR_RECOVERY_MS = 1_500;
/**
 * Echo guard. The agent's own voice leaks back into the mic past the browser's
 * echo cancellation (more with loudspeakers, loud volume, or before the canceller
 * has adapted). With the agent's output level (`getPlaybackLevel`), the hook
 * learns how much of it reaches the mic and only treats the mic as the caller
 * when it is clearly louder than that predicted echo.
 */
const ECHO_MARGIN = 1.6;
/** The playback level remembered for echo that arrives late (output latency, room): half-life. */
const ECHO_PEAK_HALF_LIFE_MS = 150;
const ECHO_LEARN_MIN_PLAYBACK = 0.004;
const MAX_ECHO_RATIO = 4;
/** After the agent stops, its last syllable and the room's reverb must not open a new turn. */
const TAIL_GUARD_MS = 450;
/** Listening this long with nothing that could be the caller: `onListeningQuiet` (live STT drops room words). */
const QUIET_NOTICE_MS = 1_500;
/** The same rejection is reported to the debug view at most this often. */
const DEBUG_REJECT_EVERY_MS = 500;
/**
 * Neural VAD (Silero, in a worker): a loud candidate the model has not confirmed as speech within
 * this long is dropped (typing, a fan, music); for the cool-down after that, a new candidate needs
 * the model to hear speech first.
 */
/**
 * Server-checked interruptions (`verifyBargeIn`), in two stages. A: the agent is turned down at once
 * (not stopped) and the interruption recorded. B: once VERIFY_AFTER_MS of it is recorded the server
 * says whose voice it is (turn-gate.ts interruptionOutcome): the caller's stops the agent, anyone
 * else's lets it go on at full volume; too short to judge gets VERIFY_EXTEND_MS more and one more
 * look; still unknown (or no answer within VERIFY_TIMEOUT_MS), it stops the agent only if it reached
 * the caller's own level. A rejected voice cannot start another interruption for NOT_CALLER_COOLDOWN_MS.
 */
const VERIFY_AFTER_MS = 800;
const VERIFY_EXTEND_MS = 500;
const VERIFY_TIMEOUT_MS = 1_500;
const NOT_CALLER_COOLDOWN_MS = 2_000;
export type { BargeInCheck, BargeInVerdict };
const UNCONFIRMED_MS = 900;
const NOT_SPEECH_COOLDOWN_MS = 800;
/** `?vad=energy` in the page address keeps the energy VAD only (comparison, troubleshooting). */
const neuralDisabled = () => {
  try {
    return new URLSearchParams(window.location.search).get('vad') === 'energy';
  } catch {
    return false;
  }
};

export type VoiceState =
  | 'idle'
  | 'listening'
  | 'user_speaking'
  | 'processing'
  | 'ai_speaking'
  | 'error';

/** Why a session failed, for callers that show their own localised messages. */
export type VoiceErrorCode = 'mic_denied' | 'mic_unavailable' | 'recording';

/** Timing of a finished utterance, on the page's `performance.now()` clock. */
export interface UtteranceTiming {
  /** The last moment the caller's voice was heard — the real end of speech, before the silence wait. */
  speechEndedAt: number;
  /** When the utterance was handed over (end of speech + the silence that confirmed it). */
  finalizedAt: number;
}

interface UseVoiceSessionOptions {
  onUtterance: (recording: RecordingResult, turnId: number, timing: UtteranceTiming) => Promise<void> | void;
  /**
   * The utterance as it stands after EARLY_SILENCE_MS of quiet. If the pause
   * holds, `onUtterance` receives this very object (same `wav` Blob), so work
   * started on it can be reused; if speech resumes, it receives a longer one.
   */
  onSpeculate?: (recording: RecordingResult, turnId: number) => void;
  onBargeIn?: () => void;
  /**
   * Is this interruption (its first ~0.8 s, as the STT WAV) the call's caller? With it, an
   * interruption first calls `onBargeInPending(true)` (turn the agent down), and `onBargeIn` only
   * follows for "caller" or "unknown"; "other" calls `onBargeInPending(false)` and the agent goes on.
   */
  verifyBargeIn?: (wav: Blob) => Promise<BargeInVerdict | BargeInCheck>;
  onBargeInPending?: (pending: boolean) => void;
  /**
   * The server checks each phrase's voice against the caller's (speaker check, voice filter on). Then
   * loudness is only a pre-filter: speech quieter than the caller's learned level still starts a
   * phrase (or an interruption check) when the neural VAD hears speech, and the server decides.
   */
  serverChecksVoice?: boolean;
  /**
   * The caller's level is learned from a phrase only once the page reports the server's verdict on it
   * (`settleSpeakerLevel`): a loud colleague's phrase then never becomes "the caller's level".
   * Without it (pages that get no verdict) each finished phrase is learned at once.
   */
  levelAwaitsServer?: boolean;
  /**
   * The mic may start turns on its own (default). False: only `startManualTurn` (tap to speak)
   * starts one, and nothing interrupts the agent: the Playground's first turn before the caller's
   * voice is enrolled (AWAITING_FIRST_USER), so room talk can neither become a turn nor be learned.
   */
  handsFree?: boolean;
  onError?: (message: string, code: VoiceErrorCode) => void;
  /**
   * The RMS (0–1) of what the agent is playing right now (VoiceOut.rms()). With it, the agent's
   * own voice leaking into the mic is told apart from the caller talking over it.
   */
  getPlaybackLevel?: () => number;
  /** Mic level 0–1 on every animation frame, for visuals that must not re-render React. */
  onLevel?: (level: number) => void;
  /**
   * Listening, and nothing that could be the caller for QUIET_NOTICE_MS. A streaming transcript
   * resets here, so room talk heard between turns is not sent with the caller's next phrase.
   */
  onListeningQuiet?: () => void;
  /** Turn-gate decisions (state, accepted/rejected and why) for the live debug view. */
  onDebug?: (event: VoiceDebugEvent) => void;
  /**
   * Stream each phrase to the server while it is spoken (`postPhrasePiece` sends one piece), so
   * voice isolation runs as the caller talks; the recording then carries `phrase` for the turn.
   */
  streamPhrases?: boolean;
  postPhrasePiece?: PostPiece;
  /** Overrides of the gate (see turn-gate.ts); a ratio of 0 switches that check off. */
  gate?: Partial<GateConfig>;
  /**
   * The microphone as the browser actually set it up (Q10): echo cancellation, noise suppression and
   * gain control are requests a browser or device may not grant.
   */
  onMicReady?: (settings: MediaTrackSettings) => void;
  /**
   * How much quiet ends the phrase right now (ms), asked on every quiet frame: the Playground reads it
   * from the live words (src/lib/voice/endpointing.ts). Without it, SILENCE_TIMEOUT_MS.
   */
  silenceTimeoutMs?: () => number;
}

const voiceLog = (event: string, detail?: Record<string, unknown>) => {
  if (process.env.NODE_ENV === 'production') return;
  if (detail) console.debug(`[VOICE] ${event}`, detail);
  else console.debug(`[VOICE] ${event}`);
};

export function useVoiceSession({
  onUtterance,
  onSpeculate,
  onBargeIn,
  verifyBargeIn,
  onBargeInPending,
  onError,
  onLevel,
  getPlaybackLevel,
  onListeningQuiet,
  onDebug,
  gate,
  streamPhrases = false,
  postPhrasePiece,
  silenceTimeoutMs,
  onMicReady,
  serverChecksVoice = false,
  levelAwaitsServer = false,
  handsFree = true,
}: UseVoiceSessionOptions) {
  const [voiceState, setVoiceState] = useState<VoiceState>('idle');
  const [level, setLevel] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const [isSessionActive, setIsSessionActive] = useState(false);

  const stateRef = useRef<VoiceState>('idle');
  const activeRef = useRef(false);
  const startingRef = useRef(false);
  const generationRef = useRef(0);
  const streamRef = useRef<MediaStream | null>(null);
  const contextRef = useRef<AudioContext | null>(null);
  const sourceRef = useRef<MediaStreamAudioSourceNode | null>(null);
  const analyserRef = useRef<AnalyserNode | null>(null);
  const rafRef = useRef(0);
  const recordingRef = useRef<Recording | null>(null);
  /** Finished pieces of the current utterance, split off at early pauses. */
  const partsRef = useRef<Promise<RawAudio>[]>([]);
  /** The utterance offered at the current pause; null once speech resumes. */
  const speculationRef = useRef<Promise<RecordingResult> | null>(null);
  /** Bumped whenever the utterance is finalized or dropped, to orphan a recorder still starting. */
  const segmentRef = useRef(0);
  /** The utterance most recently finalized. */
  const finalizedRef = useRef<Promise<RecordingResult> | null>(null);
  const candidateSinceRef = useRef(0);
  const candidateLastVoiceAtRef = useRef(0);
  const speechStartedAtRef = useRef(0);
  const lastVoiceAtRef = useRef(0);
  const noiseFloorRef = useRef(0.004);
  const playbackNoiseFloorRef = useRef(0.004);
  const calibratedAtRef = useRef(0);
  const bargeInCalibratedAtRef = useRef(0);
  /** Turn ids (one per candidate) and the one-submission-per-utterance rule. */
  const ledgerRef = useRef(new TurnLedger());
  /** The caller's own speech level, learned from their turns: the dominant-speaker gate. */
  const speakerRef = useRef<SpeakerLevel | null>(null);
  const gateRef = useRef<GateConfig>({ ...DEFAULT_GATE, ...gate });
  const quietSinceRef = useRef(0);
  const lastRejectRef = useRef<Partial<Record<RejectReason, number>>>({});
  const onListeningQuietRef = useRef(onListeningQuiet);
  /** Silero VAD for this session, once loaded (null: the energy VAD decides alone). */
  const neuralRef = useRef<NeuralVad | null>(null);
  const notSpeechUntilRef = useRef(0);
  const onDebugRef = useRef(onDebug);
  const silenceTimeoutRef = useRef(silenceTimeoutMs);
  const onMicReadyRef = useRef(onMicReady);
  onMicReadyRef.current = onMicReady;
  /** The last moments of mic sound (Q10), and the audio-thread tap that fills it. */
  const preRollRef = useRef<PreRoll | null>(null);
  const preRollTapRef = useRef<{ node: AudioWorkletNode; url: string } | null>(null);
  const isFinalizingRef = useRef(false);
  const lastLevelPaintRef = useRef(0);
  const recoveryTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const ownsContextRef = useRef(true);
  const mutedRef = useRef(false);
  const onUtteranceRef = useRef(onUtterance);
  const onSpeculateRef = useRef(onSpeculate);
  const onBargeInRef = useRef(onBargeIn);
  const onErrorRef = useRef(onError);
  const onLevelRef = useRef(onLevel);
  const getPlaybackLevelRef = useRef(getPlaybackLevel);
  /** Recent peak of the agent's output level (decays; echo arrives a little after the sound). */
  const playbackPeakRef = useRef(0);
  /** Learned mic level per unit of playback level: how much of the agent's voice comes back. */
  const echoRatioRef = useRef(0);
  /** Time the current barge-in candidate was actually loud (not just since it began). */
  const voicedMsRef = useRef(0);
  const lastFrameAtRef = useRef(0);
  /** False while the browser's own speech engine talks: its sound bypasses echo cancellation. */
  const bargeInAllowedRef = useRef(true);
  const tailGuardUntilRef = useRef(0);
  const lastAiThresholdRef = useRef(0);
  const verifyBargeInRef = useRef(verifyBargeIn);
  const onBargeInPendingRef = useRef(onBargeInPending);
  /** The phrase streamed to the server while spoken (null: not attached). */
  const phraseRef = useRef<PhraseStream | null>(null);
  const streamPhrasesRef = useRef(streamPhrases);
  const postPhrasePieceRef = useRef(postPhrasePiece);
  /** The interruption being checked by the server (the agent is turned down meanwhile). */
  const pendingVerifyRef = useRef<{ id: number } | null>(null);
  const verifySeqRef = useRef(0);
  const notCallerUntilRef = useRef(0);
  const serverChecksVoiceRef = useRef(serverChecksVoice);
  const levelAwaitsServerRef = useRef(levelAwaitsServer);
  levelAwaitsServerRef.current = levelAwaitsServer;
  const handsFreeRef = useRef(handsFree);
  handsFreeRef.current = handsFree;
  /** The current phrase was started by the caller's tap; and whether any speech was heard in it yet. */
  const manualRef = useRef(false);
  const manualHeardRef = useRef(false);
  /** Phrases finalized in this session: the agent is greeting only before the first one. */
  const finalizedCountRef = useRef(0);
  /** The current candidate reached the caller's own level at least once (else it is a quiet one). */
  const candidateAtLevelRef = useRef(false);
  /** The level of whoever is speaking this phrase (a slow average of its speech, held at its peak). */
  const phraseEmaRef = useRef(0);
  const phraseLevelRef = useRef(0);
  const notePhraseLevel = (rms: number) => {
    phraseEmaRef.current = phraseEmaRef.current ? phraseEmaRef.current * 0.9 + rms * 0.1 : rms;
    phraseLevelRef.current = Math.max(phraseLevelRef.current * 0.998, phraseEmaRef.current);
  };

  useEffect(() => {
    verifyBargeInRef.current = verifyBargeIn;
    onBargeInPendingRef.current = onBargeInPending;
    streamPhrasesRef.current = streamPhrases;
    postPhrasePieceRef.current = postPhrasePiece;
    serverChecksVoiceRef.current = serverChecksVoice;
  }, [verifyBargeIn, onBargeInPending, streamPhrases, postPhrasePiece, serverChecksVoice]);

  useEffect(() => {
    onUtteranceRef.current = onUtterance;
    onSpeculateRef.current = onSpeculate;
    onBargeInRef.current = onBargeIn;
    onErrorRef.current = onError;
    onLevelRef.current = onLevel;
    getPlaybackLevelRef.current = getPlaybackLevel;
    onListeningQuietRef.current = onListeningQuiet;
    onDebugRef.current = onDebug;
    silenceTimeoutRef.current = silenceTimeoutMs;
  }, [onUtterance, onSpeculate, onBargeIn, onError, onLevel, getPlaybackLevel, onListeningQuiet, onDebug, silenceTimeoutMs]);

  if (!speakerRef.current) speakerRef.current = new SpeakerLevel(gateRef.current);
  const speaker = speakerRef.current;

  const currentPhase = useCallback(
    (): TurnPhase =>
      phaseOf(stateRef.current, {
        inTailGuard: performance.now() < tailGuardUntilRef.current,
        // The agent's opening, before the caller has spoken (guarded start: nothing interrupts it).
        greeting: speakerRef.current?.interruptionsOpen() === false && finalizedCountRef.current === 0,
        awaitingFirstUser: !handsFreeRef.current,
      }),
    [],
  );

  const debug = useCallback(
    (kind: VoiceDebugEvent['kind'], extra?: Partial<VoiceDebugEvent>) => {
      const sink = onDebugRef.current;
      if (!sink) return;
      const now = performance.now();
      if (kind === 'rejected' && extra?.reason) {
        const reason = extra.reason as RejectReason;
        if (now - (lastRejectRef.current[reason] ?? 0) < DEBUG_REJECT_EVERY_MS) return;
        lastRejectRef.current[reason] = now;
      }
      const neural = neuralRef.current?.live ? neuralRef.current : null;
      sink({
        at: now,
        phase: currentPhase(),
        turnId: ledgerRef.current.currentId,
        kind,
        reference: speakerRef.current?.reference(),
        ...(neural ? { prob: neural.speech.latest } : {}),
        ...extra,
      });
    },
    [currentPhase],
  );

  /** Drop a pending interruption check (its answer, when it comes, is ignored) and undo the duck. */
  const dropPendingVerify = useCallback(() => {
    if (!pendingVerifyRef.current) return;
    pendingVerifyRef.current = null;
    onBargeInPendingRef.current?.(false);
  }, []);

  const transition = useCallback(
    (next: VoiceState) => {
      const changed = stateRef.current !== next;
      if (next !== 'ai_speaking') dropPendingVerify();
      stateRef.current = next;
      setVoiceState(next);
      if (changed) debug('phase');
    },
    [debug, dropPendingVerify],
  );

  const clearCandidate = useCallback(() => {
    dropPendingVerify();
    candidateSinceRef.current = 0;
    candidateLastVoiceAtRef.current = 0;
    candidateAtLevelRef.current = false;
    manualRef.current = false;
    manualHeardRef.current = false;
    phraseEmaRef.current = 0;
    phraseLevelRef.current = 0;
    voicedMsRef.current = 0;
    speechStartedAtRef.current = 0;
    lastVoiceAtRef.current = 0;
    partsRef.current = [];
    speculationRef.current = null;
    segmentRef.current += 1;
    speakerRef.current?.discardUtterance();
    phraseRef.current?.cancel();
    const recording = recordingRef.current;
    recordingRef.current = null;
    recording?.cancel();
  }, []);

  const resumeListening = useCallback(() => {
    if (!activeRef.current) return;
    // The caller is mid-phrase (e.g. they interrupted the agent): a late "done" from the turn
    // they cut off must not throw their new utterance away.
    if (stateRef.current === 'user_speaking') {
      voiceLog('resume_ignored_while_capturing', { turnId: ledgerRef.current.currentId });
      debug('rejected', { reason: 'stale_turn' });
      return;
    }
    quietSinceRef.current = performance.now();
    if (stateRef.current === 'ai_speaking') {
      voiceLog('tts_finished');
      // The agent finished while an interruption was being checked: whoever is talking keeps
      // their phrase (already recording) instead of losing its start. The server's voice filter
      // decides whose words it holds, as for any phrase.
      if (pendingVerifyRef.current && recordingRef.current && candidateSinceRef.current) {
        voiceLog('barge_in_carried_over', { turnId: ledgerRef.current.currentId });
        speechStartedAtRef.current = candidateSinceRef.current;
        lastVoiceAtRef.current = performance.now();
        setError(null);
        transition('user_speaking');
        return;
      }
      tailGuardUntilRef.current = performance.now() + TAIL_GUARD_MS;
      // REARMING: sound from the agent's turn (its echo, talk over it) is not the next phrase's start.
      preRollRef.current?.clear();
    }
    clearCandidate();
    setError(null);
    transition('listening');
    const context = contextRef.current;
    if (context?.state === 'suspended') void context.resume().catch(() => {});
    voiceLog('listening_resumed');
  }, [clearCandidate, debug, transition]);

  const failAndResume = useCallback(
    (message: string, notify = true) => {
      clearCandidate();
      setError(message);
      transition('error');
      if (notify) onErrorRef.current?.(message, 'recording');
      if (recoveryTimerRef.current) clearTimeout(recoveryTimerRef.current);
      if (activeRef.current) {
        recoveryTimerRef.current = setTimeout(() => {
          recoveryTimerRef.current = null;
          resumeListening();
        }, ERROR_RECOVERY_MS);
      }
    },
    [clearCandidate, resumeListening, transition],
  );

  const finalizeUtterance = useCallback(
    (reason: 'silence' | 'maximum' | 'model' | 'manual') => {
      if (isFinalizingRef.current || stateRef.current !== 'user_speaking') return;
      const recording = recordingRef.current;
      const speculation = speculationRef.current;
      // The pause held: the utterance offered at its start is the final one,
      // and the recorder kept running since holds only silence.
      const pending: Promise<RecordingResult> | null =
        (reason === 'silence' || reason === 'model') && speculation
          ? speculation
          : recording
            ? Promise.all([...partsRef.current, recording.stopRaw()]).then(joinRecordings)
            : partsRef.current.length
              ? Promise.all(partsRef.current).then(joinRecordings)
              : null;
      if (!pending) {
        failAndResume('Audio yozuvini yakunlab bo‘lmadi');
        return;
      }
      if (pending === speculation) recording?.cancel();
      finalizedRef.current = pending;
      // Streamed while spoken: the turn names it. The pause held: the speculation already does.
      const endMark = phraseRef.current?.end() ?? null;
      const manual = manualRef.current;
      manualRef.current = false;
      const final = (pending === speculation || !endMark ? pending : pending.then((r) => ({ ...r, phrase: endMark }))).then(
        (r) => (manual ? { ...r, manual: true } : r),
      );
      const timing: UtteranceTiming = {
        speechEndedAt: lastVoiceAtRef.current || performance.now(),
        finalizedAt: performance.now(),
      };

      isFinalizingRef.current = true;
      recordingRef.current = null;
      partsRef.current = [];
      speculationRef.current = null;
      segmentRef.current += 1;
      candidateSinceRef.current = 0;
      speechStartedAtRef.current = 0;
      lastVoiceAtRef.current = 0;
      phraseEmaRef.current = 0;
      phraseLevelRef.current = 0;
      // FINALIZING -> THINKING: from here nothing the mic hears joins or replaces this turn.
      const turnId = ledgerRef.current.currentId;
      finalizedCountRef.current += 1;
      // Learned once the server says whose voice it was (`settleSpeakerLevel`), where the page says so.
      if (levelAwaitsServerRef.current) speakerRef.current?.holdUtterance();
      else speakerRef.current?.commitUtterance();
      transition('processing');
      debug('finalized', { reason, turnId });
      voiceLog('speech_ended', { reason, early: pending === speculation });
      voiceLog('processing');

      const generation = generationRef.current;
      void final
        .then(async (result) => {
          if (!activeRef.current || generation !== generationRef.current) return;
          // Exactly one submission per finalized utterance, and only while it is the current turn.
          if (!ledgerRef.current.claimSubmission(turnId)) {
            voiceLog('stale_utterance_dropped', { turnId });
            return;
          }
          voiceLog('utterance_finalized', {
            turnId,
            durationMs: Math.round(result.durationSec * 1000),
          });
          await onUtteranceRef.current(result, turnId, timing);
        })
        .catch((cause) => {
          if (!activeRef.current || generation !== generationRef.current) return;
          failAndResume(cause instanceof Error ? cause.message : 'Audio yozuvini yakunlab bo‘lmadi');
        })
        .finally(() => {
          isFinalizingRef.current = false;
        });
    },
    [debug, failAndResume, transition],
  );

  /**
   * At an early pause: close the current piece and offer the utterance so far,
   * while a fresh recorder — started first, so not a syllable falls between
   * the two — keeps listening in case the speaker goes on.
   */
  const speculate = useCallback(() => {
    const recording = recordingRef.current;
    const stream = streamRef.current;
    if (!recording || !stream || speculationRef.current) return;
    const segment = segmentRef.current;
    const turnId = ledgerRef.current.currentId;
    recordingRef.current = null;
    void startRecording(stream)
      .then((next) => {
        if (segment !== segmentRef.current || !activeRef.current) next.cancel();
        else recordingRef.current = next;
      })
      .catch(() => {
        /* the pause will finalize on the speculation alone */
      });
    partsRef.current = [...partsRef.current, recording.stopRaw()];
    const mark = phraseRef.current?.mark() ?? null;
    const manual = manualRef.current;
    const speculation = Promise.all(partsRef.current)
      .then(joinRecordings)
      .then((r) => (mark ? { ...r, phrase: mark } : r))
      .then((r) => (manual ? { ...r, manual: true } : r));
    speculationRef.current = speculation;
    voiceLog('speech_paused', { turnId });
    void speculation
      .then((result) => {
        // Offered while the pause lasts, and also once it has finalized on
        // this very utterance: that is when the work it starts gets used.
        const current = speculationRef.current === speculation || finalizedRef.current === speculation;
        if (current && activeRef.current && ledgerRef.current.isCurrent(turnId)) {
          onSpeculateRef.current?.(result, turnId);
        }
      })
      .catch(() => {
        /* finalize reports a failed recording */
      });
  }, []);

  const beginCandidate = useCallback(
    (now: number, expectedState: 'listening' | 'ai_speaking' | 'user_speaking') => {
      if (candidateSinceRef.current || !streamRef.current) return;
      candidateSinceRef.current = now;
      candidateLastVoiceAtRef.current = now;
      const candidateTurn = ledgerRef.current.open();
      if (streamPhrasesRef.current) phraseRef.current?.begin(now);
      void startRecording(streamRef.current)
        .then((recording) => {
          if (
            !activeRef.current ||
            stateRef.current !== expectedState ||
            !ledgerRef.current.isCurrent(candidateTurn) ||
            !candidateSinceRef.current
          ) {
            recording.cancel();
            return;
          }
          recordingRef.current = recording;
          // The sound just before the recorder started goes in front: the first syllable is kept.
          const kept = preRollRef.current?.snapshot();
          const rate = contextRef.current?.sampleRate;
          if (kept?.length && rate) partsRef.current.unshift(preRollPiece(kept, rate));
        })
        .catch((cause) =>
          failAndResume(cause instanceof Error ? cause.message : 'Audio yozuvini boshlab bo‘lmadi'),
        );
    },
    [failAndResume],
  );

  /** The caller talked over the agent: their phrase is now being captured, the agent stops. */
  const commitBargeIn = useCallback(
    (rms: number, extra?: Partial<VoiceDebugEvent>) => {
      speechStartedAtRef.current = candidateSinceRef.current;
      lastVoiceAtRef.current = performance.now();
      transition('user_speaking');
      debug('barge_in', { level: rms, stage: 'confirmed', ...extra });
      onBargeInRef.current?.();
    },
    [debug, transition],
  );

  /**
   * Someone talks over the agent (stage A): turn it down, record until VERIFY_AFTER_MS of the
   * interruption is there, and ask the server whose voice it is (stage B, `interruptionOutcome`).
   */
  const startBargeInCheck = useCallback(
    (rms: number) => {
      const id = ++verifySeqRef.current;
      const since = candidateSinceRef.current;
      pendingVerifyRef.current = { id };
      onBargeInPendingRef.current?.(true);
      debug('barge_in_check', { level: rms, stage: 'tentative' });
      const current = () => pendingVerifyRef.current?.id === id && stateRef.current === 'ai_speaking';
      const ask = async (extended: boolean) => {
        if (!current()) return;
        const wav = await recordingRef.current?.peek().catch(() => null);
        let check: BargeInCheck = { verdict: 'unknown', reason: 'no_audio' };
        const verify = verifyBargeInRef.current;
        if (wav && verify && current()) {
          const answer = await Promise.race([
            verify(wav).catch((): BargeInCheck => ({ verdict: 'unknown', reason: 'failed' })),
            new Promise<BargeInCheck>((resolve) =>
              setTimeout(() => resolve({ verdict: 'unknown', reason: 'timeout' }), VERIFY_TIMEOUT_MS),
            ),
          ]);
          check = typeof answer === 'string' ? { verdict: answer } : answer;
        }
        if (!current()) return;
        const atCallerLevel = candidateAtLevelRef.current;
        const outcome = interruptionOutcome(check, { atCallerLevel, extended });
        voiceLog('barge_in_verdict', { ...check, outcome, atCallerLevel, turnId: ledgerRef.current.currentId });
        if (outcome === 'extend') {
          debug('barge_in_check', { level: rms, stage: 'tentative', verdict: check.verdict, note: 'too short: one more look' });
          setTimeout(() => void ask(true), VERIFY_EXTEND_MS);
          return;
        }
        pendingVerifyRef.current = null;
        const latencyMs = Math.round(performance.now() - since);
        if (outcome === 'reject') {
          notCallerUntilRef.current = performance.now() + NOT_CALLER_COOLDOWN_MS;
          debug('false_interruption', {
            reason: check.verdict === 'other' ? 'not_the_caller' : 'unverified_quiet_interruption',
            stage: 'rejected',
            verdict: check.verdict,
            note: check.reason,
            latencyMs,
            level: rms,
          });
          // The agent goes on at full volume; nothing of this voice becomes a turn.
          onBargeInPendingRef.current?.(false);
          clearCandidate();
          return;
        }
        commitBargeIn(rms, { verdict: check.verdict, note: check.reason, latencyMs });
      };
      setTimeout(() => void ask(false), Math.max(0, VERIFY_AFTER_MS - (performance.now() - since)));
    },
    [clearCandidate, commitBargeIn, debug],
  );

  const analyse = useCallback(() => {
    const analyser = analyserRef.current;
    if (!activeRef.current || !analyser) return;

    const data = new Float32Array(analyser.fftSize);
    analyser.getFloatTimeDomainData(data);
    let sum = 0;
    for (let i = 0; i < data.length; i++) sum += data[i] * data[i];
    const rms = Math.sqrt(sum / data.length);
    const now = performance.now();
    const frameMs = lastFrameAtRef.current ? Math.min(100, Math.max(0, now - lastFrameAtRef.current)) : 16;
    lastFrameAtRef.current = now;
    // The neural VAD, when its probabilities are fresh; otherwise the energy rules decide alone.
    const neural = neuralRef.current?.live ? neuralRef.current : null;

    // What the agent is playing, held for a moment: its echo reaches the mic a little later.
    const playback = getPlaybackLevelRef.current?.() ?? 0;
    playbackPeakRef.current = Math.max(playback, playbackPeakRef.current * 0.5 ** (frameMs / ECHO_PEAK_HALF_LIFE_MS));
    const predictedEcho = echoRatioRef.current * playbackPeakRef.current;
    /** Learn how much of the agent's voice comes back: quickly at the start of its turn, slowly after. */
    const learnEcho = (fast: boolean) => {
      if (playbackPeakRef.current < ECHO_LEARN_MIN_PLAYBACK) return;
      const seen = Math.min(MAX_ECHO_RATIO, rms / playbackPeakRef.current);
      const rate = seen > echoRatioRef.current ? (fast ? 0.2 : 0.02) : fast ? 0.02 : 0.005;
      echoRatioRef.current += (seen - echoRatioRef.current) * rate;
    };

    onLevelRef.current?.(Math.min(1, rms / 0.08));
    if (now - lastLevelPaintRef.current >= 80) {
      lastLevelPaintRef.current = now;
      setLevel(Math.min(1, rms / 0.08));
    }

    if (stateRef.current === 'listening') {
      const inTail = now < tailGuardUntilRef.current;
      if (now < calibratedAtRef.current) {
        noiseFloorRef.current = noiseFloorRef.current * 0.85 + Math.min(rms, 0.04) * 0.15;
      } else {
        // Right after the agent stops, the end of its voice (and the room) still rings: the
        // interruption threshold holds for a moment, and any remaining echo is discounted.
        const threshold = Math.max(
          MIN_VOICE_RMS,
          noiseFloorRef.current * NOISE_MULTIPLIER,
          predictedEcho * ECHO_MARGIN,
          inTail ? lastAiThresholdRef.current : 0,
        );
        if (!handsFreeRef.current) {
          // AWAITING_FIRST_USER (tap to speak): the mic starts no turn and teaches nothing; the room's
          // level is still learned from its quiet moments.
          if (rms >= threshold && (!neural || neural.speech.isSpeech)) {
            debug('rejected', { reason: 'awaiting_first_user', level: rms });
          } else if (!inTail && rms < threshold) {
            noiseFloorRef.current = noiseFloorRef.current * 0.98 + Math.min(rms, 0.04) * 0.02;
          }
        } else {
          // Before the caller has made a turn (guarded start): a phrase must stand out of the room.
          const bar = speaker.startThreshold(threshold, noiseFloorRef.current);
          const loudEnough = rms >= bar;
          if (rms >= threshold && !loudEnough) debug('rejected', { reason: 'first_phrase_bar', level: rms });
          // Loud enough to be speech, but far quieter than the caller's own voice: someone else, unless
          // the neural VAD hears speech and the server will check the voice (a quiet caller is kept).
          const admit = loudEnough
            ? speaker.admitStart(rms, {
                serverChecksVoice: serverChecksVoiceRef.current,
                isSpeech: !!neural?.speech.isSpeech,
              })
            : 'no';
          const primary = admit !== 'no';
          if (loudEnough && !primary) debug('rejected', { reason: 'below_primary_level', level: rms });
          // After loud non-speech was rejected, a new candidate needs the model to hear speech first.
          const coolingDown = !!neural && now < notSpeechUntilRef.current && !neural.speech.isSpeech;
          if (primary && !coolingDown) {
            quietSinceRef.current = now;
            if (!candidateSinceRef.current) {
              // The recorder starts on the first loud frame, so the word's onset is kept.
              beginCandidate(now, 'listening');
            } else {
              candidateLastVoiceAtRef.current = now;
            }
            if (admit === 'yes') candidateAtLevelRef.current = true;
            notePhraseLevel(rms);
            // Loud is not enough: the neural VAD must have heard speech during the candidate.
            const confirmed = !neural || neural.speech.speechSince(candidateSinceRef.current - 100);
            if (neural && !confirmed && candidateSinceRef.current && now - candidateSinceRef.current > UNCONFIRMED_MS) {
              clearCandidate();
              notSpeechUntilRef.current = now + NOT_SPEECH_COOLDOWN_MS;
              debug('rejected', { reason: 'not_speech', level: rms });
            } else if (
              candidateSinceRef.current &&
              confirmed &&
              now - candidateSinceRef.current >= MIN_SPEECH_MS &&
              recordingRef.current
            ) {
              speechStartedAtRef.current = candidateSinceRef.current;
              lastVoiceAtRef.current = now;
              transition('user_speaking');
              debug('accepted', {
                level: rms,
                note: candidateAtLevelRef.current ? undefined : 'quiet: the server checks the voice',
              });
              voiceLog('speech_started', { turnId: ledgerRef.current.currentId });
            }
          } else if (candidateSinceRef.current && now - candidateLastVoiceAtRef.current > 120) {
            const heardSpeech = !!neural && neural.speech.speechSince(candidateSinceRef.current - 100);
            clearCandidate();
            debug('rejected', { reason: neural && !heardSpeech ? 'not_speech' : 'too_short', level: rms });
          } else {
            // The room's level, from quiet moments only: louder sound fed in here (the caller's own
            // words, as Q7 did) raises the bar until the caller is no longer heard.
            // (Below the usual bar, not the guarded start's higher one: a quiet caller is not room noise.)
            if (!inTail && rms < threshold) {
              noiseFloorRef.current = noiseFloorRef.current * 0.98 + Math.min(rms, 0.04) * 0.02;
            }
            if (!candidateSinceRef.current && now - quietSinceRef.current >= QUIET_NOTICE_MS) {
              quietSinceRef.current = now;
              onListeningQuietRef.current?.();
            }
          }
        }
      }
    } else if (stateRef.current === 'ai_speaking') {
      if (now < bargeInCalibratedAtRef.current) {
        // The floor stays the room's noise (capped near silence); the agent's own leakage is
        // learned separately, relative to what it plays (echo guard) — counting it in both would
        // make a real interruption hard to hear.
        const calibrationCap = Math.max(0.012, noiseFloorRef.current * 2);
        playbackNoiseFloorRef.current =
          playbackNoiseFloorRef.current * 0.85 + Math.min(rms, calibrationCap) * 0.15;
        learnEcho(true);
      } else {
        // Echo cancellation handles most speaker leakage. This second, higher
        // adaptive threshold requires a sustained signal clearly above the
        // measured playback residue — and above the echo predicted from what the
        // agent is saying right now — before treating it as an interruption.
        const threshold = Math.max(
          MIN_BARGE_IN_RMS,
          playbackNoiseFloorRef.current * BARGE_IN_NOISE_MULTIPLIER,
          noiseFloorRef.current * NOISE_MULTIPLIER,
          predictedEcho * ECHO_MARGIN,
        );
        lastAiThresholdRef.current = threshold;
        // An interruption must be loud enough and clearly the caller (not a quieter voice in the
        // room); a click or thump is too short to add up to BARGE_IN_SPEECH_MS.
        const loudEnough = bargeInAllowedRef.current && rms >= threshold;
        const atLevel = loudEnough && speaker.allowsBargeIn(rms);
        // Quieter than the caller: still checked by the server's voice check when there is one (stage B
        // then needs the caller's voice; an unknown verdict without the caller's level lets the agent go on).
        const quietCheck =
          loudEnough &&
          !atLevel &&
          serverChecksVoiceRef.current &&
          !!verifyBargeInRef.current &&
          !!neural?.speech.isSpeech;
        const primary = atLevel || quietCheck;
        // Speech by the neural VAD when it runs; without it, loud sound at the caller's level counts
        // (a click or thump is too short to add up to BARGE_IN_SPEECH_MS).
        const voiceLike = primary && (neural ? neural.speech.isSpeech : true);
        if (loudEnough && !primary) debug('rejected', { reason: 'below_primary_level', level: rms });
        else if (primary && !voiceLike) debug('rejected', { reason: 'not_speech', level: rms });
        if (!bargeInAllowedRef.current) {
          // The browser's own voice: no echo reference and no cancellation, so no interruptions.
        } else if (primary && !handsFreeRef.current) {
          // Tap-to-speak mode before the caller's voice is enrolled: nothing interrupts the agent.
          if (voiceLike) debug('rejected', { reason: 'awaiting_first_user', level: rms });
        } else if (primary && !speaker.interruptionsOpen()) {
          // The agent's opening, before the caller has said anything (guarded start): room talk
          // here must not cut it off and become the call's first phrase.
          if (voiceLike) debug('rejected', { reason: 'before_first_phrase', level: rms });
        } else if (now < notCallerUntilRef.current && !candidateSinceRef.current) {
          // A voice the server just judged not the caller: no new interruption for a moment.
          if (primary) debug('rejected', { reason: 'not_the_caller', level: rms });
        } else if (primary) {
          // Recording starts on the first loud frame (the interruption's first word is kept) ...
          if (!candidateSinceRef.current) beginCandidate(now, 'ai_speaking');
          else candidateLastVoiceAtRef.current = now;
          if (atLevel) candidateAtLevelRef.current = true;
          if (voiceLike) notePhraseLevel(rms);
          // ... but only time that is actually speech counts toward interrupting the agent.
          if (voiceLike) voicedMsRef.current += frameMs;
          if (
            candidateSinceRef.current &&
            voicedMsRef.current >= BARGE_IN_SPEECH_MS &&
            recordingRef.current &&
            !pendingVerifyRef.current
          ) {
            voiceLog('barge_in', {
              turnId: ledgerRef.current.currentId,
              rms: Number(rms.toFixed(4)),
              threshold: Number(threshold.toFixed(4)),
              echo: Number(predictedEcho.toFixed(4)),
            });
            if (verifyBargeInRef.current) startBargeInCheck(rms);
            else commitBargeIn(rms);
          }
        } else if (pendingVerifyRef.current) {
          // Being checked: a short word ("stop") followed by quiet is still an interruption.
        } else if (candidateSinceRef.current && now - candidateLastVoiceAtRef.current > BARGE_IN_GAP_MS) {
          clearCandidate();
        } else if (!candidateSinceRef.current) {
          const trackingCap = Math.max(0.012, noiseFloorRef.current * 2);
          playbackNoiseFloorRef.current =
            playbackNoiseFloorRef.current * 0.98 + Math.min(rms, trackingCap) * 0.02;
          learnEcho(false);
        }
      }
    } else if (stateRef.current === 'user_speaking') {
      const threshold = Math.max(MIN_VOICE_RMS, noiseFloorRef.current * NOISE_MULTIPLIER);
      if (rms >= threshold) speaker.observeFrame(rms);
      // Still speaking? With the neural VAD: the model hears speech (typing or a fan in the pause no
      // longer holds the turn open); without it: energy above the release threshold.
      const heard = neural ? neural.speech.isSpeech : rms >= threshold * RELEASE_RATIO;
      // Going on after a pause must sound like the caller, not a quieter voice in the room:
      // otherwise background talk in the end-of-phrase silence is glued onto their phrase. Where the
      // server checks the voice, the phrase may also go on at its OWN speaker's level (a caller who
      // speaks quietly is otherwise cut off after their first words); a voice quieter than the person
      // speaking still cannot extend it.
      const ownLevel =
        serverChecksVoiceRef.current &&
        phraseLevelRef.current > 0 &&
        rms >= phraseLevelRef.current * gateRef.current.continueRatio;
      if (heard && (speaker.allowsContinue(rms) || ownLevel)) {
        notePhraseLevel(rms);
        manualHeardRef.current = true;
        lastVoiceAtRef.current = now;
        if (speculationRef.current) {
          // They went on: the offered utterance is stale; the fresh recorder
          // carries on and the pieces are joined at the real end.
          speculationRef.current = null;
          voiceLog('speech_resumed', { turnId: ledgerRef.current.currentId });
        }
      } else if (heard) {
        debug('rejected', { reason: 'below_primary_level', level: rms });
      }
      const quiet = now - lastVoiceAtRef.current;
      // Never shorter than the early pause plus a little: the speculative STT must get its chance.
      const endAfter = Math.max(EARLY_SILENCE_MS + 100, silenceTimeoutRef.current?.() ?? SILENCE_TIMEOUT_MS);
      if (manualRef.current && !manualHeardRef.current) {
        // Tapped, not spoken yet: wait for the first words; nothing at all is not a turn.
        if (quiet >= MANUAL_START_WAIT_MS) {
          clearCandidate();
          transition('listening');
          debug('rejected', { reason: 'too_short', note: 'tapped, but no speech' });
        }
      } else if (quiet >= endAfter) finalizeUtterance('silence');
      else if (now - speechStartedAtRef.current >= MAX_UTTERANCE_MS) finalizeUtterance('maximum');
      else if (quiet >= EARLY_SILENCE_MS && onSpeculateRef.current && !speculationRef.current) speculate();
    }

    rafRef.current = requestAnimationFrame(analyse);
  }, [beginCandidate, clearCandidate, commitBargeIn, debug, finalizeUtterance, speculate, speaker, startBargeInCheck, transition]);

  const cleanup = useCallback(
    (updateReactState: boolean) => {
      generationRef.current += 1;
      startingRef.current = false;
      activeRef.current = false;
      isFinalizingRef.current = false;
      if (recoveryTimerRef.current) clearTimeout(recoveryTimerRef.current);
      recoveryTimerRef.current = null;
      if (rafRef.current) cancelAnimationFrame(rafRef.current);
      rafRef.current = 0;
      clearCandidate();
      neuralRef.current?.detach();
      neuralRef.current = null;
      phraseRef.current?.detach();
      phraseRef.current = null;
      sourceRef.current?.disconnect();
      sourceRef.current = null;
      const tap = preRollTapRef.current;
      preRollTapRef.current = null;
      preRollRef.current = null;
      if (tap) {
        tap.node.port.onmessage = null;
        tap.node.disconnect();
        URL.revokeObjectURL(tap.url);
      }
      analyserRef.current = null;
      streamRef.current?.getTracks().forEach((track) => track.stop());
      streamRef.current = null;
      const context = contextRef.current;
      contextRef.current = null;
      // A context the caller lent us (see startSession) is theirs to close.
      if (context && ownsContextRef.current && context.state !== 'closed') void context.close().catch(() => {});
      if (updateReactState) {
        stateRef.current = 'idle';
        setVoiceState('idle');
        setIsSessionActive(false);
        setLevel(0);
        setError(null);
      }
    },
    [clearCandidate],
  );

  const stopSession = useCallback(() => {
    const hadSession = activeRef.current || startingRef.current;
    cleanup(true);
    if (hadSession) voiceLog('session_stopped');
  }, [cleanup]);

  /**
   * Open the mic and start listening. Resolves true once listening.
   *
   * `context` lets the caller supply an AudioContext it created inside the
   * user's tap. iOS Safari only starts a context during a gesture, and one
   * created here — after awaiting the mic permission — can stay suspended,
   * leaving the analyser silent and the VAD deaf.
   */
  const startSession = useCallback(async (options?: { context?: AudioContext }): Promise<boolean> => {
    if (activeRef.current || startingRef.current) return activeRef.current;
    cleanup(true);
    // A new call may be another person, mic or distance: learn their level afresh.
    speakerRef.current?.reset();
    finalizedCountRef.current = 0;
    startingRef.current = true;
    const generation = generationRef.current;
    voiceLog('session_started');

    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: VOICE_MIC_CONSTRAINTS });
      if (!startingRef.current || generation !== generationRef.current) {
        stream.getTracks().forEach((track) => track.stop());
        return false;
      }
      // Store resources as soon as they exist so any later setup failure is
      // handled by the same cleanup path (including stopped mic tracks).
      streamRef.current = stream;
      stream.getAudioTracks().forEach((track) => {
        track.enabled = !mutedRef.current;
      });
      const settings = stream.getAudioTracks()[0]?.getSettings?.();
      if (settings) {
        voiceLog('microphone_settings', {
          echoCancellation: settings.echoCancellation,
          noiseSuppression: settings.noiseSuppression,
          autoGainControl: settings.autoGainControl,
        });
        onMicReadyRef.current?.(settings);
      }

      const AudioContextCtor =
        window.AudioContext ??
        (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
      ownsContextRef.current = !options?.context;
      const context = options?.context ?? new AudioContextCtor();
      contextRef.current = context;
      if (context.state === 'suspended') await context.resume();
      const analyser = context.createAnalyser();
      analyser.fftSize = 1024;
      analyser.smoothingTimeConstant = 0.2;
      const source = context.createMediaStreamSource(stream);
      source.connect(analyser);
      // Q10: an audio-thread tap keeps the last PRE_ROLL_MS of sound (best effort: without
      // AudioWorklet, recordings simply start when speech is detected, as before).
      void (async () => {
        try {
          const url = URL.createObjectURL(new Blob([PRE_ROLL_WORKLET], { type: 'application/javascript' }));
          await context.audioWorklet.addModule(url);
          if (generation !== generationRef.current) {
            URL.revokeObjectURL(url);
            return;
          }
          const node = new AudioWorkletNode(context, 'pre-roll-tap');
          const ring = new PreRoll((PRE_ROLL_MS / 1000) * context.sampleRate);
          node.port.onmessage = (e: MessageEvent<Float32Array>) => ring.push(e.data);
          source.connect(node);
          preRollRef.current = ring;
          preRollTapRef.current = { node, url };
        } catch (err) {
          voiceLog('pre_roll_unavailable', { error: String(err) });
        }
      })();

      startingRef.current = false;
      activeRef.current = true;
      sourceRef.current = source;
      analyserRef.current = analyser;
      noiseFloorRef.current = 0.004;
      calibratedAtRef.current = performance.now() + CALIBRATION_MS;
      echoRatioRef.current = 0;
      playbackPeakRef.current = 0;
      tailGuardUntilRef.current = 0;
      bargeInAllowedRef.current = true;
      setIsSessionActive(true);
      setError(null);
      transition('listening');
      voiceLog('microphone_ready');
      voiceLog('listening');
      rafRef.current = requestAnimationFrame(analyse);
      // Silero loads in the background; until it is live the energy VAD decides alone.
      if (!neuralDisabled()) {
        void NeuralVad.attach(context, source).then((vad) => {
          if (!vad) return;
          if (!activeRef.current || generation !== generationRef.current) {
            vad.detach();
            return;
          }
          neuralRef.current = vad;
          voiceLog('neural_vad_ready');
        });
      }
      if (postPhrasePieceRef.current) {
        const post: PostPiece = (seq, offset, pcm) =>
          postPhrasePieceRef.current?.(seq, offset, pcm) ?? Promise.resolve(false);
        void PhraseStream.attach(context, source, post).then((phrase) => {
          if (!phrase) return;
          if (!activeRef.current || generation !== generationRef.current) {
            phrase.detach();
            return;
          }
          phraseRef.current = phrase;
          voiceLog('phrase_stream_ready');
        });
      }
      return true;
    } catch (cause) {
      startingRef.current = false;
      cleanup(false);
      const denied =
        cause instanceof DOMException && (cause.name === 'NotAllowedError' || cause.name === 'SecurityError');
      const message = denied
        ? 'Mikrofonga ruxsat berilmadi'
        : cause instanceof Error
          ? cause.message
          : 'Mikrofon bilan xatolik yuz berdi';
      setError(message);
      transition('error');
      onErrorRef.current?.(message, denied ? 'mic_denied' : 'mic_unavailable');
      return false;
    }
  }, [analyse, cleanup, transition]);

  /**
   * Mute without closing the mic: a disabled track delivers silence, so the VAD
   * hears nothing and nothing is recorded, and unmuting is instant.
   */
  const setMuted = useCallback(
    (muted: boolean) => {
      mutedRef.current = muted;
      streamRef.current?.getAudioTracks().forEach((track) => {
        track.enabled = !muted;
      });
      // A phrase cut off by muting was not meant to be sent; nor is an interruption still being
      // checked (its recording holds the words from before the mute).
      if (muted && stateRef.current === 'user_speaking') {
        clearCandidate();
        transition('listening');
      } else if (muted) {
        clearCandidate();
      }
    },
    [clearCandidate, transition],
  );

  /**
   * The agent starts talking. `bargeIn: false` when it speaks through the browser's own speech
   * engine: that sound bypasses echo cancellation and has no level to compare, so it would
   * otherwise interrupt itself.
   */
  const setAiSpeaking = useCallback(
    (options?: { bargeIn?: boolean }) => {
      if (!activeRef.current) return;
      clearCandidate();
      bargeInAllowedRef.current = options?.bargeIn !== false;
      playbackNoiseFloorRef.current = Math.max(0.004, noiseFloorRef.current);
      // Re-learned at the start of every turn (volume, device and echo cancellation change).
      echoRatioRef.current *= 0.7;
      bargeInCalibratedAtRef.current = performance.now() + BARGE_IN_CALIBRATION_MS;
      transition('ai_speaking');
      voiceLog('tts_started');
    },
    [clearCandidate, transition],
  );

  const sessionIsActive = useCallback(() => activeRef.current, []);
  /** The shared turn phase right now (for the debug view; not React state). */
  const getPhase = currentPhase;
  const getTurnId = useCallback(() => ledgerRef.current.currentId, []);
  /** The caller's learned speech level (0 until their first turn). */
  const getSpeakerReference = useCallback(() => speakerRef.current?.reference() ?? 0, []);
  /** The server's verdict on the last phrase: learn its level, forget it, or start the level over from it. */
  const settleSpeakerLevel = useCallback((action: 'commit' | 'discard' | 'restart') => {
    speakerRef.current?.settle(action);
  }, []);
  /** Which VAD decides right now, and the latest speech probability (debug view). */
  const getVadSnapshot = useCallback(
    (): NeuralVadSnapshot =>
      neuralRef.current?.snapshot() ?? { engine: 'energy', prob: 0, inferenceMs: 0, dropped: 0 },
    [],
  );

  useEffect(() => () => cleanup(false), [cleanup]);

  /**
   * "Tap to speak": the caller starts a phrase on purpose. Recording starts now (with the pre-roll),
   * the phrase ends on the usual silence after their words, or at `endManualTurn`, and reaches
   * `onUtterance` with `manual: true`. Only while listening. True when started.
   */
  const startManualTurn = useCallback((): boolean => {
    if (!activeRef.current || stateRef.current !== 'listening' || candidateSinceRef.current) return false;
    const now = performance.now();
    beginCandidate(now, 'user_speaking');
    manualRef.current = true;
    manualHeardRef.current = false;
    candidateAtLevelRef.current = true;
    speechStartedAtRef.current = now;
    lastVoiceAtRef.current = now;
    transition('user_speaking');
    debug('manual_turn', { note: handsFreeRef.current ? 'tap to speak' : 'first turn: tap to speak' });
    voiceLog('manual_turn', { turnId: ledgerRef.current.currentId });
    return true;
  }, [beginCandidate, debug, transition]);

  /** The caller tapped "done": their tapped phrase ends now. */
  const endManualTurn = useCallback((): boolean => {
    if (stateRef.current !== 'user_speaking' || !manualRef.current || isFinalizingRef.current) return false;
    if (!manualHeardRef.current) {
      clearCandidate();
      transition('listening');
      return false;
    }
    finalizeUtterance('manual');
    return true;
  }, [clearCandidate, finalizeUtterance, transition]);

  /**
   * L3: the end-of-turn model is sure the caller has finished. The phrase ends now instead of after the
   * rest of the silence wait — only while they are still quiet since the early pause (that pause's
   * utterance is still the one on offer). True when it ended.
   */
  const endPhraseNow = useCallback((): boolean => {
    if (stateRef.current !== 'user_speaking' || !speculationRef.current || isFinalizingRef.current) return false;
    finalizeUtterance('model');
    return true;
  }, [finalizeUtterance]);

  return {
    endPhraseNow,
    startManualTurn,
    endManualTurn,
    voiceState,
    level,
    error,
    isSessionActive,
    startSession,
    stopSession,
    setAiSpeaking,
    resumeListening,
    failAndResume,
    sessionIsActive,
    setMuted,
    getPhase,
    getTurnId,
    getSpeakerReference,
    getVadSnapshot,
    settleSpeakerLevel,
  };
}
