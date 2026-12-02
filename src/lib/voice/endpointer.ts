/**
 * When the caller's turn is over: the end-of-turn decision of the voice hook (use-voice-session.ts)
 * while the caller speaks, in one place with no DOM or React, so it is unit-tested with
 * `node --test` (tests/web/endpointer.test.mjs) and replayed against real audio
 * (backend/tools/endpoint_replay.py).
 *
 * Three modes, never mixed up:
 * - `mic`: voice isolation off. The raw microphone's loudness decides, exactly as before: the turn
 *   ends after SILENCE_MS of quiet. Colleagues talking nearby keep it open; nothing here claims to
 *   know who is speaking.
 * - `caller`: voice isolation on and the server answering. Every streamed quarter second comes back
 *   with the caller's activity (Silero on the isolated voice, backend/app/audio/live_isolation.py).
 *   The caller's silence is measured in audio time — from the end of their last speech to the end of
 *   what the server has processed — never by when answers arrive. Loud sound the server says is not
 *   the caller never restarts that silence. Quiet in the raw microphone still ends the turn too
 *   (nobody is speaking at all). A turn the room started, in which the server has heard no caller,
 *   is not ended by that silence (the caller may be about to speak): after NO_CALLER_MS of it the
 *   turn is dropped unsent and listening re-arms, the next phrase starting from the audio the
 *   server had already checked, so a caller who starts meanwhile loses no syllable.
 * - `fallback`: voice isolation on, but the answers stopped (stale, failed, or the server has no VAD).
 *   The browser's own Silero decides (loudness if that is not running either), and the turn ends at
 *   most FALLBACK_MAX_MS after the fallback began.
 */

/** This much quiet ends the caller's turn (see use-voice-session.ts for why 1.1 s). */
export const SILENCE_MS = 1100;
/** A pause this long offers the utterance so far, so STT can start during the wait. */
export const EARLY_MS = 350;
export const MAX_UTTERANCE_MS = 30_000;
/** Server answers this far behind the audio (or none this long after the phrase began): fallback. */
export const STALE_MS = 1200;
/** In fallback the turn ends at most this long after the fallback began. */
export const FALLBACK_MAX_MS = 6000;
/** A new offer needs this much new voice since the last one (a turn needs as much to start). */
export const REOFFER_VOICE_MS = 250;
/** Offers per turn where the server cannot tell who speaks (each one is an STT request). */
export const MAX_OFFERS_LOCAL = 3;
/** Audio with no caller in it (the server's account) after which a room-started turn is dropped. */
export const NO_CALLER_MS = 2000;
/**
 * Less caller speech than this in a phrase is not yet the caller: a colleague's first syllable can
 * leak through isolation while it settles at the phrase start (measured: 96-160 ms).
 */
export const MIN_CALLER_SPEECH_MS = 200;

export type EndpointMode = 'mic' | 'caller' | 'fallback';

/** One answer of POST /playground/listen (times: audio ms in the phrase). */
export interface CallerActivity {
  turnId: number;
  seq: number;
  chunk: number;
  startMs?: number;
  endMs?: number;
  processedMs?: number | null;
  speech?: boolean;
  speechMs?: number | null;
  firstSpeechMs?: number | null;
  lastSpeechEndMs?: number | null;
  status?: string;
  isolationMs?: number;
  vadMs?: number;
}

export interface EndpointConfig {
  silenceMs: number;
  earlyMs: number;
  maxMs: number;
  staleMs: number;
  fallbackMaxMs: number;
  maxOffersLocal: number;
  reofferVoiceMs: number;
  noCallerMs: number;
}

export type EndpointAction =
  | { kind: 'none' }
  /** Offer the utterance so far (prefetch its STT). */
  | { kind: 'speculate' }
  /** The caller went on: the utterance offered is stale. */
  | { kind: 'resumed' }
  /**
   * The turn is over. `useOffered`: the utterance offered at the pause may stand for the turn (the
   * microphone's own pause held). Otherwise the whole recording goes, and the server reuses the
   * offered words only if the caller said nothing after them.
   */
  | { kind: 'finalize'; reason: 'silence' | 'maximum' | 'fallback_timeout'; useOffered: boolean }
  /**
   * Only the room so far: drop the turn unsent and listen again. `from`: page time the next phrase
   * should be streamed from (the end of what the server checked), so nothing after it is lost.
   */
  | { kind: 'drop'; from: number };

export interface EndpointFrame {
  /** The raw microphone is above the hook's release threshold. */
  loud: boolean;
  /** The browser's Silero hears speech now (null: not running). */
  neural: boolean | null;
}

export interface EndpointSnapshot {
  mode: EndpointMode;
  /** The caller's silence in audio ms by the server's account (caller mode), else null. */
  callerSilenceMs: number | null;
  /** How far the server's answers are behind the audio (ms), else null. */
  lagMs: number | null;
  offers: number;
  why: string;
}

