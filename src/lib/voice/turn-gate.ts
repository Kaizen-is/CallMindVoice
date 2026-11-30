/**
 * Turn gating for the browser voice session: the decisions that say whether
 * sound in the microphone may START, CONTINUE or INTERRUPT a caller turn.
 *
 * Detecting speech and being allowed to make a turn of it are separate steps.
 * The voice hook (`use-voice-session.ts`) measures the mic; this module decides.
 * It has no DOM or React dependencies, so it is unit-tested with `node --test`
 * (tests/web/turn-gate.test.mjs).
 *
 * What it can and cannot do: it compares sound with the caller's OWN measured
 * speech level. A person farther from the mic is quieter than the caller, so most
 * background talk falls below the gate. A background speaker as loud as the
 * caller passes: this is a dominant-speaker heuristic, not speaker
 * identification. Loudness is therefore only a pre-filter where the server can
 * check the voice itself (`admitStart`, `interruptionOutcome`): a quiet phrase the
 * neural VAD hears as speech goes to the server's speaker check instead of being
 * dropped for being quiet (backend/app/audio/acceptance.py decides).
 */

/** The turn states every component reports in (see docs/audio-pipeline.md). */
export type TurnPhase =
  | 'idle'
  | 'greeting' // the agent's opening, before the caller has said anything: nothing interrupts it
  | 'awaiting_first_user' // tap-to-speak mode: the mic starts no turn until the caller taps (or is enrolled)
  | 'listening'
  | 'capturing'
  | 'finalizing'
  | 'thinking'
  | 'speaking'
  | 'rearming'
  | 'error';

/** Why sound was not allowed to become (or extend, or interrupt) a turn. */
export type RejectReason =
  | 'thinking' // a turn is being answered: nothing heard now may change it
  | 'speaking_echo' // below what the agent's own echo would explain
  | 'tail_guard' // right after the agent stopped: its last syllable / the room
  | 'below_primary_level' // much quieter than the caller's own voice: likely someone else
  | 'not_speech_like' // a click, thump or hiss: no voice-band structure
  | 'too_short' // a burst shorter than a turn may start with
  | 'stale_turn' // a result for a turn that is no longer current
  | 'not_speech' // loud, but the neural VAD heard no speech in it (typing, a fan, music)
  | 'not_the_caller' // the server's speaker check: this voice is not the call's caller
  | 'before_first_phrase' // the agent's opening: no interruptions before the caller has spoken
  | 'first_phrase_bar' // no caller level learned yet: a first phrase must clearly stand out of the room
  | 'unverified_quiet_interruption' // the server could not tell whose voice, and it was not at the caller's level
  | 'awaiting_first_user' // speech before the caller has tapped to speak (tap-to-speak mode): no turn, nothing learned
  | 'muted';

export interface GateConfig {
  /** A new turn needs at least this fraction of the caller's learned speech level (0 = off). */
  startRatio: number;
  /** After a pause, speech must reach this fraction of it to count as the caller going on. */
  continueRatio: number;
  /** An interruption of the agent needs this fraction of it. */
  bargeInRatio: number;
  /** Utterances heard before the learned level is trusted. */
  minUtterancesToLearn: number;
  /** Learning rate of the level (per accepted utterance). */
  learnRate: number;
  /** Voice band (Hz) used for the speech-likeness check. */
  voiceBandHz: [number, number];
  /** Minimum share of energy inside the voice band. */
  minVoiceBandShare: number;
  /** Maximum spectral flatness inside the band (1 = white noise, voiced speech is far lower). */
  maxFlatness: number;
  /**
   * Until the caller has made a turn, an interruption of the agent (its greeting) is not taken: room
   * talk heard then would otherwise become the call's first phrase, and the voice the server learns
   * as the caller's. True keeps interruptions allowed from the start (as before).
   */
  bargeInBeforeFirstPhrase: boolean;
  /**
   * Until the caller's level is learned, a phrase must stand out of the room: at least this many times
   * the noise floor (0 = no extra bar) ...
   */
  firstPhraseNoiseRatio: number;
  /** ... and at least this RMS (0 = none). A voice at the microphone easily passes; talk across the room does not. */
  firstPhraseMinRms: number;
}

