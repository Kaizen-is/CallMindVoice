/**
 * Mic audio at the AudioContext rate (44.1/48 kHz) → 16 kHz frames of 512 samples (32 ms), the
 * window Silero VAD takes. Each output sample is the mean of the input samples that fall in its
 * slot (a boxcar low-pass, enough for speech detection). Shared by the capture worklet and the
 * unit tests (tests/web/neural-vad.test.mjs).
 */
export const VAD_RATE = 16000;
export const VAD_WINDOW = 512;

export class Downsampler {
  constructor(inputRate, onFrame) {
    this.step = inputRate / VAD_RATE; // input samples per output sample
    this.onFrame = onFrame;
    this.acc = 0;
    this.count = 0;
    this.due = this.step; // input position at which the next output sample closes
    this.pos = 0;
    this.frame = new Float32Array(VAD_WINDOW);
    this.filled = 0;
  }

  push(samples) {
    for (let i = 0; i < samples.length; i++) {
      this.acc += samples[i];
      this.count++;
      this.pos++;
      if (this.pos >= this.due) {
        this.frame[this.filled++] = this.acc / this.count;
        this.acc = 0;
        this.count = 0;
        this.due += this.step;
        if (this.filled === VAD_WINDOW) {
          this.onFrame(this.frame);
          this.frame = new Float32Array(VAD_WINDOW);
          this.filled = 0;
        }
      }
    }
  }
}
