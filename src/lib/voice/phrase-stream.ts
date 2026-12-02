/**
 * The caller's phrase streamed to the server while they speak (16 kHz PCM, quarter-second pieces),
 * so voice isolation runs as they talk instead of after (backend/app/audio/live_isolation.py).
 *
 * The voice hook calls `begin` when a phrase may be starting (from a little before it: a short
 * ring buffer holds the last second), `mark` at a pause (the phrase so far, sent ahead), `end`
 * when it is final and `cancel` when it was nothing. `mark`/`end` return what the turn names:
 * the phrase's number and how many samples of it were sent. If any piece fails, they return null
 * and the turn simply uses its uploaded WAV, as before.
 *
 * Each piece's answer carries the caller's activity (src/lib/voice/endpointer.ts): it is passed to
 * `onActivity`, and a piece that fails is reported to `onBroken`. `startAt` is the page time
 * (performance.now()) of the phrase's first sample: audio ms 0 of those answers.
 */
import type { CallerActivity } from './endpointer';

const BASE = '/voice/';
const RATE = 16000;
const PIECE_SAMPLES = RATE / 4;
const PREROLL_MS = 300;
const RING_MS = 1000;

export interface PhraseMark {
  seq: number;
  samples: number;
}

export interface PieceOut {
  seq: number;
  offset: number;
  pcm: Blob;
  /** This piece's number in the phrase (0, 1, …). */
  chunk: number;
  /** The voice hook's turn the phrase belongs to. */
  turnId: number;
}

/** Sends one piece; resolves null when the server did not take it, else its answer (if it gave one). */
export type PostPiece = (piece: PieceOut) => Promise<{ activity?: CallerActivity } | null>;

const worklets = new WeakMap<BaseAudioContext, Promise<void>>();

function loadWorklet(context: BaseAudioContext): Promise<void> {
  let loaded = worklets.get(context);
  if (!loaded) {
    loaded = context.audioWorklet.addModule(`${BASE}pcm16k-capture.worklet.js`);
    worklets.set(context, loaded);
  }
  return loaded;
}

function toPcm16(parts: Float32Array[], total: number): Blob {
  const out = new Int16Array(total);
  let at = 0;
  for (const part of parts) {
    for (let i = 0; i < part.length; i++) {
      const s = Math.max(-1, Math.min(1, part[i]));
      out[at++] = s < 0 ? s * 0x8000 : s * 0x7fff;
    }
  }
  return new Blob([out.buffer], { type: 'application/octet-stream' });
}

export class PhraseStream {
  private node: AudioWorkletNode | null;
  private readonly context: AudioContext;
  private readonly post: PostPiece;
  private ring: { pcm: Float32Array; endAt: number }[] = [];
  private seq = -1;
  private turnId = -1;
  private chunk = 0;
  private active = false;
  /** Page time of the phrase's first sample (null until a frame is in). */
  startAt: number | null = null;
  onActivity: ((activity: CallerActivity) => void) | null = null;
  onBroken: ((seq: number) => void) | null = null;
  private pending: Float32Array[] = [];
  private pendingN = 0;
  private sent = 0;
  private broken = false;
  private chain: Promise<void> = Promise.resolve();

  private constructor(context: AudioContext, node: AudioWorkletNode, post: PostPiece) {
    this.context = context;
    this.node = node;
    this.post = post;
    node.port.onmessage = (e: MessageEvent<{ t: string; frame: Float32Array; at: number }>) => {
      if (e.data?.t !== 'frame') return;
      // The frame's AudioContext time → page time (performance.now()), like the neural VAD.
      const endAt = performance.now() - (this.context.currentTime - e.data.at) * 1000;
      this.onFrame(e.data.frame, endAt);
    };
    node.port.postMessage({ t: 'start' });
  }

