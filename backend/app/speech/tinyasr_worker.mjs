// tinyasr worker: the Uzbek tinyasr model (github.com/dkaraush/tinyasr, its WebAssembly build) in a Node process that
// app/speech/tinyasr.py starts and talks to over stdin / stdout, one JSON object per line. Node runs the build with
// its threads (worker_threads on shared memory, the scheme of tinyasr's own demo page), so Python needs no native
// library and no compiler.
//
//   node tinyasr_worker.mjs <dir with the .wasm and model files> <threads>
//
// Prints {"ready": true, ...} once the model is loaded, then answers each request line with {"id", "ok", ...}:
//   {"id", "op": "pass", "pcm": <base64 16 kHz mono int16>, "langs", "beam"}  -> {"words": [...], "ms"}  whole phrase
//   {"id", "op": "open", "sid", "langs"}                                         -> {}                 live session
//   {"id", "op": "push", "sid", "pcm"}                                           -> {"events": [...]}
//   {"id", "op": "finish", "sid"}                                                -> {"events": [...]}  (and closes it)
//   {"id", "op": "close", "sid"}                                                 -> {}
// Words are {"text", "start", "end", "join"?}; events are the library's (commit, partial, language, eou).
import fs from "node:fs";
import path from "node:path";
import readline from "node:readline";
import zlib from "node:zlib";
import { Worker } from "node:worker_threads";

const DIR = process.argv[2], THREADS = Math.max(1, +(process.argv[3] || 1));
const read = name => fs.readFileSync(path.join(DIR, name));
const has = name => fs.existsSync(path.join(DIR, name));
const unpack = b => (b[0] === 0x1f && b[1] === 0x8b ? zlib.gunzipSync(b) : b);
const now = () => performance.now() / 1000;
const send = obj => process.stdout.write(JSON.stringify(obj) + "\n");

function wasm(name) {  // the relaxed-SIMD build where this Node has it (same results, faster), else the plain one
  if (has(name + "-relaxed.wasm")) {
    const b = read(name + "-relaxed.wasm");
    if (WebAssembly.validate(b)) return b;
  }
  return read(name + ".wasm");
}

let x, MEM, H = 0;
const ctl = new Int32Array(new SharedArrayBuffer(64));  // 0 step, 1 n, 2 next task, 3 helpers done, 4 task, 5 ctx
const SPIN = 2000;
function parallel_for(n, task, ctx) {
  ctl[1] = n; ctl[4] = task; ctl[5] = ctx; Atomics.store(ctl, 2, 0); Atomics.store(ctl, 3, 0);
  Atomics.add(ctl, 0, 1); Atomics.notify(ctl, 0);
  for (;;) { const i = Atomics.add(ctl, 2, 1); if (i >= n) break; x.tinyasr_web_task(task, ctx, i); }
  for (let k = 0; Atomics.load(ctl, 3) < H; k++) if (k > SPIN) Atomics.wait(ctl, 3, Atomics.load(ctl, 3), 1);
}
const HELPER = `
const { parentPort } = require("node:worker_threads");
parentPort.once("message", w => {
  const e = new WebAssembly.Instance(w.mod, { env: { memory: w.memory, now: () => performance.now() / 1000,
    parallel_for: () => { throw new Error("nested parallel step"); } } }).exports;
  e.__stack_pointer.value = w.top; e.__wasm_init_tls(w.tls);
  parentPort.postMessage("up");
  const ctl = w.ctl; let seen = 0;
  for (;;) {
    for (let k = 0; Atomics.load(ctl, 0) === seen; k++) if (k > w.spin) Atomics.wait(ctl, 0, seen);
    seen = Atomics.load(ctl, 0);
    const n = ctl[1], task = ctl[4], ctx = ctl[5];
    for (;;) { const i = Atomics.add(ctl, 2, 1); if (i >= n) break; e.tinyasr_web_task(task, ctx, i); }
    Atomics.add(ctl, 3, 1); Atomics.notify(ctl, 3);
  }
});`;

async function init() {
  if (THREADS > 1 && (has("tinyasr-mt.wasm") || has("tinyasr-mt-relaxed.wasm"))) {
    MEM = new WebAssembly.Memory({ initial: 1024, maximum: 16384, shared: true });
    const mod = new WebAssembly.Module(wasm("tinyasr-mt"));
    x = new WebAssembly.Instance(mod, { env: { memory: MEM, now, parallel_for } }).exports;
    const STACK = 1 << 20, want = THREADS - 1;
    await Promise.all(Array.from({ length: want }, () => new Promise((res, rej) => {
      const wk = new Worker(HELPER, { eval: true }), sp = x.tinyasr_alloc(STACK), tls = x.tinyasr_alloc(x.__tls_size.value);
      wk.unref();
      wk.once("message", res); wk.once("error", rej);
      wk.postMessage({ mod, memory: MEM, ctl, top: sp + STACK, tls, spin: SPIN });
    })));
    H = want;
  } else {
    x = new WebAssembly.Instance(new WebAssembly.Module(wasm("tinyasr")), { env: { now } }).exports;
    MEM = x.memory;
  }
}

