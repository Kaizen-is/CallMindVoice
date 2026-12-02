// Copies what the browser's neural VAD needs into public/voice/vendor/ (gitignored):
// the onnxruntime-web WebAssembly runtime and the Silero VAD model (models/silero-vad, MIT).
// Runs before `next dev` and `next build` (package.json predev / prebuild).
import { copyFileSync, existsSync, mkdirSync, statSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const out = join(root, 'public', 'voice', 'vendor');
const ort = join(root, 'node_modules', 'onnxruntime-web', 'dist');
const files = [
  [join(ort, 'ort.wasm.min.mjs'), 'ort.wasm.min.mjs'],
  [join(ort, 'ort-wasm-simd-threaded.mjs'), 'ort-wasm-simd-threaded.mjs'],
  [join(ort, 'ort-wasm-simd-threaded.wasm'), 'ort-wasm-simd-threaded.wasm'],
  [join(root, 'models', 'silero-vad', 'silero_vad.onnx'), 'silero_vad.onnx'],
];

mkdirSync(out, { recursive: true });
let copied = 0;
for (const [from, name] of files) {
  if (!existsSync(from)) {
    // Without these the voice hook keeps its energy VAD: a warning, not a failure.
    console.warn(`[voice-assets] missing ${from}: the browser falls back to the energy VAD`);
    continue;
  }
  const to = join(out, name);
  if (existsSync(to) && statSync(to).size === statSync(from).size && statSync(to).mtimeMs >= statSync(from).mtimeMs) continue;
  copyFileSync(from, to);
  copied++;
}
if (copied) console.log(`[voice-assets] ${copied} file(s) copied to public/voice/vendor`);