  /** Tap `source`. Null when the browser cannot (the turn then always uploads its WAV). */
  static async attach(context: AudioContext, source: AudioNode, post: PostPiece): Promise<PhraseStream | null> {
    try {
      if (typeof AudioWorkletNode === 'undefined') return null;
      await loadWorklet(context);
      const node = new AudioWorkletNode(context, 'callmind-pcm16k-capture', { numberOfInputs: 1, numberOfOutputs: 0 });
      source.connect(node);
      return new PhraseStream(context, node, post);
    } catch (err) {
      console.warn('[VOICE] phrase stream could not start:', err);
      return null;
    }
  }

  private onFrame(pcm: Float32Array, endAt: number) {
    this.ring.push({ pcm, endAt });
    while (this.ring.length && endAt - this.ring[0].endAt > RING_MS) this.ring.shift();
    if (this.active) {
      if (this.startAt === null) this.startAt = endAt - (pcm.length / RATE) * 1000;
      this.add(pcm);
    }
  }

  /** The phrase being streamed (its number), or null. */
  get current(): number | null {
    return this.active ? this.seq : null;
  }

  private add(pcm: Float32Array) {
    this.pending.push(pcm);
    this.pendingN += pcm.length;
    if (this.pendingN >= PIECE_SAMPLES) this.flush();
  }

  /** Send what is waiting (pieces go one after another, in order). */
  private flush() {
    if (!this.pendingN) return;
    const blob = toPcm16(this.pending, this.pendingN);
    const seq = this.seq;
    const turnId = this.turnId;
    const offset = this.sent;
    const chunk = this.chunk++;
    this.sent += this.pendingN;
    this.pending = [];
    this.pendingN = 0;
    this.chain = this.chain.then(async () => {
      if (this.broken || seq !== this.seq) return;
      const reply = await this.post({ seq, offset, pcm: blob, chunk, turnId }).catch(() => null);
      if (seq !== this.seq) return; // an answer for a phrase that is over
      if (!reply) {
        this.broken = true;
        this.onBroken?.(seq);
      } else if (reply.activity) this.onActivity?.(reply.activity);
    });
  }

  /**
   * A phrase may be starting at `sinceMs` (page clock) for turn `turnId`: stream it, from a little
   * before — or from `fromAt` when that is earlier (a room-only turn just dropped: from the end of
   * what the server checked; the ring holds the last second).
   */
  begin(sinceMs: number, turnId = -1, fromAt?: number): number {
    this.cancel();
    this.seq += 1;
    this.turnId = turnId;
    this.chunk = 0;
    this.active = true;
    this.sent = 0;
    this.broken = false;
    this.startAt = null;
    this.chain = Promise.resolve();
    const from = fromAt !== undefined ? Math.min(fromAt, sinceMs - PREROLL_MS) : sinceMs - PREROLL_MS;
    for (const frame of this.ring) {
      if (frame.endAt < from) continue;
      if (this.startAt === null) this.startAt = frame.endAt - (frame.pcm.length / RATE) * 1000;
      this.add(frame.pcm);
    }
    return this.seq;
  }

  /** The phrase so far (sent ahead at a pause): what a turn names, or null if the stream failed. */
  mark(): PhraseMark | null {
    if (!this.active) return null;
    this.flush();
    return this.broken || !this.sent ? null : { seq: this.seq, samples: this.sent };
  }

  /** The phrase is final: stop streaming it. */
  end(): PhraseMark | null {
    const mark = this.mark();
    this.active = false;
    return mark;
  }

  /** It was nothing (a cough, the agent's echo): stop without sending the rest. */
  cancel() {
    this.active = false;
    this.pending = [];
    this.pendingN = 0;
  }

  detach() {
    this.cancel();
    const node = this.node;
    this.node = null;
    if (!node) return;
    node.port.postMessage({ t: 'stop' });
    node.port.onmessage = null;
    try {
      node.disconnect();
    } catch {
      /* already disconnected */
    }
  }
}