const NONE: EndpointAction = { kind: 'none' };

export class TurnEndpointer {
  readonly config: EndpointConfig;

  private callerAware = false;
  private turnId = -1;
  private seq = -1;
  private phraseStartAt: number | null = null;
  private startedAt = 0;
  private modeNow: EndpointMode = 'mic';
  private why = '';

  // mic / fallback: the last moment local evidence heard a voice
  private lastVoiceAt = 0;
  private voicedSinceOffer = 0;
  private lastFrameAt = 0;

  // caller: the newest answer
  private latest: CallerActivity | null = null;
  private lastChunk = -1;
  private broken = false;

  private fallbackSince = 0;
  private offered = false;
  /** The caller speech end (audio ms) the current offer was made at; -1 none. */
  private offeredAt = -1;
  private offers = 0;

  constructor(config?: Partial<EndpointConfig>) {
    this.config = {
      silenceMs: SILENCE_MS,
      earlyMs: EARLY_MS,
      maxMs: MAX_UTTERANCE_MS,
      staleMs: STALE_MS,
      fallbackMaxMs: FALLBACK_MAX_MS,
      maxOffersLocal: MAX_OFFERS_LOCAL,
      reofferVoiceMs: REOFFER_VOICE_MS,
      noCallerMs: NO_CALLER_MS,
      ...config,
    };
  }

  /**
   * The caller started speaking (the hook's speech_started). `callerAware`: isolation on and the
   * phrase streamed; `phraseStartAt`: page time (performance.now()) of the phrase's first streamed
   * sample, which is audio ms 0 of the server's answers.
   */
  start(now: number, opts: { callerAware: boolean; turnId: number; seq: number; phraseStartAt: number | null }): void {
    // Answers that came in for this phrase while the turn was being confirmed still count.
    if (opts.turnId !== this.turnId || opts.seq !== this.seq) this.phrase(opts.turnId, opts.seq, opts.phraseStartAt);
    this.phraseStartAt = opts.phraseStartAt;
    this.callerAware = opts.callerAware;
    this.startedAt = now;
    this.lastVoiceAt = now;
    this.lastFrameAt = now;
    this.voicedSinceOffer = 0;
    this.fallbackSince = 0;
    this.offered = false;
    this.offeredAt = -1;
    this.offers = 0;
    this.why = '';
    this.modeNow = this.callerAware ? 'caller' : 'mic';
  }

  /** A new phrase began streaming (before `start`): answers for any other are dropped. */
  phrase(turnId: number, seq: number, phraseStartAt: number | null): void {
    this.turnId = turnId;
    this.seq = seq;
    this.phraseStartAt = phraseStartAt;
    this.latest = null;
    this.lastChunk = -1;
    this.broken = false;
  }

  /** A server answer. Answers for another turn or phrase, or older than one already seen, are ignored. */
  activity(a: CallerActivity): boolean {
    if (a.turnId !== this.turnId || a.seq !== this.seq || a.chunk <= this.lastChunk) return false;
    this.lastChunk = a.chunk;
    this.latest = a;
    return true;
  }

  /** The stream failed (a piece was refused or lost): the server cannot answer for this phrase. */
  streamBroken(): void {
    this.broken = true;
  }

  get mode(): EndpointMode {
    return this.modeNow;
  }

  /** The hook offered the utterance (speculate). */
  noteOffered(): void {
    this.offered = true;
    this.offers += 1;
    this.voicedSinceOffer = 0;
    this.offeredAt = this.latest?.lastSpeechEndMs ?? 0;
  }

  /** The caller's silence by the server's account, or null when its answers cannot be used now. */
  private callerSilence(now: number): { silence: number; lag: number } | null {
    const a = this.latest;
    if (!this.callerAware || this.broken || this.phraseStartAt === null) return null;
    const audioNow = now - this.phraseStartAt;
    if (!a) {
      // Nothing yet: wait for the first answer as long as an answer may lag.
      if (audioNow > this.config.staleMs) this.why = 'no_answer';
      return audioNow > this.config.staleMs ? null : { silence: 0, lag: audioNow };
    }
    if (a.status !== 'ok' || a.processedMs == null) {
      this.why = a.status ?? 'no_activity';
      return null;
    }
    const lag = audioNow - a.processedMs;
    if (lag > this.config.staleMs) {
      this.why = 'stale';
      return null;
    }
    // No caller speech yet in this phrase: the silence runs from its start.
    return { silence: a.processedMs - (a.lastSpeechEndMs ?? 0), lag };
  }

