# Models: what to install (for a new Claude session or machine)

Everything runs on the CPU with onnxruntime / sherpa-onnx. There is no GPU, no PyTorch and no
model server. The LLM, the main STT and the TTS are cloud APIs whose keys live in `.env` (never
commit or print it), so there are no weights for them.

## 1. Python packages (in `backend/`)

```powershell
cd backend
python -m venv .venv
.venv\Scripts\pip install -e ".[dev,vad,zipformer,turn]"
```

On Linux, `.venv/bin/pip install -e ".[dev,vad,zipformer,turn]"`.

| Extra | Installs | Needed for |
|---|---|---|
| `vad` | `onnxruntime` | Silero VAD, Nearfield voice isolation |
| `turn` | `onnxruntime` ≥ 1.32 | Smart Turn end-of-turn model |
| `zipformer` | `sherpa-onnx` | TitaNet speaker check, local Uzbek STT |
| `dev` | `pytest`, `ruff` | Checks before committing |

When a package or a model file is missing, that feature turns itself off and logs a warning. The
API still starts.

## 2. Model files

| Model | File | Size | In git? | Used for |
|---|---|---|---|---|
| Nearfield v2.3 `best` | `models/nearfield/nearfield-v2.3-best.onnx` | 2.4 MB | yes | Voice isolation (turning down other voices) |
| Silero VAD 6.3 | `models/silero-vad/silero_vad.onnx` | 2.2 MB | yes | Speech detection (server, plus a browser copy) |
| NeMo TitaNet small | `models/speaker/nemo_en_titanet_small.onnx` | 38 MB | yes | Speaker check: is this the caller's voice? |
| Uzbek Zipformer (int8) | `models/uzbek-zipformer/*` | 69 MB | yes | STT engine `local` (streaming) |
| Smart Turn v3.2 | `data/models/smart-turn-v3.2-cpu.onnx` | 8.7 MB | **no** (`data/` is ignored) | Playground: has the caller finished? |

A clone already has the first four. Only Smart Turn has to be downloaded (BSD-2-Clause, pipecat-ai):

```powershell
New-Item -ItemType Directory -Force data\models | Out-Null
curl.exe -L -o data\models\smart-turn-v3.2-cpu.onnx https://huggingface.co/pipecat-ai/smart-turn-v3/resolve/main/smart-turn-v3.2-cpu.onnx
```

The file's SHA-256 is `2bb026316b14a660486a75b1733cd3fbab8c2fd0314dc9af7be49f8cca967e4f`.

Browser copies: `npm run dev` and `npm run build` copy Silero and the onnxruntime-web runtime from
`node_modules` into `public/voice/vendor/` (`scripts/copy-voice-assets.mjs`, gitignored). Running
`npm install` is enough.

## 3. Settings that switch the voice features on (`.env`)

All of them are off by default (see `.env.example`). To get the Playground behaviour from
`docs/voice-architecture.md` §2.2:

```
VOICE_ISOLATION_BROWSER=1
SPEAKER_CHECK=browser
```

To point at other files: `NEARFIELD_MODEL`, `SILERO_VAD_MODEL`, `SPEAKER_MODEL`,
`ZIPFORMER_MODEL_DIR` and `SMART_TURN_MODEL`. Setting any of them to `off` turns that model off.

## 4. Check it works

```powershell
cd backend
.venv\Scripts\python -c "from app.audio import nearfield, vad, speaker; from app.speech import turn_model; print(nearfield.available(), vad._load_session() is not None, speaker.available(), turn_model.available())"
.venv\Scripts\python tools\first_speaker_replay.py
```

The first command should print `True True True True`; the last value is Smart Turn. The replay runs the real models on the voices in
`benchmarks/stt-uz/` (in git) and should reproduce the tap-to-speak numbers in
`docs/voice-architecture.md` §2.2.2. Sizes and memory use are in
`docs/audio-resource-requirements.md`.
