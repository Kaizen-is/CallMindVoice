/**
 * Speech to speech in the browser: the Playground's live call with gemini-4-live, through the Python
 * bridge at /api/playground/sts (backend/app/sts.py). No STT, LLM or TTS of ours: the microphone goes
 * up as 16 kHz PCM in 100 ms pieces, the agent's voice comes back as 24 kHz PCM and is played as it
 * arrives. Google decides when the caller has finished; when the caller talks over the agent it says
 * `interrupted` and the queued voice is dropped here.
 */
import { VOICE_MIC_CONSTRAINTS } from '@/lib/audio';

export interface StsVoice {
  id: string;
  name: string;
  gender: 'male' | 'female' | 'neutral';
  lang: string;
  /** The voice's home language in words (Turkish, Persian, Arabic…): its accent. */
  language?: string;
  persona: string;
  pitch?: string;
  note?: string;
}

export interface StsModel {
  id: string;
  name: string;
  vendor: string;
  detail: string;
  setup: string;
  available: boolean;
}

/** What the Playground gets from GET /views/playground (`sts`). */
export interface StsInfo {
  available: boolean;
  models: StsModel[];
  voices: StsVoice[];
  /** The voice a first call uses. */
  defaultVoice?: string;
}

export interface StsSearch {
  query: string;
  hits: Array<{ title: string; heading: string }>;
  confidence: number;
  ms: number;
  failed?: boolean;
  /** open_page: the model read a whole catalog page (`hits[0]` is it). */
  open?: boolean;
}

export interface StsCitation {
  documentTitle: string;
  heading?: string | null;
  snippet?: string;
}

export type StsEvent =
  | { type: 'ready'; callId: string; voice: string; isolation: boolean }
  | { type: 'heard'; text: string }
  | { type: 'said'; text: string }
  | { type: 'turn'; heard: string; said: string; citations: StsCitation[] }
  | { type: 'search'; search: StsSearch }
  | { type: 'interrupted' }
  | { type: 'speaking'; on: boolean }
  | { type: 'latency'; ms: number }
  | { type: 'usage'; total: number | null }
  | { type: 'goAway'; timeLeft: string | null }
  | { type: 'isolation'; on: boolean }
  | { type: 'error'; code: string; detail?: string }
  | { type: 'closed'; code: number | null; reason: string };

const RATE_IN = 16000;
const PIECE = 1600; // 100 ms at 16 kHz
const RATE_OUT = 24000;
const LOUD_RMS = 0.015; // the caller is talking (raw microphone, after the browser's gain control)
const QUIET_MS = 600;

function toBase64(bytes: Uint8Array): string {
  let s = '';
  for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(s);
}