  /** One animation frame while the caller's turn is open. */
  frame(now: number, input: EndpointFrame): EndpointAction {
    const frameMs = Math.min(100, Math.max(0, now - this.lastFrameAt));
    this.lastFrameAt = now;
    const elapsed = now - this.startedAt;

    if (this.callerAware) {
      const server = this.callerSilence(now);
      if (server) {
        if (this.modeNow !== 'caller') this.why = 'answers_back';
        this.modeNow = 'caller';
        return this.callerFrame(now, elapsed, server.silence, input);
      }
      if (this.modeNow !== 'fallback') {
        this.modeNow = 'fallback';
        // The bound counts from the first fallback in the turn: answers that come and go never extend it.
        if (!this.fallbackSince) this.fallbackSince = now;
        // From the caller's last speech the server heard, not from now.
        const heard = this.latest?.lastSpeechEndMs;
        this.lastVoiceAt = heard != null && this.phraseStartAt !== null ? this.phraseStartAt + heard : now;
        this.voicedSinceOffer = 0;
      }
      return this.localFrame(now, elapsed, input.neural ?? input.loud, frameMs, true);
    }
    return this.localFrame(now, elapsed, input.loud, frameMs, false);
  }

  /** Caller mode: the server's account of the caller decides. */
  private callerFrame(now: number, elapsed: number, silence: number, input: EndpointFrame): EndpointAction {
    if (input.loud) this.lastVoiceAt = now;
    const last = this.latest?.lastSpeechEndMs ?? 0;
    let resumed = false;
    if (this.offered && last > this.offeredAt) {
      // The caller spoke again after the offer: it no longer stands for the turn.
      this.offered = false;
      resumed = true;
    }
    const heard = (this.latest?.speechMs ?? 0) >= MIN_CALLER_SPEECH_MS;
    if ((!last || !heard) && this.latest?.processedMs != null) {
      // Nothing of the caller's yet: the room started this turn. It is not over (they may be about
      // to speak), but it is not kept open on the room either.
      if (this.latest.processedMs >= this.config.noCallerMs && this.phraseStartAt !== null) {
        this.why = 'no_caller';
        return { kind: 'drop', from: this.phraseStartAt + this.latest.processedMs };
      }
    } else if (silence >= this.config.silenceMs) {
      return { kind: 'finalize', reason: 'silence', useOffered: false };
    }
    // Nobody at all in the microphone for as long: over, whatever the server has not answered yet.
    if (now - this.lastVoiceAt >= this.config.silenceMs) return { kind: 'finalize', reason: 'silence', useOffered: false };
    if (elapsed >= this.config.maxMs) return { kind: 'finalize', reason: 'maximum', useOffered: false };
    if (resumed) return { kind: 'resumed' };
    // One offer per pause of the caller's: background never makes a new one.
    if (silence >= this.config.earlyMs && !this.offered && last > 0 && last !== this.offeredAt) {
      return { kind: 'speculate' };
    }
    return NONE;
  }

  /**
   * Mic and fallback modes: local evidence (loudness, or the browser's Silero in fallback). In mic
   * mode this is the hook's rule from before, step for step (finalize on silence, then the maximum,
   * then an offer), with offers capped (MAX_OFFERS_LOCAL, each after REOFFER_VOICE_MS of new voice).
   */
  private localFrame(now: number, elapsed: number, voice: boolean, frameMs: number, fallback: boolean): EndpointAction {
    let resumed = false;
    if (voice) {
      this.lastVoiceAt = now;
      this.voicedSinceOffer += frameMs;
      if (this.offered) {
        this.offered = false;
        resumed = true;
      }
    }
    const quiet = now - this.lastVoiceAt;
    if (quiet >= this.config.silenceMs) {
      return { kind: 'finalize', reason: 'silence', useOffered: !fallback };
    }
    if (elapsed >= this.config.maxMs) return { kind: 'finalize', reason: 'maximum', useOffered: false };
    if (fallback && now - this.fallbackSince >= this.config.fallbackMaxMs) {
      return { kind: 'finalize', reason: 'fallback_timeout', useOffered: false };
    }
    if (resumed) return { kind: 'resumed' };
    const mayOffer =
      this.offers === 0 ||
      (this.offers < this.config.maxOffersLocal && this.voicedSinceOffer >= this.config.reofferVoiceMs);
    if (quiet >= this.config.earlyMs && !this.offered && mayOffer) return { kind: 'speculate' };
    return NONE;
  }

  /**
   * Page time of the end of the caller's last speech, by the server's account (caller-aware turns),
   * or null (mic mode: the hook's own last loud moment stands).
   */
  speechEndedAt(): number | null {
    const end = this.latest?.lastSpeechEndMs;
    if (!this.callerAware || end == null || this.phraseStartAt === null) return null;
    return this.phraseStartAt + end;
  }

  snapshot(now: number): EndpointSnapshot {
    const server = this.callerAware ? this.callerSilence(now) : null;
    return {
      mode: this.modeNow,
      callerSilenceMs: server ? Math.round(server.silence) : null,
      lagMs: server ? Math.round(server.lag) : null,
      offers: this.offers,
      why: this.why,
    };
  }
}
