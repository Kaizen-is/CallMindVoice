'use client';

/**
 * The lab's call simulation (POST /api/audio/simulate, backend/app/audio/simulation.py): the
 * recording played as a live call, so the checks that depend on the call (voice isolation from the
 * caller's first phrase, the background check, the speaker check) can be seen per phrase, with
 * what the agent would have heard to listen to and transcribe against the original.
 */
import { useEffect, useRef, useState } from 'react';
import { cn } from '@/lib/utils';
import { Button } from '@/components/ui/primitives';
import { IconPause, IconPlay } from '@/components/icons';
import type { LabKey } from './lab-text';

type Outcome = 'first' | 'caller' | 'partly' | 'uncertain' | 'not_caller' | 'background' | 'no_speech';

interface SimPhrase {
  startMs: number;
  endMs: number;
  outcome: Outcome;
  isolation: { status: string; ms: number; belowCallerDb: number | null; background: boolean; error: string } | null;
  speaker: {
    status: string;
    keptMs: number;
    mutedMs: number;
    pieces: { startMs: number; endMs: number; score: number | null; kept: boolean }[];
  } | null;
  /** The decision a live turn would make (backend/app/audio/acceptance.py). */
  acceptance: { decision: 'accept' | 'reject' | 'uncertain'; reason: string; action: 'keep' | 'drop' } | null;
  raw: string;
  heard: string;
}

interface SimResult {
  isolation: { used: boolean; model: string; post: string };
  speakerCheck: { used: boolean };
  backgroundDb: number | null;
  phrases: SimPhrase[];
  heard: { token: string; durationMs: number };
  totalMs: number;
}

type Transcribed = { text: string; error?: string };

const OUTCOME_TONE: Record<Outcome, string> = {
  first: 'bg-info-soft text-info',
  caller: 'bg-success-soft text-success',
  partly: 'bg-warning-soft text-warning',
  uncertain: 'bg-warning-soft text-warning',
  not_caller: 'bg-danger-soft text-danger',
  background: 'bg-danger-soft text-danger',
  no_speech: 'bg-surface-2 text-ink-3',
};

const sec = (ms: number) => (ms / 1000).toFixed(1);

