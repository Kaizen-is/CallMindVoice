/**
 * What the public demo's server and browser halves agree on. Kept free of
 * server-only imports so the page can use it too.
 */
import type { Locale } from '@/lib/types';

export type DemoLang = 'uz' | 'ru';

export function demoLang(value: unknown): DemoLang {
  return value === 'ru' ? 'ru' : 'uz';
}

/**
 * Each demo request answers with newline-delimited JSON events, so one round
 * trip carries everything a turn produces as soon as it exists: what the STT
 * heard, the reply text, then the reply's voice one sentence at a time.
 */
export type DemoEvent =
  | { t: 'call'; callId: string; voiceFilter?: boolean; voiceIsolation?: boolean }
  | { t: 'heard'; text: string; speaker?: SpeakerCheck; isolation?: IsolationReport }
  | { t: 'reply'; text: string; lang: Locale; end: 'transfer' | null; ms?: Record<string, number> }
  /** The reply so far, grown by the next sentence about to be voiced. */
  | { t: 'more'; text: string }
  /** The turn is complete: the whole reply, and whether the call ends with it. */
  | { t: 'final'; text: string; end: 'transfer' | null; ms?: Record<string, number>; turn?: string | null }
  /**
   * Mono 16-bit PCM, base64: 8 kHz, or `rate` when the Playground voices a call
   * with a model that renders more (BRB, ElevenLabs: 24 kHz).
   */
  | { t: 'audio'; pcm: string; rate?: number; bytes?: Uint8Array }
  /** A pre-rendered "one moment" to fill the silence while the agent thinks. Same format. */
  | { t: 'filler'; pcm: string; rate?: number; afterMs?: number; bytes?: Uint8Array }
  /** No voice could be rendered: the browser should speak the line itself. */
  | { t: 'voice'; ok: false }
  | { t: 'error'; code: string }
  | { t: 'done' };

/** What the server's voice isolation did with a phrase (VOICE_ISOLATION_BROWSER; backend/app/audio/isolation.py). */
export interface IsolationReport {
  status: 'ran' | 'failed' | 'unavailable' | 'skipped' | 'disabled';
  model: string;
  ms: number;
  levelInDb: number | null;
  levelOutDb: number | null;
  /** Started from the model state learned on the call's first phrase. */
  continued: boolean;
  /** Isolated while the caller spoke (the phrase was streamed); `ms` is then only the wait at its end. */
  streamed?: boolean;
  /** How far the phrase's voice was below the caller's own (null: first phrase). */
  belowCallerDb?: number | null;
  /** Far quieter than the caller: the room, so STT heard nothing. */
  background?: boolean;
  error: string | null;
}

/**
 * What the server's speaker check did with a phrase (SPEAKER_CHECK; backend/app/audio/speaker.py):
 * the caller's voice learned from their first turn, other people's voices muted before STT.
 */
export interface SpeakerCheck {
  status: 'enrolled' | 'checked' | 'learning' | 'no_speech' | 'unavailable';
  keptMs: number;
  mutedMs: number;
  threshold: number;
  ms: number;
  pieces: { startMs: number; endMs: number; score: number | null; kept: boolean }[];
}
