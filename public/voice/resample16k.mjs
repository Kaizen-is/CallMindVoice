/**
 * Microphone audio at the AudioContext rate (44.1/48 kHz) → 16 kHz for speech recognition, in
 * frames of 512 samples. Unlike `Downsampler` (a boxcar average, enough to detect speech), this
 * low-passes properly before decimating, so nothing above 8 kHz folds back into the speech band:
 * a 63-tap Blackman-windowed sinc at the input rate (cutoff 7.2 kHz), then the 16 kHz samples read
 * off the filtered signal by linear interpolation. Shared by the phrase-stream capture worklet and
 * the unit tests (tests/web/resample16k.test.mjs).
 */
export const OUT_RATE = 16000;
export const FRAME = 512;
const TAPS = 63;
const CUTOFF_HZ = 7200;

function lowpass(rate) {
  const h = new Float32Array(TAPS);
  const fc = CUTOFF_HZ / rate;
  const mid = (TAPS - 1) / 2;
  let sum = 0;
  for (let i = 0; i < TAPS; i++) {
    const n = i - mid;
    const sinc = n === 0 ? 2 * fc : Math.sin(2 * Math.PI * fc * n) / (Math.PI * n);
    const w = 0.42 - 0.5 * Math.cos((2 * Math.PI * i) / (TAPS - 1)) + 0.08 * Math.cos((4 * Math.PI * i) / (TAPS - 1));
    h[i] = sinc * w;
    sum += h[i];
  }
  for (let i = 0; i < TAPS; i++) h[i] /= sum;
  return h;
}

export class Resampler16k {
  constructor(inputRate, onFrame) {
    this.h = lowpass(inputRate);
    this.hist = new Float32Array(TAPS * 2); // the last TAPS inputs, written twice: no wrap in the dot product
    this.at = 0;
    this.step = inputRate / OUT_RATE; // input samples per output sample
    this.next = 0; // position (in filtered samples) of the next output sample
    this.pos = 0; // filtered samples so far
    this.prev = 0; // the previous filtered sample, for interpolation
    this.onFrame = onFrame;
    this.frame = new Float32Array(FRAME);
    this.filled = 0;
  }

  push(samples) {
    const { h, hist } = this;
    for (let i = 0; i < samples.length; i++) {
      hist[this.at] = samples[i];
      hist[this.at + TAPS] = samples[i];
      this.at = (this.at + 1) % TAPS;
      let y = 0;
      for (let k = 0; k < TAPS; k++) y += h[k] * hist[this.at + k];
      // The output samples that fall between the previous filtered sample and this one.
      while (this.next <= this.pos) {
        const frac = this.next - (this.pos - 1);
        this.frame[this.filled++] = this.prev + (y - this.prev) * frac;
        this.next += this.step;
        if (this.filled === FRAME) {
          this.onFrame(this.frame);
          this.frame = new Float32Array(FRAME);
          this.filled = 0;
        }
      }
      this.prev = y;
      this.pos++;
    }
  }
}