function fromBase64(data: string): Uint8Array {
  const bin = atob(data);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

export function stsSocketUrl(): string {
  return `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api/playground/sts`;
}

export interface StsStart {
  agentId: string;
  voice: string;
  isolation: boolean;
  /** Pin the reply language (uz/ru/en); otherwise it follows the caller. */
  language?: string;
  pinLanguage?: boolean;
}

/** One STS call: microphone up, voice down, events out. */
export class StsClient {
  private ws: WebSocket | null = null;
  private ctx: AudioContext | null = null;
  private mic: MediaStream | null = null;
  private node: AudioWorkletNode | null = null;
  private ready = false;
  private muted = false;
  private piece = new Float32Array(PIECE);
  private filled = 0;
  private nextPlay = 0;
  private playing = new Set<AudioBufferSourceNode>();
  private lastLoud = 0;
  private speaking = false;
  private turnAudio = false;
  private ended = false;
  level = 0;

  constructor(
    private readonly start: StsStart,
    private readonly onEvent: (event: StsEvent) => void,
  ) {}

  async open(): Promise<void> {
    this.mic = await navigator.mediaDevices.getUserMedia({ audio: VOICE_MIC_CONSTRAINTS });
    this.ctx = new AudioContext();
    await this.ctx.resume();
    await this.ctx.audioWorklet.addModule('/voice/pcm16k-capture.worklet.js');
    const node = new AudioWorkletNode(this.ctx, 'callmind-pcm16k-capture', { numberOfInputs: 1, numberOfOutputs: 0 });
    node.port.onmessage = (e: MessageEvent<{ t: string; frame: Float32Array }>) => {
      if (e.data?.t === 'frame') this.onFrame(e.data.frame);
    };
    this.ctx.createMediaStreamSource(this.mic).connect(node);
    node.port.postMessage({ t: 'start' });
    this.node = node;

    const ws = new WebSocket(stsSocketUrl());
    this.ws = ws;
    ws.onopen = () => ws.send(JSON.stringify({ start: this.start }));
    ws.onmessage = (e) => this.onMessage(String(e.data));
    ws.onclose = (e) => {
      if (!this.ended) this.onEvent({ type: 'closed', code: e.code, reason: e.reason });
      this.cleanup();
    };
    ws.onerror = () => this.onEvent({ type: 'error', code: 'socket' });
  }

  setMuted(on: boolean) {
    this.muted = on;
  }

  setIsolation(on: boolean) {
    this.send({ isolation: on });
  }

  stop() {
    this.ended = true;
    this.send({ stop: true });
    try {
      this.ws?.close();
    } catch {
      /* already closed */
    }
    this.cleanup();
  }

  private send(message: object) {
    if (this.ws?.readyState === WebSocket.OPEN) this.ws.send(JSON.stringify(message));
  }

  private onFrame(frame: Float32Array) {
    let sum = 0;
    for (let i = 0; i < frame.length; i++) sum += frame[i] * frame[i];
    const rms = Math.sqrt(sum / Math.max(1, frame.length));
    this.level = rms;
    const now = performance.now();
    // While the agent's voice plays, the microphone hears it too: that is not the caller talking
    // (it made the reply time read 0.0 s).
    if (rms > LOUD_RMS && !this.muted && this.playing.size === 0) {
      this.speaking = true;
      this.lastLoud = now;
    } else if (this.speaking && now - this.lastLoud > QUIET_MS) {
      this.speaking = false;
    }
    let at = 0;
    while (at < frame.length) {
      const n = Math.min(PIECE - this.filled, frame.length - at);
      this.piece.set(frame.subarray(at, at + n), this.filled);
      this.filled += n;
      at += n;
      if (this.filled === PIECE) {
        this.flush();
        this.filled = 0;
      }
    }
  }

  private flush() {
    if (!this.ready || this.muted) return;
    const out = new Int16Array(PIECE);
    for (let i = 0; i < PIECE; i++) {
      const s = Math.max(-1, Math.min(1, this.piece[i]));
      out[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
    }
    this.send({ audio: toBase64(new Uint8Array(out.buffer)) });
  }

  private onMessage(raw: string) {
    let m: Record<string, unknown>;
    try {
      m = JSON.parse(raw);
    } catch {
      return;
    }
    if (m.ready) {
      const r = m.ready as { callId: string; voice: string; isolation: boolean };
      this.ready = true;
      this.onEvent({ type: 'ready', ...r });
    }
    if (typeof m.audio === 'string') this.play(m.audio);
    if (typeof m.heard === 'string') this.onEvent({ type: 'heard', text: m.heard });
    if (typeof m.said === 'string') this.onEvent({ type: 'said', text: m.said });
    if (m.interrupted) {
      this.stopPlayback();
      this.turnAudio = false;
      this.onEvent({ type: 'interrupted' });
    }
    if (m.turn) {
      this.turnAudio = false;
      this.onEvent({ type: 'turn', ...(m.turn as { heard: string; said: string; citations: StsCitation[] }) });
    }
    if (m.search) this.onEvent({ type: 'search', search: m.search as StsSearch });
    if (m.usage) {
      const u = m.usage as { totalTokenCount?: number };
      this.onEvent({ type: 'usage', total: u.totalTokenCount ?? null });
    }
    if (m.goAway) this.onEvent({ type: 'goAway', timeLeft: (m.goAway as { timeLeft?: string }).timeLeft ?? null });
    if (typeof m.isolation === 'boolean') this.onEvent({ type: 'isolation', on: m.isolation });
    if (typeof m.error === 'string') this.onEvent({ type: 'error', code: m.error, detail: m.detail as string });
    if (m.closed) {
      const c = m.closed as { code: number | null; reason: string };
      this.ended = true;
      this.onEvent({ type: 'closed', code: c.code, reason: c.reason });
    }
  }

  private play(data: string) {
    const ctx = this.ctx;
    if (!ctx) return;
    if (!this.turnAudio) {
      this.turnAudio = true;
      // Reply time: from the caller's last loud moment (the server's end-of-speech wait included).
      const since = performance.now() - this.lastLoud;
      if (this.lastLoud && since < 15000) this.onEvent({ type: 'latency', ms: since });
    }
    const bytes = fromBase64(data);
    const pcm = new Int16Array(bytes.buffer, bytes.byteOffset, bytes.length >> 1);
    if (!pcm.length) return;
    const buffer = ctx.createBuffer(1, pcm.length, RATE_OUT);
    const channel = buffer.getChannelData(0);
    for (let i = 0; i < pcm.length; i++) channel[i] = pcm[i] / 32768;
    const src = ctx.createBufferSource();
    src.buffer = buffer;
    src.connect(ctx.destination);
    const at = Math.max(ctx.currentTime + 0.03, this.nextPlay);
    src.start(at);
    this.nextPlay = at + buffer.duration;
    if (!this.playing.size) this.onEvent({ type: 'speaking', on: true });
    this.playing.add(src);
    src.onended = () => {
      this.playing.delete(src);
      if (!this.playing.size) this.onEvent({ type: 'speaking', on: false });
    };
  }

  private stopPlayback() {
    for (const src of this.playing) {
      try {
        src.stop();
      } catch {
        /* already stopped */
      }
    }
    if (this.playing.size) this.onEvent({ type: 'speaking', on: false });
    this.playing.clear();
    this.nextPlay = 0;
  }

  private cleanup() {
    this.ready = false;
    this.stopPlayback();
    this.node?.port.postMessage({ t: 'stop' });
    this.node?.disconnect();
    this.node = null;
    this.mic?.getTracks().forEach((t) => t.stop());
    this.mic = null;
    this.ctx?.close().catch(() => {});
    this.ctx = null;
    this.level = 0;
  }
}

/** Voices grouped for a <select>: male, female, neutral. */
export function voicesByGender(voices: StsVoice[]): Array<[StsVoice['gender'], StsVoice[]]> {
  return (['female', 'male', 'neutral'] as const).map((g) => [g, voices.filter((v) => v.gender === g)]);
}

export function voiceLabel(v: StsVoice): string {
  return `${v.name} · ${v.language ?? v.lang}`;
}

export const STS_RATE_IN = RATE_IN;
