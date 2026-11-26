'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { saveSpeechTestAction } from '@/app/actions/ops';
import { translator } from '@/lib/i18n';
import type { SpeechTest, UiLocale } from '@/lib/types';
import { cn } from '@/lib/utils';
import { startRecording, micSupported, type Recording } from '@/lib/audio';
import {
  Badge,
  Button,
  Card,
  EmptyState,
  PageHeader,
  Segmented,
  Spinner,
} from '@/components/ui/primitives';
import { FileDrop } from '@/components/ui/forms';
import { ModelMenu, type ModelOption } from '@/components/ui/model-menu';
import { useToast } from '@/components/ui/overlays';
import {
  IconAlert,
  IconCode,
  IconCopy,
  IconMic,
  IconStop,
  IconWave,
  IconX,
} from '@/components/icons';
import { TimeAgo } from '@/components/ui/time-ago';
import { AudioLab } from './audio-lab';
import { useLiveTranscript } from '@/hooks/use-live-transcript';
import { useWordReveal } from '@/hooks/use-word-reveal';
import {
  LIVE_STT,
  STT_MODELS,
  liveFinishMs,
  modelOptions,
  sttChoiceOf,
  sttReadiness,
  useSttChoice,
} from '@/lib/speech-models';

/* ── audio helpers: decode any uploaded file → 16 kHz mono WAV, the exact
   contract the internal STT expects (mirrors src/lib/audio.ts). ── */

const TARGET_RATE = 16000;

/** Resample via OfflineAudioContext — proper anti-aliasing, unlike naive interpolation. */
async function resampleBuffer(decoded: AudioBuffer, to: number): Promise<Float32Array> {
  if (decoded.sampleRate === to && decoded.numberOfChannels === 1) {
    return decoded.getChannelData(0);
  }
  const frames = Math.ceil((decoded.duration || decoded.length / decoded.sampleRate) * to);
  const off = new OfflineAudioContext(1, Math.max(1, frames), to);
  const src = off.createBufferSource();
  src.buffer = decoded;
  src.connect(off.destination);
  src.start();
  const rendered = await off.startRendering();
  return rendered.getChannelData(0);
}

function encodeWav(samples: Float32Array, sampleRate: number): Blob {
  const view = new DataView(new ArrayBuffer(44 + samples.length * 2));
  const str = (off: number, s: string) => {
    for (let i = 0; i < s.length; i++) view.setUint8(off + i, s.charCodeAt(i));
  };
  str(0, 'RIFF');
  view.setUint32(4, 36 + samples.length * 2, true);
  str(8, 'WAVE');
  str(12, 'fmt ');
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true); // PCM
  view.setUint16(22, 1, true); // mono
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  str(36, 'data');
  view.setUint32(40, samples.length * 2, true);
  let off = 44;
  for (let i = 0; i < samples.length; i++) {
    const s = Math.max(-1, Math.min(1, samples[i]));
    view.setInt16(off, s < 0 ? s * 0x8000 : s * 0x7fff, true);
    off += 2;
  }
  return new Blob([view], { type: 'audio/wav' });
}

