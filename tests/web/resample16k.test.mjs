// The phrase stream's 16 kHz capture (public/voice/resample16k.mjs): the speech band passes, and
// what lies above 8 kHz does not fold back into it (the VAD's boxcar downsampler lets it through).
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { Downsampler } from '../../public/voice/downsample.mjs';
import { FRAME, Resampler16k } from '../../public/voice/resample16k.mjs';

function tone(hz, rate, seconds = 1) {
  const out = new Float32Array(Math.round(rate * seconds));
  for (let i = 0; i < out.length; i++) out[i] = 0.5 * Math.sin((2 * Math.PI * hz * i) / rate);
  return out;
}

function through(Make, input, rate) {
  const frames = [];
  const r = new Make(rate, (f) => frames.push(f));
  for (let i = 0; i < input.length; i += 128) r.push(input.subarray(i, i + 128)); // render quanta
  const out = new Float32Array(frames.length * FRAME);
  frames.forEach((f, k) => out.set(f, k * FRAME));
  return out;
}

function rmsDb(x, skip = 400) {
  let s = 0;
  for (let i = skip; i < x.length; i++) s += x[i] * x[i];
  return 10 * Math.log10(s / Math.max(1, x.length - skip) + 1e-20);
}

for (const rate of [48000, 44100]) {
  test(`${rate} Hz: speech-band tones pass at full level, at 16 kHz`, () => {
    for (const hz of [300, 1000, 3000, 6000]) {
      const out = through(Resampler16k, tone(hz, rate), rate);
      assert.ok(Math.abs(out.length - 16000) <= FRAME, `${out.length} samples`);
      assert.ok(Math.abs(rmsDb(out) - rmsDb(tone(hz, 16000))) < 1, `${hz} Hz: ${rmsDb(out).toFixed(1)} dB`);
    }
  });

  test(`${rate} Hz: tones above 8 kHz do not fold back into the speech band`, () => {
    for (const hz of [9000, 12000, 15000]) {
      const ours = rmsDb(through(Resampler16k, tone(hz, rate), rate)) - rmsDb(tone(hz, 16000));
      const boxcar = rmsDb(through(Downsampler, tone(hz, rate), rate)) - rmsDb(tone(hz, 16000));
      assert.ok(ours < -40, `${hz} Hz folds back at ${ours.toFixed(1)} dB`);
      assert.ok(ours < boxcar - 20, `${hz} Hz: ours ${ours.toFixed(1)} dB, boxcar ${boxcar.toFixed(1)} dB`);
    }
  });
}