export const DEFAULT_GATE: GateConfig = {
  // -12 dB below the caller's typical level: a quieter caller still passes, a
  // voice across the room usually does not.
  startRatio: 0.25,
  continueRatio: 0.3,
  // -6 dB: interrupting the agent should be clearly the caller.
  bargeInRatio: 0.5,
  minUtterancesToLearn: 1,
  learnRate: 0.35,
  voiceBandHz: [250, 4000],
  minVoiceBandShare: 0.55,
  maxFlatness: 0.45,
  // Off unless a page asks (the Playground does): the demos behave as before.
  bargeInBeforeFirstPhrase: true,
  firstPhraseNoiseRatio: 0,
  firstPhraseMinRms: 0,
};

/** The Playground's gate: the call's start is guarded against room talk (see the fields above). */
export const GUARDED_START: Partial<GateConfig> = {
  bargeInBeforeFirstPhrase: false,
  // 6x the floor is +6 dB over the usual 3x; 0.03 RMS is about half a voice at the microphone (with
  // the browser's gain control, a caller's learned level is typically 0.05-0.07).
  firstPhraseNoiseRatio: 6,
  firstPhraseMinRms: 0.03,
};

/**
 * The caller's own speech level, learned from the turns they actually made.
 * Until it has heard a turn it allows everything (no reference yet).
 */
export class SpeakerLevel {
  private level = 0;
  private utterances = 0;
  private frames: number[] = [];
  /** A finished utterance's frames, waiting for the server's verdict on whose voice it was. */
  private held: number[] | null = null;

  private readonly config: GateConfig;

  constructor(config: GateConfig = DEFAULT_GATE) {
    this.config = config;
  }

  /** One frame of the caller's voice during an accepted utterance. */
  observeFrame(rms: number): void {
    if (rms > 0 && this.frames.length < 4000) this.frames.push(rms);
  }

  /** The utterance was accepted as a turn: fold its typical level in. */
  commitUtterance(): void {
    if (this.frames.length < 5) {
      this.frames = [];
      return;
    }
    const sorted = [...this.frames].sort((a, b) => a - b);
    // The upper-middle of the voiced frames: robust to the quiet ends of words.
    const typical = sorted[Math.floor(sorted.length * 0.6)];
    this.level = this.utterances === 0 ? typical : this.level + (typical - this.level) * this.config.learnRate;
    this.utterances += 1;
    this.frames = [];
  }

  /** Forget the frames of an utterance that did not become a turn. */
  discardUtterance(): void {
    this.frames = [];
  }

  /**
   * The utterance became a turn, but whose voice it was is the server's to say: keep its frames
   * until `settle`. (A loud colleague's phrase must not become "the caller's level", or the real
   * caller is then too quiet for the gate.) An utterance still held when the next one is is
   * committed first, as before the server had a say.
   */
  holdUtterance(): void {
    if (this.held) this.settle('commit');
    this.held = this.frames;
    this.frames = [];
  }

  /**
   * The server's verdict on the held utterance: `commit` (the caller's, or nothing against it),
   * `discard` (not the caller: it teaches nothing), `restart` (the server found the caller is not who
   * it learned first: this utterance is the caller's level from now on).
   */
  settle(action: 'commit' | 'discard' | 'restart'): void {
    const held = this.held;
    this.held = null;
    if (!held || action === 'discard') return;
    if (action === 'restart') {
      this.level = 0;
      this.utterances = 0;
    }
    const keep = this.frames;
    this.frames = held;
    this.commitUtterance();
    this.frames = keep;
  }

  /** The learned level, or 0 while there is none to trust. */
  reference(): number {
    return this.utterances >= this.config.minUtterancesToLearn ? this.level : 0;
  }

  private passes(rms: number, ratio: number): boolean {
    const ref = this.reference();
    return ratio <= 0 || ref <= 0 || rms >= ref * ratio;
  }

  allowsStart(rms: number): boolean {
    return this.passes(rms, this.config.startRatio);
  }

  allowsContinue(rms: number): boolean {
    return this.passes(rms, this.config.continueRatio);
  }

  allowsBargeIn(rms: number): boolean {
    return this.passes(rms, this.config.bargeInRatio);
  }