const mem = () => new Uint8Array(MEM.buffer);
function put(b) { const p = x.tinyasr_alloc(b.length); mem().set(b, p); return [p, b.length]; }
const cstr = s => put(new TextEncoder().encode(s + "\0"));
function str(p) { if (!p) return null; const m = mem(); let e = p; while (m[e]) e++; return new TextDecoder().decode(m.slice(p, e)); }
const free = ([p, n]) => x.tinyasr_dealloc(p, n);
function withPcm(a, f) {
  const p = x.tinyasr_alloc(a.length * 4);
  new Float32Array(MEM.buffer, p, a.length).set(a);
  try { return f(p); } finally { x.tinyasr_dealloc(p, a.length * 4); }
}
function floats(b64) {  // base64 16-bit PCM -> float samples
  const b = Buffer.from(b64 || "", "base64");
  const n = b.length >> 1, out = new Float32Array(n);
  for (let i = 0; i < n; i++) out[i] = b.readInt16LE(2 * i) / 32768;
  return out;
}

let model = 0;
function load() {
  const asr = unpack(read(has("uz.tzf.gz") ? "uz.tzf.gz" : "uz.tzf"));
  const vad = unpack(read(has("silero_vad.onnx.gz") ? "silero_vad.onnx.gz" : "silero_vad.onnx"));
  const a = put(asr), v = put(vad), err = x.tinyasr_alloc(256);
  model = x.tinyasr_load(a[0], a[1], v[0], v[1], err, 256);
  free(a); free(v);
  const e = str(err); x.tinyasr_dealloc(err, 256);
  if (!model) throw new Error(e || "could not load the model");
  if (H) x.tinyasr_set_parallel_for(model, x.tinyasr_web_parallel_for(), 0, H + 1);
}

const sessions = new Map();  // sid -> session pointer
function pass(pcm, langs, beam) {
  const t0 = performance.now(), l = cstr(langs);
  const f = withPcm(pcm, p => x.tinyasr_file_new(model, p, pcm.length, l[0], beam));
  free(l);
  const words = [];
  for (let r; (r = x.tinyasr_file_next(f));) words.push(...JSON.parse(str(r)));
  x.tinyasr_file_free(f);
  return { words, ms: Math.round(performance.now() - t0) };
}
function handle(m) {
  if (m.op === "pass") {
    const pcm = floats(m.pcm);
    return pcm.length ? pass(pcm, m.langs || "uz-Latn", m.beam || 1) : { words: [], ms: 0 };
  }
  if (m.op === "open") {
    const old = sessions.get(m.sid);
    if (old) x.tinyasr_session_free(old);
    const langs = m.langs || "uz-Latn", l = cstr(langs), s0 = cstr(langs.split(",")[0]);
    sessions.set(m.sid, x.tinyasr_session_new(model, l[0], s0[0], x.tinyasr_clock(), m.beam || 1));
    free(l); free(s0);
    return {};
  }
  const S = sessions.get(m.sid);
  if (m.op === "push") {
    if (!S) throw new Error("no_session");
    const pcm = floats(m.pcm);
    return { events: pcm.length ? JSON.parse(str(withPcm(pcm, p => x.tinyasr_session_push(S, p, pcm.length)))) : [] };
  }
  if (m.op === "finish") {
    if (!S) return { events: [] };
    const events = JSON.parse(str(x.tinyasr_session_finish(S)));
    x.tinyasr_session_free(S); sessions.delete(m.sid);
    return { events };
  }
  if (m.op === "close") {
    if (S) { x.tinyasr_session_free(S); sessions.delete(m.sid); }
    return {};
  }
  throw new Error("bad_op");
}

try {
  const t0 = performance.now();
  await init();
  load();
  send({ ready: true, threads: H + 1, version: x.tinyasr_version(), load_ms: Math.round(performance.now() - t0) });
} catch (err) {
  send({ ready: false, error: String(err && err.message || err) });
  process.exit(1);
}
const lines = readline.createInterface({ input: process.stdin });
lines.on("line", line => {
  let m;
  try { m = JSON.parse(line); } catch { return; }
  try { send({ id: m.id, ok: true, ...handle(m) }); }
  catch (err) { send({ id: m.id, ok: false, error: String(err && err.message || err) }); }
});
lines.on("close", () => process.exit(0));
