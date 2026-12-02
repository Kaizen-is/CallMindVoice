// The browser's neural VAD: the downsampler the capture worklet uses, the Silero stream the worker
// runs (the same file, on onnxruntime-web, here in Node), the hysteresis the voice hook asks, on
// real recordings from benchmarks/stt-uz (real people reading Uzbek).
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import * as ort from 'onnxruntime-web';

import { Downsampler, VAD_WINDOW } from '../../public/voice/downsample.mjs';
import { SileroStream } from '../../public/voice/silero-stream.mjs';
import { SpeechProbability } from '../../src/lib/voice/turn-gate.ts';

const root = new URL('../../', import.meta.url);
ort.env.wasm.numThreads = 1;

/** 16-bit mono WAV → Float32Array (these files are 16 kHz with a 44-byte header). */
function wav(name) {
  const buf = readFileSync(new URL(`benchmarks/stt-uz/${name}.wav`, root));
  const view = new DataView(buf.buffer, buf.byteOffset, buf.byteLength);
  assert.equal(view.getUint32(24, true), 16000);
  const out = new Float32Array((buf.byteLength - 44) / 2);
  for (let i = 0; i < out.length; i++) out[i] = view.getInt16(44 + i * 2, true) / 32768;
  return out;
}

function withSilence(speech, padSec = 1) {
  const out = new Float32Array(speech.length + 2 * 16000 * padSec);
  out.set(speech, 16000 * padSec);
  return out;
}

function clicks(n) {
  // A key press every 180 ms: a short decaying burst (deterministic noise).
  const out = new Float32Array(n);
  let seed = 7;
  const rnd = () => ((seed = (seed * 1103515245 + 12345) % 2 ** 31) / 2 ** 31) * 2 - 1;
  for (let at = 4800; at < n - 200; at += 2880) for (let i = 0; i < 80; i++) out[at + i] += 0.5 * rnd() * Math.exp(-i / 12);
  return out;
}

let session;
async function silero() {
  session ??= await ort.InferenceSession.create(new URL('models/silero-vad/silero_vad.onnx', root).pathname.replace(/^\/(\w:)/, '$1'));
  return new SileroStream(ort, session);
}

async function probabilities(samples) {
  const stream = await silero();
  const probs = [];
  for (let at = 0; at + VAD_WINDOW <= samples.length; at += VAD_WINDOW) probs.push(await stream.prob(samples.subarray(at, at + VAD_WINDOW)));
  return probs;
}

test('the downsampler turns 48 kHz into 512-sample 16 kHz frames and keeps a tone', () => {
  const frames = [];
  const down = new Downsampler(48000, (f) => frames.push(f));
  const tone = Float32Array.from({ length: 48000 }, (_, i) => Math.sin((2 * Math.PI * 300 * i) / 48000));
  for (let i = 0; i < tone.length; i += 128) down.push(tone.subarray(i, i + 128)); // render quanta
  assert.equal(frames.length, Math.floor(16000 / 512));
  const rms = Math.sqrt(frames[10].reduce((s, x) => s + x * x, 0) / 512);
  assert.ok(Math.abs(rms - Math.SQRT1_2) < 0.02, `rms ${rms}`);
});

test('44.1 kHz input gives the right number of frames too', () => {
  let count = 0;
  const down = new Downsampler(44100, () => count++);
  down.push(new Float32Array(44100 * 2));
  assert.equal(count, Math.floor(32000 / 512));
});

test('Silero in the browser code hears a real speaker and not the silence around them', async () => {
  const probs = await probabilities(withSilence(wav('01')));
  const window = (sec) => probs[Math.floor((sec * 16000) / VAD_WINDOW)];
  const silent = probs.slice(0, 25); // the first 0.8 s
  assert.ok(Math.max(...silent) < 0.2, `silence max ${Math.max(...silent)}`);
  const speech = probs.slice(Math.floor(1.6 * 31.25), Math.floor(4 * 31.25));
  assert.ok(speech.filter((p) => p > 0.5).length > speech.length * 0.7, 'mostly speech while they talk');
  assert.ok(window(8.2) < 0.35, 'silence again after them');
});

test('typing alone is not speech, and does not hide a speaker', async () => {
  const typing = clicks(16000 * 3);
  const alone = await probabilities(typing);
  assert.ok(Math.max(...alone) < 0.5, `typing max ${Math.max(...alone)}`);
  const speech = withSilence(wav('03'));
  const mixed = speech.map((x, i) => x + (i < typing.length ? typing[i] : 0));
  const probs = await probabilities(mixed);
  assert.ok(probs.some((p) => p > 0.8));
});

test('each call starts from a fresh state', async () => {
  const stream = await silero();
  const a = withSilence(wav('02')).subarray(16000, 16000 + VAD_WINDOW * 20);
  for (let i = 0; i < 20; i++) await stream.prob(a.subarray(i * VAD_WINDOW, (i + 1) * VAD_WINDOW));
  stream.reset();
  const quiet = await stream.prob(new Float32Array(VAD_WINDOW));
  assert.ok(quiet < 0.2);
});

test('hysteresis: speech starts at 0.5 and ends only below 0.35', () => {
  const s = new SpeechProbability();
  s.push(0.4, 100);
  assert.equal(s.isSpeech, false);
  s.push(0.6, 132);
  assert.equal(s.isSpeech, true);
  s.push(0.4, 164); // a dip that is not silence
  assert.equal(s.isSpeech, true);
  assert.ok(s.speechSince(150));
  s.push(0.2, 196);
  assert.equal(s.isSpeech, false);
  assert.equal(s.speechSince(170), false);
  s.reset();
  assert.equal(s.speechSince(0), false);
});
