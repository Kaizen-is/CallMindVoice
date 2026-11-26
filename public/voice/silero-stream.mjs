/**
 * Silero VAD over one stream of 16 kHz audio, on onnxruntime-web. The same tensors as
 * silero-vad's OnnxWrapper and the backend (backend/app/audio/vad.py): input float32
 * (1, 64 + 512) — the last 64 samples of the previous window, then this one — state float32
 * (2, 1, 128), sr int64; outputs `output` (speech probability) and `stateN`.
 */
export const CONTEXT = 64;
export const WINDOW = 512;

export class SileroStream {
  constructor(ort, session) {
    this.ort = ort;
    this.session = session;
    this.sr = new ort.Tensor('int64', BigInt64Array.from([16000n]), []);
    this.reset();
  }

  reset() {
    this.state = new this.ort.Tensor('float32', new Float32Array(2 * 128), [2, 1, 128]);
    this.context = new Float32Array(CONTEXT);
  }

  /** Speech probability (0..1) of one 512-sample window. */
  async prob(window) {
    if (window.length !== WINDOW) throw new Error('silero_window');
    const x = new Float32Array(CONTEXT + WINDOW);
    x.set(this.context, 0);
    x.set(window, CONTEXT);
    const out = await this.session.run({
      input: new this.ort.Tensor('float32', x, [1, CONTEXT + WINDOW]),
      state: this.state,
      sr: this.sr,
    });
    this.state = out.stateN;
    this.context = x.slice(x.length - CONTEXT);
    return out.output.data[0];
  }
}