export function CallSimulation({
  file,
  isolationModel,
  isolationPost,
  transcribe,
  modelName,
  modelReady,
  tx,
}: {
  /** The recording as a WAV at its own rate. */
  file: () => Blob;
  isolationModel: string;
  isolationPost: string;
  transcribe: (wav: Blob) => Promise<Transcribed>;
  modelName: string;
  modelReady: boolean;
  tx: (key: LabKey) => string;
}) {
  const [from, setFrom] = useState('');
  const [to, setTo] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [result, setResult] = useState<SimResult | null>(null);
  const [texts, setTexts] = useState<Record<string, Transcribed>>({});
  const [transcribing, setTranscribing] = useState(false);
  const audio = useRef<HTMLAudioElement | null>(null);
  const urls = useRef(new Map<string, string>());
  const [playing, setPlaying] = useState<string | null>(null);

  useEffect(
    () => () => {
      audio.current?.pause();
      for (const u of urls.current.values()) URL.revokeObjectURL(u);
    },
    [],
  );

  const clip = async (token: string) => (await fetch(`/api/audio/clip/${token}`)).blob();

  const play = async (token: string) => {
    if (playing === token) {
      audio.current?.pause();
      setPlaying(null);
      return;
    }
    audio.current?.pause();
    let url = urls.current.get(token);
    if (!url) {
      url = URL.createObjectURL(await clip(token));
      urls.current.set(token, url);
    }
    const a = new Audio(url);
    a.addEventListener('ended', () => setPlaying((p) => (p === token ? null : p)));
    audio.current = a;
    setPlaying(token);
    void a.play();
  };

  const run = async () => {
    setBusy(true);
    setError('');
    setTexts({});
    audio.current?.pause();
    setPlaying(null);
    try {
      const form = new FormData();
      form.append('file', file(), 'original.wav');
      const a = Number.parseFloat(from);
      const b = Number.parseFloat(to);
      const caller = Number.isFinite(a) && Number.isFinite(b) && b > a ? { callerFromMs: a * 1000, callerToMs: b * 1000 } : {};
      form.append('options', JSON.stringify({ ...caller, isolationModel, isolationPost }));
      const res = await fetch('/api/audio/simulate', { method: 'POST', body: form });
      const body = (await res.json().catch(() => null)) as (SimResult & { error?: string }) | null;
      if (!res.ok || !body) throw new Error(body?.error ?? `HTTP ${res.status}`);
      setResult(body);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  /** Each phrase twice with the page's engine: as recorded, and as the agent would hear it. */
  const transcribeAll = async () => {
    if (!result || transcribing) return;
    setTranscribing(true);
    try {
      for (const p of result.phrases) {
        for (const token of [p.raw, p.heard]) {
          const t = await transcribe(await clip(token));
          setTexts((m) => ({ ...m, [token]: t }));
        }
      }
    } finally {
      setTranscribing(false);
    }
  };

  const text = (token: string) => {
    const t = texts[token];
    if (!t) return null;
    if (t.error) return <span className="text-danger">{t.error}</span>;
    return t.text ? t.text : <span className="text-ink-3">—</span>;
  };

  return (
    <div className="space-y-3 rounded-[12px] p-4 hairline">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h4 className="text-[13px] font-semibold text-ink">{tx('sim_title')}</h4>
        <Button size="sm" loading={busy} disabled={busy} onClick={() => void run()}>
          {busy ? tx('sim_running') : tx('sim_run')}
        </Button>
      </div>
      <p className="text-[11.5px] leading-snug text-ink-3">{tx('sim_note')}</p>
      <div className="flex flex-wrap items-center gap-2 text-[12px] text-ink-2">
        <label className="flex items-center gap-1.5">
          {tx('sim_from')}
          <input
            type="number"
            min={0}
            step={0.1}
            value={from}
            onChange={(e) => setFrom(e.target.value)}
            className="w-20 rounded-[8px] bg-surface-2 px-2 py-1 font-mono text-ink hairline"
          />
        </label>
        <label className="flex items-center gap-1.5">
          {tx('sim_to')}
          <input
            type="number"
            min={0}
            step={0.1}
            value={to}
            onChange={(e) => setTo(e.target.value)}
            className="w-20 rounded-[8px] bg-surface-2 px-2 py-1 font-mono text-ink hairline"
          />
        </label>
        <span className="text-[11.5px] text-ink-3">{tx('sim_auto')}</span>
      </div>
      {error && <p className="text-[12px] text-danger">{error}</p>}

      {result && (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center gap-2 text-[12px]">
            <button
              type="button"
              onClick={() => void play(result.heard.token)}
              className="flex items-center gap-1.5 rounded-[10px] bg-brand px-3 py-1.5 font-medium text-white"
            >
              {playing === result.heard.token ? <IconPause size={13} /> : <IconPlay size={13} />}
              {tx('sim_heard')}
            </button>
            <span className="text-ink-3">
              {result.isolation.used ? `${result.isolation.model} · ${result.isolation.post}` : tx('sim_off_iso')}
              {!result.speakerCheck.used && ` · ${tx('sim_off_speaker')}`}
              {result.backgroundDb !== null && result.isolation.used && ` · ≥ ${result.backgroundDb} dB ${tx('sim_below')}`}
              {` · ${(result.totalMs / 1000).toFixed(1)} s`}
            </span>
            <Button
              size="sm"
              loading={transcribing}
              disabled={!modelReady || transcribing}
              onClick={() => void transcribeAll()}
              className="ml-auto"
            >
              {tx('sim_transcribe')} · {modelName}
            </Button>
          </div>

          <div className="min-w-0 overflow-x-auto">
            <table className="w-full min-w-[640px] text-left text-[12px]">
              <thead className="text-[11px] tracking-wide text-ink-3 uppercase">
                <tr>
                  <th className="py-1.5 pr-3 font-semibold">{tx('sim_phrase')}</th>
                  <th className="py-1.5 pr-3 font-semibold">{tx('sim_outcome')}</th>
                  <th className="py-1.5 pr-3 font-semibold">{tx('sim_isolation')}</th>
                  <th className="py-1.5 pr-3 font-semibold">{tx('sim_speaker')}</th>
                  <th className="py-1.5 font-semibold">{tx('sim_text')}</th>
                </tr>
              </thead>
              <tbody>
                {result.phrases.map((p) => (
                  <tr key={`${p.startMs}-${p.endMs}`} className="align-top hairline-t">
                    <td className="py-2 pr-3 font-mono whitespace-nowrap text-ink-2">
                      <div className="flex items-center gap-1">
                        <button
                          type="button"
                          aria-label="raw"
                          onClick={() => void play(p.raw)}
                          className="rounded-full p-1 text-ink-2 hover:bg-surface-2"
                        >
                          {playing === p.raw ? <IconPause size={12} /> : <IconPlay size={12} />}
                        </button>
                        {sec(p.startMs)}–{sec(p.endMs)} s
                      </div>
                    </td>
                    <td className="py-2 pr-3">
                      <span className={cn('rounded-full px-2 py-0.5 text-[11px] font-medium whitespace-nowrap', OUTCOME_TONE[p.outcome])}>
                        {tx(`o_${p.outcome}`)}
                      </span>
                      {p.acceptance && (
                        <div className="mt-1 font-mono text-[10.5px] text-ink-3">{p.acceptance.reason}</div>
                      )}
                    </td>
                    <td className="py-2 pr-3 font-mono text-[11.5px] whitespace-nowrap text-ink-2">
                      {p.isolation
                        ? p.isolation.status !== 'ran'
                          ? p.isolation.status
                          : p.isolation.belowCallerDb === null
                            ? `${p.isolation.ms} ms`
                            : `${p.isolation.belowCallerDb.toFixed(0)} dB ${tx('sim_below')}`
                        : '—'}
                    </td>
                    <td className="py-2 pr-3 text-[11.5px] text-ink-2">
                      {p.speaker ? (
                        <div className="space-y-1">
                          <div className="font-mono whitespace-nowrap">
                            {p.speaker.status} · {sec(p.speaker.keptMs)}/{sec(p.speaker.mutedMs)} s
                          </div>
                          <div className="flex flex-wrap gap-1">
                            {p.speaker.pieces.map((x, i) => (
                              <span
                                key={i}
                                className={cn(
                                  'rounded-full px-1.5 font-mono text-[10.5px]',
                                  x.kept ? 'bg-success-soft text-success' : 'bg-danger-soft text-danger',
                                )}
                              >
                                {x.score === null ? 'short' : x.score.toFixed(2)}
                              </span>
                            ))}
                          </div>
                        </div>
                      ) : (
                        '—'
                      )}
                    </td>
                    <td className="py-2 text-[12px] text-ink">
                      <div className="flex items-start gap-1">
                        <button
                          type="button"
                          aria-label="heard"
                          onClick={() => void play(p.heard)}
                          className="rounded-full p-1 text-ink-2 hover:bg-surface-2"
                        >
                          {playing === p.heard ? <IconPause size={12} /> : <IconPlay size={12} />}
                        </button>
                        <div className="min-w-0 space-y-0.5">
                          <div className="text-ink-3">{text(p.raw) ?? '…'}</div>
                          <div>→ {text(p.heard) ?? '…'}</div>
                        </div>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}
