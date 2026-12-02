/**
 * Silero VAD in the browser, off the UI thread: an AudioWorklet taps the mic and sends 16 kHz
 * frames to a Web Worker that runs the model (public/voice/*). The page only receives the speech
 * probability of each 32 ms window. One worker per page (the model loads once), fresh state per
 * call. Anything that fails leaves `attach` resolving null, and the voice hook keeps its energy VAD.
 */
import { SpeechProbability } from './turn-gate';

const BASE = '/voice/';
/** A probability older than this is not used for decisions (the worker stalled or lags). */
const STALE_MS = 250;

let worker: Worker | null = null;
let workerReady: Promise<boolean> | null = null;
const listeners = new Set<(msg: WorkerMessage) => void>();
const worklets = new WeakMap<BaseAudioContext, Promise<void>>();

type WorkerMessage =
  | { t: 'ready' }
  | { t: 'error'; message: string }
  | { t: 'prob'; p: number; at: number; ms: number; dropped: number };

function getWorker(): Promise<boolean> {
  if (workerReady) return workerReady;
  workerReady = new Promise<boolean>((resolve) => {
    try {
      worker = new Worker(`${BASE}vad.worker.mjs`, { type: 'module' });
    } catch {
      resolve(false);
      return;
    }
    const timer = setTimeout(() => resolve(false), 15_000);
    worker.onmessage = (e: MessageEvent<WorkerMessage>) => {
      if (e.data.t === 'ready') {
        clearTimeout(timer);
        resolve(true);
      } else if (e.data.t === 'error') {
        clearTimeout(timer);
        console.warn('[VOICE] neural VAD unavailable:', e.data.message);
        resolve(false);
      }
      listeners.forEach((l) => l(e.data));
    };
    worker.onerror = () => {
      clearTimeout(timer);
      resolve(false);
    };
    worker.postMessage({ t: 'init', base: BASE });
  });
  // A failure is not retried within this page view (no repeated 15 MB downloads).
  return workerReady;
}

function loadWorklet(context: BaseAudioContext): Promise<void> {
  let loaded = worklets.get(context);
  if (!loaded) {
    loaded = context.audioWorklet.addModule(`${BASE}vad-capture.worklet.js`);
    worklets.set(context, loaded);
  }
  return loaded;
}

export interface NeuralVadSnapshot {
  engine: 'silero' | 'energy';
  prob: number;
  inferenceMs: number;
  dropped: number;
}

export class NeuralVad {
  readonly speech = new SpeechProbability();
  private node: AudioWorkletNode | null;
  private readonly context: AudioContext;
  private readonly listener: (msg: WorkerMessage) => void;
  private lastAtPage = 0;
  private inferenceMs = 0;
  private dropped = 0;

  private constructor(context: AudioContext, node: AudioWorkletNode) {
    this.context = context;
    this.node = node;
    this.listener = (msg) => {
      if (msg.t !== 'prob') return;
      // The frame's AudioContext time → page time (performance.now()).
      const atPage = performance.now() - (this.context.currentTime - msg.at) * 1000;
      this.lastAtPage = performance.now();
      this.inferenceMs = msg.ms;
      this.dropped = msg.dropped;
      this.speech.push(msg.p, atPage);
    };
  }

  /** Start Silero on `source`. Null when the browser or the files cannot run it. */
  static async attach(context: AudioContext, source: AudioNode): Promise<NeuralVad | null> {
    try {
      if (typeof AudioWorkletNode === 'undefined' || typeof Worker === 'undefined') return null;
      const [ok] = await Promise.all([getWorker(), loadWorklet(context)]);
      if (!ok || !worker) return null;
      const node = new AudioWorkletNode(context, 'callmind-vad-capture', { numberOfInputs: 1, numberOfOutputs: 0 });
      const channel = new MessageChannel();
      worker.postMessage({ t: 'attach', port: channel.port2 }, [channel.port2]);
      node.port.postMessage({ t: 'port', port: channel.port1 }, [channel.port1]);
      source.connect(node);
      const vad = new NeuralVad(context, node);
      listeners.add(vad.listener);
      return vad;
    } catch (err) {
      console.warn('[VOICE] neural VAD could not start:', err);
      return null;
    }
  }

  /** Fresh probabilities are arriving: decisions may use them. */
  get live(): boolean {
    return !!this.node && performance.now() - this.lastAtPage < STALE_MS;
  }

  snapshot(): NeuralVadSnapshot {
    return {
      engine: this.live ? 'silero' : 'energy',
      prob: this.speech.latest,
      inferenceMs: this.inferenceMs,
      dropped: this.dropped,
    };
  }

  detach(): void {
    listeners.delete(this.listener);
    const node = this.node;
    this.node = null;
    if (!node) return;
    node.port.postMessage({ t: 'stop' });
    try {
      node.disconnect();
    } catch {
      /* already disconnected */
    }
    worker?.postMessage({ t: 'detach' });
    this.speech.reset();
  }
}
