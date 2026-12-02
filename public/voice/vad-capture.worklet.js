// AudioWorklet: taps the mic on the audio thread, downsamples to 16 kHz and sends 512-sample
// frames straight to the VAD worker over a MessagePort (the UI thread never touches the audio).
import { Downsampler } from './downsample.mjs';

class VadCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.out = null;
    this.down = new Downsampler(sampleRate, (frame) => {
      // currentTime: the end of this render quantum, on the AudioContext clock.
      if (this.out) this.out.postMessage({ t: 'frame', frame, at: currentTime }, [frame.buffer]);
    });
    this.port.onmessage = (e) => {
      if (e.data?.t === 'port') this.out = e.data.port;
      else if (e.data?.t === 'stop') this.out = null;
    };
  }

  process(inputs) {
    const channel = inputs[0]?.[0];
    if (channel && this.out) this.down.push(channel);
    return true;
  }
}

registerProcessor('callmind-vad-capture', VadCapture);