async function fileToWav16k(file: File): Promise<Blob> {
  const buf = await file.arrayBuffer();
  const Ctx =
    window.AudioContext ??
    (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
  const ctx = new Ctx();
  let decoded: AudioBuffer;
  try {
    decoded = await ctx.decodeAudioData(buf);
  } finally {
    void ctx.close();
  }
  const pcm = await resampleBuffer(decoded, TARGET_RATE);
  return encodeWav(pcm, TARGET_RATE);
}

/* ── source: either an uploaded file or a fresh mic recording ── */

type Source = { kind: 'file'; file: File } | { kind: 'rec'; wav: Blob; encoded?: Blob };

export function SttLab({
  locale,
  history: initialHistory,
  models,
  initialModel,
}: {
  locale: UiLocale;
  history: SpeechTest[];
  /** Every STT engine (registry ids), with whether this server can run it. */
  models: ModelOption[];
  initialModel: string;
}) {
  const t = translator(locale);
  const toast = useToast();
  // The same models, names and remembered choice as the Playground (@/lib/speech-models).
  const readiness = useMemo(() => sttReadiness(models), [models]);
  const options = useMemo(() => modelOptions(STT_MODELS, readiness), [readiness]);
  const [model, setModel] = useSttChoice(readiness, sttChoiceOf(initialModel));
  const modelName = STT_MODELS.find((m) => m.id === model)?.name ?? model;
  const speech = { stt: options.some((m) => m.ready) };
  // A streaming model hears the recording live, as the Playground's call does: words appear while
  // speaking, and the text is known the moment the recording stops.
  const streaming = LIVE_STT.has(model) && readiness[model];
  const [heardBy, setHeardBy] = useState<string | null>(null);

  const [history, setHistory] = useState<SpeechTest[]>(initialHistory);
  const [source, setSource] = useState<Source | null>(null);
  const [listening, setListening] = useState(false);
  const [micReady, setMicReady] = useState(false);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<string | null>(null);

  const recorderRef = useRef<Recording | null>(null);
  const live = useLiveTranscript({ url: '/api/speech/live', engine: model, language: 'uz', active: streaming && listening });
  const liveShown = useWordReveal(listening ? live.text : '');
  const [finishing, setFinishing] = useState(false);

  useEffect(() => setMicReady(micSupported()), []);
  useEffect(
    () => () => {
      recorderRef.current?.cancel();
    },
    [],
  );

  const sourceLabel =
    source?.kind === 'file' ? source.file.name : source ? t('dev.stt.recordedNote') : '';

  const startRec = useCallback(async () => {
    try {
      recorderRef.current = await startRecording();
      setSource(null);
      setResult(null);
      setListening(true);
    } catch {
      toast.error(t('dev.stt.micProblem'), t('dev.stt.micNoAccess'));
    }
  }, [toast, t]);

  const stopRec = useCallback(async () => {
    const rec = recorderRef.current;
    recorderRef.current = null;
    if (!rec) return;
    let liveText = '';
    let recorded: Awaited<ReturnType<Recording['stop']>> | null = null;
    try {
      const stopped = rec.stop();
      if (streaming && live.connected) {
        // The model has been transcribing all along: one short request for its last words.
        setFinishing(true);
        liveText = await live.finish(liveFinishMs(model));
      }
      recorded = await stopped;
    } catch (e) {
      toast.error(t('dev.stt.micProblem'), e instanceof Error ? e.message : t('dev.stt.micNoAccess'));
    } finally {
      setFinishing(false);
      setListening(false);
    }
    if (!recorded) return;
    const { wav, durationSec, rms, encoded } = recorded;
    if (!liveText && (durationSec < 0.35 || rms < 0.0015)) {
      toast.toast({ tone: 'info', title: t('dev.stt.nothingTitle'), description: t('dev.stt.nothingBody') });
      return;
    }
    const recording: Source = { kind: 'rec', wav, encoded };
    setSource(recording);
    if (liveText) {
      setResult(liveText);
      setHeardBy(`${modelName} · ${t('dev.stt.live', 'live')}`);
      try {
        const saved = await saveSpeechTestAction({ kind: 'stt', input: `recording · ${modelName}`, output: liveText });
        if (saved.ok) setHistory((h) => [saved.test, ...h].slice(0, 20));
      } catch {
        /* transcription already delivered */
      }
    } else if (streaming) {
      // The live words did not come through: transcribe the recording instead.
      void generate(recording);
    }
    // generate is declared below and only reads state through its argument here.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [toast, t, streaming, live, model, modelName]);

  const toggleRec = () => {
    if (listening) void stopRec();
    else void startRec();
  };

  const clearSource = () => {
    setSource(null);
    setResult(null);
  };

  const generate = async (input: Source | null = source) => {
    if (!speech.stt || !input || busy) return;
    setBusy(true);
    setResult(null);
    try {
      const wav = input.kind === 'file' ? await fileToWav16k(input.file) : input.wav;
      const marker = input.kind === 'file' ? input.file.name : 'recording';
      const upload = new FormData();
      upload.append('file', wav, 'speech.wav');
      upload.append('engine', model);
      upload.append('language', 'uz');
      const started = performance.now();
      const res = await fetch('/api/speech/stt', { method: 'POST', body: upload });
      if (!res.ok) {
        // Surface the real status — a 413 here means a proxy body-size limit,
        // not the STT service itself.
        const detail = (await res.text().catch(() => '')).slice(0, 120);
        toast.error(t('dev.stt.failTitle'), `${t('dev.stt.failBody')} (HTTP ${res.status}${detail ? ` — ${detail}` : ''})`);
        return;
      }
      const body = (await res.json()) as { text?: string };
      const text = (body.text ?? '').trim();
      setHeardBy(`${modelName} · ${((performance.now() - started) / 1000).toFixed(2)} s`);
      if (!text) {
        toast.toast({ tone: 'info', title: t('dev.stt.nothingTitle'), description: t('dev.stt.nothingBody') });
        return;
      }
      setResult(text);
      // History is nice-to-have — never let a failed save (e.g. a stale tab
      // after a redeploy) report the already-successful transcription as an error.
      try {
        const saved = await saveSpeechTestAction({ kind: 'stt', input: `${marker} · ${modelName}`, output: text });
        if (saved.ok) setHistory((h) => [saved.test, ...h].slice(0, 20));
      } catch {
        /* transcription already delivered */
      }
    } catch (e) {
      toast.error(t('dev.stt.failTitle'), e instanceof Error ? e.message : t('dev.stt.failBody'));
    } finally {
      setBusy(false);
    }
  };

  const copyResult = async () => {
    if (!result) return;
    try {
      await navigator.clipboard.writeText(result);
      toast.success(t('dev.copied'));
    } catch {
      /* clipboard blocked — ignore */
    }
  };

  return (
    <div className="w-full">
      <PageHeader title={t('dev.stt.title')} subtitle={t('dev.stt.subtitle')} />

      <div className="grid gap-4 lg:grid-cols-[1fr_360px]">
        {/* ── MAIN: input + result ── */}
        <div className="min-w-0 space-y-4">
          <Card padded={false}>
            <div className="flex items-center justify-between gap-2 px-5 py-4 hairline-b">
              <div className="flex items-center gap-2">
                <IconWave size={16} className="text-ink-3" />
                <h3 className="text-[14px] font-semibold text-ink">{t('dev.stt.inputTitle')}</h3>
              </div>
              <ModelMenu
                options={options}
                value={model}
                onChange={(id) => {
                  setModel(id as typeof model);
                  setResult(null);
                  setHeardBy(null);
                }}
                needsLabel={t('lab.missing')}
                align="right"
              />
            </div>

            {!speech.stt ? (
              <EmptyState
                icon={<IconAlert size={20} />}
                title={t('dev.stt.notConfiguredTitle')}
                description={t('dev.stt.notConfiguredBody')}
              />
            ) : (
              <div className="space-y-4 p-5">
                <FileDrop
                  accept="audio/*"
                  multiple={false}
                  busy={listening}
                  onFiles={(files) => {
                    if (files[0]) {
                      setSource({ kind: 'file', file: files[0] });
                      setResult(null);
                    }
                  }}
                  dropLabel={t('filedrop.drop', 'Drop files or')}
                  browseLabel={t('filedrop.browse', 'browse')}
                  hint={t('dev.stt.uploadHint')}
                />

                <div className="flex items-center gap-3">
                  <span className="h-px flex-1 bg-[rgb(var(--line)/var(--line-alpha))]" />
                  <span className="text-[11.5px] tracking-wide text-ink-3 uppercase">{t('dev.stt.or')}</span>
                  <span className="h-px flex-1 bg-[rgb(var(--line)/var(--line-alpha))]" />
                </div>

                <div className="flex flex-col items-center gap-2">
                  <Button
                    variant={listening ? 'danger' : 'secondary'}
                    icon={listening ? <IconStop size={15} /> : <IconMic size={15} />}
                    onClick={toggleRec}
                    disabled={!micReady || finishing}
                    className={cn(listening && 'animate-pulse')}
                  >
                    {listening ? t('dev.stt.stop') : t('dev.stt.record')}
                  </Button>
                  {listening && <p className="text-[12px] text-ink-3">{t('dev.stt.recording')}</p>}
                  {!listening && streaming && (
                    <p className="text-[12px] text-ink-3">
                      {t('dev.stt.liveHint', 'Words appear as you speak.')}
                    </p>
                  )}
                </div>

                {source && !listening && (
                  <div className="flex items-center justify-between gap-3 rounded-[10px] bg-surface-2 px-3.5 py-2.5">
                    <div className="flex min-w-0 items-center gap-2">
                      <Badge tone="success" dot>
                        {t('dev.stt.ready')}
                      </Badge>
                      <span className="truncate text-[12.5px] text-ink-2">{sourceLabel}</span>
                    </div>
                    <button
                      type="button"
                      onClick={clearSource}
                      aria-label={t('dev.stt.clear')}
                      title={t('dev.stt.clear')}
                      className="shrink-0 rounded-full p-1 text-ink-3 transition-colors hover:bg-surface-3 hover:text-ink"
                    >
                      <IconX size={14} />
                    </button>
                  </div>
                )}

                <Button
                  variant="primary"
                  full
                  loading={busy}
                  disabled={!source || listening}
                  icon={!busy ? <IconWave size={15} /> : undefined}
                  onClick={() => void generate()}
                >
                  {busy ? t('dev.stt.generating') : t('dev.stt.generate')}
                </Button>
              </div>
            )}
          </Card>

          <Card>
            <div className="flex items-center justify-between gap-3">
              <h3 className="text-[14px] font-semibold text-ink">
                {t('dev.stt.resultTitle')}
                {result && heardBy && <span className="ml-2 text-[12px] font-normal text-ink-3">{heardBy}</span>}
              </h3>
              {result && (
                <Button size="xs" variant="ghost" icon={<IconCopy size={13} />} onClick={() => void copyResult()}>
                  {t('dev.copy')}
                </Button>
              )}
            </div>
            {listening && streaming ? (
              <p className="mt-3 min-h-[52px] rounded-[10px] bg-surface-2 p-3.5 text-[14px] leading-relaxed whitespace-pre-wrap text-ink">
                {liveShown || <span className="text-ink-3">{t('dev.stt.listening', 'Listening…')}</span>}
              </p>
            ) : busy ? (
              <div className="mt-3 flex items-center gap-2 text-[13px] text-ink-3">
                <Spinner size={14} />
                {t('dev.stt.generating')}
              </div>
            ) : result ? (
              <p className="mt-3 rounded-[10px] bg-surface-2 p-3.5 text-[14px] leading-relaxed whitespace-pre-wrap text-ink">
                {result}
              </p>
            ) : (
              <p className="mt-3 text-[13px] text-ink-3">{t('dev.stt.resultEmpty')}</p>
            )}
          </Card>

          {source && !listening && (
            <AudioLab
              source={source}
              locale={locale}
              model={model}
              modelName={modelName}
              modelReady={Boolean(readiness[model])}
            />
          )}
        </div>

        {/* ── RIGHT: history ── */}
        <Card padded={false} className="lg:sticky lg:top-20 h-max">
          <div className="px-5 py-4 hairline-b">
            <h3 className="text-[14px] font-semibold text-ink">{t('dev.stt.historyTitle')}</h3>
          </div>
          {history.length ? (
            <div className="max-h-[560px] divide-y divide-[rgb(var(--line)/var(--line-alpha))] overflow-y-auto">
              {history.map((h) => (
                <div key={h.id} className="px-5 py-3">
                  <div className="flex items-center justify-between gap-2">
                    <span className="truncate text-[12px] font-medium text-ink-2">
                      {h.input === 'recording' ? t('dev.stt.recordedNote') : h.input}
                    </span>
                    <span className="shrink-0 text-[11px] text-ink-3"><TimeAgo iso={h.created_at} locale={locale} /></span>
                  </div>
                  <p className="mt-1 line-clamp-2 text-[12.5px] leading-relaxed text-ink">{h.output}</p>
                </div>
              ))}
            </div>
          ) : (
            <div className="px-5 py-10 text-center text-[13px] text-ink-3">{t('dev.stt.historyEmpty')}</div>
          )}
        </Card>
      </div>

      <SttDocsCard locale={locale} />
    </div>
  );
}

/* ── API docs — POST /api/speech/stt (mirrors the developers panel style) ── */

function SttDocsCard({ locale }: { locale: UiLocale }) {
  // The API is same-origin — show the address this console is actually served
  // from (the production domain in prod, localhost in dev).
  const [origin, setOrigin] = useState('https://your-domain');
  useEffect(() => setOrigin(window.location.origin), []);

  const t = translator(locale);
  const [lang, setLang] = useState<'curl' | 'node' | 'python'>('curl');

  const snippet =
    lang === 'curl'
      ? `curl -X POST ${origin}/api/speech/stt \\
  -H "Content-Type: audio/wav" \\
  --data-binary @speech.wav \\
  --cookie "$OVOZ_SESSION"`
      : lang === 'node'
        ? `import { readFile } from "node:fs/promises";

const wav = await readFile("speech.wav");
const res = await fetch("/api/speech/stt", {
  method: "POST",
  headers: { "Content-Type": "audio/wav" },
  body: wav,
});
const { text, language } = await res.json();`
        : `import requests

audio = open("speech.wav", "rb").read()
res = requests.post(
    "${origin}/api/speech/stt",
    headers={"Content-Type": "audio/wav"},
    data=audio,
    cookies={"ovoz_session": "..."},
)
print(res.json())  # { "text": ..., "language": ... }`;

  const response = `{
  "text": "Assalomu alaykum, qanday yordam bera olaman?",
  "language": "uz"
}`;

  return (
    <Card className="mt-4" padded={false}>
      <div className="flex flex-wrap items-center justify-between gap-3 px-5 py-4 hairline-b">
        <div className="flex items-center gap-2">
          <IconCode size={16} className="text-ink-3" />
          <h3 className="text-[14px] font-semibold text-ink">{t('dev.docsTitle')}</h3>
          <Badge tone="success">POST</Badge>
          <span className="font-mono text-[12px] text-ink">/api/speech/stt</span>
        </div>
        <Segmented
          size="sm"
          value={lang}
          onChange={setLang}
          options={[
            { value: 'curl', label: 'cURL' },
            { value: 'node', label: 'Node' },
            { value: 'python', label: 'Python' },
          ]}
        />
      </div>
      <div className="space-y-4 p-5">
        <p className="text-[13px] text-ink-2">{t('dev.stt.docsDesc')}</p>
        <p className="text-[12.5px] text-ink-3">{t('dev.docsSessionNote')}</p>
        <div>
          <div className="mb-1.5 text-[11.5px] font-semibold tracking-wide text-ink-3 uppercase">
            {t('dev.docsRequest')}
          </div>
          <pre className="overflow-x-auto rounded-[10px] bg-surface-3 p-3.5 font-mono text-[11.5px] leading-relaxed text-ink">
            {snippet}
          </pre>
        </div>
        <div>
          <div className="mb-1.5 text-[11.5px] font-semibold tracking-wide text-ink-3 uppercase">
            {t('dev.docsResponse')}
          </div>
          <pre className="overflow-x-auto rounded-[10px] bg-surface-3 p-3.5 font-mono text-[11.5px] leading-relaxed text-ink">
            {response}
          </pre>
        </div>
      </div>
    </Card>
  );
}