  /** The caller has made a turn (their level is learned). */
  get learned(): boolean {
    return this.reference() > 0;
  }

  /** Talking over the agent counts at all: not before the caller's first turn when so configured. */
  interruptionsOpen(): boolean {
    return this.config.bargeInBeforeFirstPhrase || this.learned;
  }

  /**
   * May sound loud enough to be speech start a phrase? `yes` at the caller's level; `server_check`
   * when it is quieter but the neural VAD hears speech and the server will check the voice (a caller
   * who speaks quietly is not dropped for it); otherwise `no` (below_primary_level).
   */
  admitStart(rms: number, context: { serverChecksVoice: boolean; isSpeech: boolean }): 'yes' | 'server_check' | 'no' {
    if (this.allowsStart(rms)) return 'yes';
    return context.serverChecksVoice && context.isSpeech ? 'server_check' : 'no';
  }

  /** The level a new phrase must reach: `base`, raised until the caller's level is learned. */
  startThreshold(base: number, noiseFloor: number): number {
    if (this.learned) return base;
    return Math.max(base, noiseFloor * this.config.firstPhraseNoiseRatio, this.config.firstPhraseMinRms);
  }

  reset(): void {
    this.level = 0;
    this.utterances = 0;
    this.frames = [];
    this.held = null;
  }
}

/**
 * Does one analyser frame look like a voice? `spectrumDb` is
 * `AnalyserNode.getFloatFrequencyData` (dB per bin from 0 to sampleRate/2).
 * Voiced speech keeps most of its energy in the voice band and is peaky
 * (harmonics); clicks, thumps and hiss are flat or sit outside the band.
 */
export function speechLikeness(
  spectrumDb: ArrayLike<number>,
  sampleRate: number,
  config: GateConfig = DEFAULT_GATE,
): { speechLike: boolean; bandShare: number; flatness: number } {
  const bins = spectrumDb.length;
  if (!bins || !sampleRate) return { speechLike: true, bandShare: 1, flatness: 0 };
  const hzPerBin = sampleRate / 2 / bins;
  const [lo, hi] = config.voiceBandHz;
  let total = 0;
  let band = 0;
  let logSum = 0;
  let bandBins = 0;
  for (let i = 1; i < bins; i++) {
    const db = spectrumDb[i];
    if (!Number.isFinite(db)) continue;
    const power = 10 ** (db / 10);
    const hz = i * hzPerBin;
    if (hz < 60) continue;
    total += power;
    if (hz >= lo && hz <= hi) {
      band += power;
      logSum += Math.log(power + 1e-20);
      bandBins += 1;
    }
  }
  if (total <= 0 || bandBins === 0) return { speechLike: false, bandShare: 0, flatness: 1 };
  const bandShare = band / total;
  const flatness = Math.exp(logSum / bandBins) / (band / bandBins);
  return {
    speechLike: bandShare >= config.minVoiceBandShare && flatness <= config.maxFlatness,
    bandShare,
    flatness,
  };
}

/**
 * One finalized utterance → exactly one submission. Turn ids only grow; a
 * result for an id that is no longer current is stale and must be dropped.
 */
export class TurnLedger {
  private current = 0;
  private submitted = new Set<number>();

  /** Open the next turn; returns its id. */
  open(): number {
    this.current += 1;
    return this.current;
  }

  get currentId(): number {
    return this.current;
  }

  isCurrent(turnId: number): boolean {
    return turnId === this.current;
  }

  /** True only the first time it is called for the current turn. */
  claimSubmission(turnId: number): boolean {
    if (!this.isCurrent(turnId) || this.submitted.has(turnId)) return false;
    this.submitted.add(turnId);
    if (this.submitted.size > 64) this.submitted = new Set([...this.submitted].slice(-32));
    return true;
  }
}

/** The hook's coarse state → the shared turn phases. */
export function phaseOf(
  state: 'idle' | 'listening' | 'user_speaking' | 'processing' | 'ai_speaking' | 'error',
  context: { inTailGuard?: boolean; greeting?: boolean; awaitingFirstUser?: boolean } = {},
): TurnPhase {
  switch (state) {
    case 'listening':
      return context.inTailGuard ? 'rearming' : context.awaitingFirstUser ? 'awaiting_first_user' : 'listening';
    case 'user_speaking':
      return 'capturing';
    case 'processing':
      return 'thinking';
    case 'ai_speaking':
      return context.greeting ? 'greeting' : 'speaking';
    default:
      return state;
  }
}

