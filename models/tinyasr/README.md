# tinyasr (Uzbek speech-to-text, in the app)

The files `app/speech/tinyasr.py` needs (`TINYASR_DIR` points elsewhere):

| File | What it is |
|---|---|
| `tinyasr-mt-relaxed.wasm`, `tinyasr-mt.wasm` | the recognizer, several threads (relaxed SIMD where Node has it) |
| `tinyasr-relaxed.wasm`, `tinyasr.wasm` | the same on one thread |
| `uz.tzf.gz` | the Uzbek model (64M parameters, 34 MB; trained with kotib.ai) |
| `silero_vad.onnx.gz` | voice activity detection (Silero VAD, MIT) |
| `LICENSE` | GPL-3.0-or-later |

All unchanged from <https://github.com/dkaraush/tinyasr> (branch `main`, 2 Dec 2026): `web/*.wasm`,
`models/uz.tzf.gz`, `models/silero_vad.onnx.gz`, `LICENSE`.

**License.** tinyasr and its models are GPL-3.0-or-later. Running them on our own server is fine. But if
CallMind is ever distributed together with them (handed to a customer to install, for example), its source
must be released under the GPL. That is why this folder's `.gitignore` keeps them out of git until that is
decided. On a server, copy these files into `models/tinyasr/` (or set `TINYASR_DIR`).

Needs Node 22 or newer (the site's own Node is fine; `TINYASR_NODE` names another binary). Threads:
`TINYASR_THREADS` (phrase passes, default 4) and `TINYASR_LIVE_THREADS` (live words, default 2).
