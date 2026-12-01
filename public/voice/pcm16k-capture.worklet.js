// AudioWorklet: the microphone at 16 kHz for speech recognition (the phrase stream sent to the
// server while the caller speaks, src/lib/voice/phrase-stream.ts), properly low-passed
// (resample16k.mjs). Frames of 512 samples go to the page with the AudioContext time at their end.
import { Resampler16k } from './resample16k.mjs';

class Pcm16kCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.on = false;
    this.down = new Resampler16k(sampleRate, (frame) => {
      this.port.postMessage({ t: 'frame', frame, at: currentTime }, [frame.buffer]);
    });
    this.port.onmessage = (e) => {
      if (e.data?.t === 'start') this.on = true;
      else if (e.data?.t === 'stop') this.on = false;
    };
  }

  process(inputs) {
    const channel = inputs[0]?.[0];
    if (channel && this.on) this.down.push(channel);
    return true;
  }
}

registerProcessor('callmind-pcm16k-capture', Pcm16kCapture);