/** What the live debug view shows (never audio, never transcript text). */
export interface VoiceDebugEvent {
  at: number;
  phase: TurnPhase;
  turnId: number;
  kind:
    | 'phase'
    | 'accepted'
    | 'rejected'
    | 'barge_in'
    | 'barge_in_check'
    | 'false_interruption'
    | 'finalized'
    | 'manual_turn' // the caller pressed "tap to speak"
    | 'enrollment' // the server's answer on a tapped first phrase: locked, or why not
    | 'decision'; // the server's accept / reject / uncertain on a phrase
  reason?: RejectReason | 'silence' | 'maximum' | 'model' | 'manual' | string;
  level?: number;
  reference?: number;
  /** Silero's speech probability at the time (absent: the energy VAD decides alone). */
  prob?: number;
  /** An interruption's stage: tentative (agent turned down, voice being checked), confirmed, rejected. */
  stage?: 'tentative' | 'confirmed' | 'rejected';
  /** The server's verdict on an interruption, and why. */
  verdict?: BargeInVerdict;
  note?: string;
  /** From the interruption's first sound to its decision (ms). */
  latencyMs?: number;
}

/** Whose voice an interruption is, as the server judged it (POST /playground/verify). */
export type BargeInVerdict = 'caller' | 'other' | 'unknown';
export interface BargeInCheck {
  verdict: BargeInVerdict;
  /** too_short | no_voiceprint | unconfirmed_voiceprint | scored | removed_by_isolation | ... */
  reason?: string;
  score?: number | null;
}

/**
 * Stage B of an interruption (the agent is turned down meanwhile): stop it, let it go on, or record a
 * little more and ask again. The caller's voice stops it and anyone else's does not. When the server
 * cannot tell, a voice too short to judge gets one more look; after that the conservative rule is the
 * dominant-speaker one: an interruption at the caller's own level stops the agent ("stop!" must
 * work), a quieter one does not (a colleague in the room must not cut the agent off).
 */
export function interruptionOutcome(
  check: BargeInCheck,
  context: { atCallerLevel: boolean; extended: boolean },
): 'confirm' | 'reject' | 'extend' {
  if (check.verdict === 'caller') return 'confirm';
  if (check.verdict === 'other') return 'reject';
  if (check.reason === 'too_short' && !context.extended) return 'extend';
  return context.atCallerLevel ? 'confirm' : 'reject';
}

/**
 * Neural speech detection with hysteresis (Silero's own defaults): speech begins at a probability
 * of `start` and only ends below `end`. The voice hook asks two questions: has there been speech
 * since a moment (to confirm a candidate turn), and is the caller speaking right now.
 */
export class SpeechProbability {
  latest = 0;
  private speaking = false;
  private lastSpeechAt = 0;
  private lastAt = 0;

  private readonly start: number;
  private readonly end: number;

  constructor(start = 0.5, end = 0.35) {
    this.start = start;
    this.end = end;
  }

  /** One window's probability, stamped with when that audio was heard (performance.now()). */
  push(p: number, at: number): void {
    this.latest = p;
    this.lastAt = at;
    if (this.speaking ? p >= this.end : p >= this.start) {
      this.speaking = true;
      this.lastSpeechAt = at;
    } else {
      this.speaking = false;
    }
  }

  /** Speech is going on in the latest window. */
  get isSpeech(): boolean {
    return this.speaking;
  }

  /** There was speech at or after `since`. */
  speechSince(since: number): boolean {
    return this.lastSpeechAt >= since && this.lastSpeechAt > 0;
  }

  /** When audio was last judged speech (0 = never). */
  get lastSpeech(): number {
    return this.lastSpeechAt;
  }

  get updatedAt(): number {
    return this.lastAt;
  }

  reset(): void {
    this.latest = 0;
    this.speaking = false;
    this.lastSpeechAt = 0;
    this.lastAt = 0;
  }
}
