// Web Worker: runs Silero VAD (onnxruntime-web, WebAssembly, one thread) on the frames the capture
// worklet sends, and posts each window's speech probability to the page. One worker per page; the
// model is loaded once and the stream state is reset for every call.
import { SileroStream } from './silero-stream.mjs';

const MAX_BACKLOG = 8; // frames (256 ms): if inference falls behind, the oldest are dropped

let stream = null;
let ready = null;
let queue = [];
let busy = false;
let input = null;
let dropped = 0;

async function init(base) {
  const ort = await import(`${base}vendor/ort.wasm.min.mjs`);
  ort.env.wasm.wasmPaths = `${base}vendor/`;
  ort.env.wasm.numThreads = 1; // no cross-origin isolation needed
  const session = await ort.InferenceSession.create(`${base}vendor/silero_vad.onnx`, {
    executionProviders: ['wasm'],
  });
  stream = new SileroStream(ort, session);
}

async function pump() {
  if (busy || !stream) return;
  busy = true;
  try {
    while (queue.length) {
      const { frame, at } = queue.shift();
      const started = performance.now();
      const p = await stream.prob(frame);
      self.postMessage({ t: 'prob', p, at, ms: performance.now() - started, dropped });
    }
  } catch (err) {
    self.postMessage({ t: 'error', message: String(err?.message ?? err) });
  } finally {
    busy = false;
  }
}

self.onmessage = (e) => {
  const msg = e.data;
  if (msg.t === 'init') {
    ready ??= init(msg.base);
    ready.then(
      () => self.postMessage({ t: 'ready' }),
      (err) => self.postMessage({ t: 'error', message: String(err?.message ?? err) }),
    );
  } else if (msg.t === 'attach') {
    // A new call: fresh state, frames from this call's worklet only.
    if (input) input.onmessage = null;
    queue = [];
    dropped = 0;
    stream?.reset();
    input = msg.port;
    input.onmessage = (m) => {
      if (m.data?.t !== 'frame') return;
      queue.push(m.data);
      if (queue.length > MAX_BACKLOG) {
        queue.shift();
        dropped++;
      }
      void pump();
    };
  } else if (msg.t === 'detach') {
    if (input) input.onmessage = null;
    input = null;
    queue = [];
    stream?.reset();
  }
};
