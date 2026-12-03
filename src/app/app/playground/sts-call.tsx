'use client';

/**
 * The Playground's speech-to-speech call (gemini-4-live): one model hears the caller and answers in
 * its own voice, looking things up in the agent's knowledge base when it decides to. No STT, LLM or
 * TTS choice applies here; the voice is one of Google's prebuilt voices. See src/lib/sts.ts and
 * backend/app/sts.py.
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import type { Translate } from '@/lib/i18n';
import type { Locale } from '@/lib/types';
import { cn } from '@/lib/utils';
import {
  StsClient,
  voiceLabel,
  voicesByGender,
  type StsCitation,
  type StsEvent,
  type StsInfo,
  type StsSearch,
} from '@/lib/sts';
import { ModelMenu } from '@/components/ui/model-menu';
import { Card, Spinner } from '@/components/ui/primitives';
import { Select } from '@/components/ui/forms';
import { useToast } from '@/components/ui/overlays';
import { IconHandset, IconHangUp } from '@/app/demo/icons';
import { IconBook, IconMic, IconMicOff, IconSparkle, IconVolume } from '@/components/icons';

const VOICE_KEY = 'callmind.playground.sts.voice';
const PIN_KEY = 'callmind.playground.sts.pin';

interface Line {
  id: number;
  role: 'caller' | 'agent';
  text: string;
  done: boolean;
  searches: StsSearch[];
  citations: StsCitation[];
  latencyMs?: number;
}

type Phase = 'idle' | 'connecting' | 'live';

export function StsCall({
  agentId,
  agentName,
  primaryLang,
  sts,
  isolationAvailable,
  isolationOn,
  onToggleIsolation,
  t,
}: {
  agentId: string;
  agentName: string;
  primaryLang: Locale;
  sts: StsInfo;
  /** The Nearfield model runs on the server: the switch can be offered. */
  isolationAvailable: boolean;
  isolationOn: boolean;
  onToggleIsolation: () => void;
  t: Translate;
}) {
  const toast = useToast();
  const model = sts.models[0];
  const [voice, setVoice] = useState(sts.defaultVoice ?? sts.voices[0]?.id ?? '');
  const [pin, setPin] = useState(false);
  useEffect(() => {
    try {
      const saved = localStorage.getItem(VOICE_KEY);
      if (saved && sts.voices.some((v) => v.id === saved)) setVoice(saved);
      setPin(localStorage.getItem(PIN_KEY) === '1');
    } catch {
      /* storage blocked: defaults */
    }
  }, [sts.voices]);

  const [phase, setPhase] = useState<Phase>('idle');
  const [lines, setLines] = useState<Line[]>([]);
  const [agentSpeaking, setAgentSpeaking] = useState(false);
  const [muted, setMuted] = useState(false);
  const [lastMs, setLastMs] = useState<number | null>(null);
  const [allMs, setAllMs] = useState<number[]>([]);
  const [tokens, setTokens] = useState<number | null>(null);
  const [seconds, setSeconds] = useState(0);
  const [level, setLevel] = useState(0);
  const [note, setNote] = useState<string | null>(null);
  const clientRef = useRef<StsClient | null>(null);
  const seqRef = useRef(0);
  const scrollRef = useRef<HTMLDivElement>(null);
  const pendingLatency = useRef<number | null>(null);
  const pendingSearches = useRef<StsSearch[]>([]);

  useEffect(() => {
    scrollRef.current?.scrollTo({ top: scrollRef.current.scrollHeight, behavior: 'smooth' });
  }, [lines]);

  // The session clock and the microphone meter while live.
  useEffect(() => {
    if (phase !== 'live') return;
    const started = Date.now();
    const id = window.setInterval(() => {
      setSeconds(Math.floor((Date.now() - started) / 1000));
      setLevel(clientRef.current?.level ?? 0);
    }, 120);
    return () => window.clearInterval(id);
  }, [phase]);

  // The transcript lives in a ref and is copied into state after each change: no side effects run inside
  // state updaters (React runs those twice in development, which lost the searches shown under answers).
  const linesRef = useRef<Line[]>([]);
  const commit = useCallback(() => setLines([...linesRef.current]), []);
  const openLine = (role: Line['role']) => [...linesRef.current].reverse().find((l) => l.role === role && !l.done);

  /** Add text to the open line of `role`, or open one. */
  const append = useCallback(
    (role: Line['role'], text: string) => {
      const open = openLine(role);
      if (open) {
        open.text += text;
      } else {
        const line: Line = { id: ++seqRef.current, role, text, done: false, searches: [], citations: [] };
        if (role === 'agent') {
          line.searches = pendingSearches.current;
          pendingSearches.current = [];
          if (pendingLatency.current !== null) line.latencyMs = pendingLatency.current;
          pendingLatency.current = null;
        }
        linesRef.current.push(line);
      }
      commit();
    },
    [commit],
  );

  const onEvent = useCallback(
    (e: StsEvent) => {
      switch (e.type) {
        case 'ready':
          setPhase('live');
          setNote(null);
          break;
        case 'heard':
          append('caller', e.text);
          break;
        case 'said':
          append('agent', e.text);
          break;
        case 'search': {
          // Shown under the answer it fed: the open agent line, or the next one (searches come before speech).
          const open = openLine('agent');
          if (open) open.searches = [...open.searches, e.search];
          else pendingSearches.current = [...pendingSearches.current, e.search];
          commit();
          break;
        }
        case 'latency': {
          setLastMs(e.ms);
          setAllMs((prev) => [...prev, e.ms]);
          const open = openLine('agent');
          if (open) open.latencyMs = e.ms;
          else pendingLatency.current = e.ms;
          commit();
          break;
        }
        case 'turn':
          for (const l of linesRef.current) {
            if (l.done) continue;
            l.done = true;
            if (l.role === 'agent') l.citations = e.citations;
          }
          commit();
          break;
        case 'interrupted':
          for (const l of linesRef.current) if (l.role === 'agent') l.done = true;
          commit();
          break;
        case 'speaking':
          setAgentSpeaking(e.on);
          break;
        case 'usage':
          setTokens(e.total);
          break;
        case 'goAway':
          setNote(t('sts.goAway', 'Google ends this connection soon (about 10 minutes per call).'));
          break;
        case 'isolation':
          break;
        case 'error':
          toast.error(t('sts.errorTitle', 'Speech-to-speech call failed'), e.detail ? `${e.code}: ${e.detail}` : e.code);
          clientRef.current?.stop();
          clientRef.current = null;
          setPhase('idle');
          setAgentSpeaking(false);
          break;
        case 'closed':
          if (e.code && e.code !== 1000 && e.code !== 1005) {
            setNote(`${t('sts.closed', 'The call ended')}: ${e.reason || e.code}`);
          }
          clientRef.current?.stop();
          clientRef.current = null;
          setPhase('idle');
          setAgentSpeaking(false);
          break;
      }
    },
    [append, t, toast],
  );

  const startCall = async () => {
    if (phase !== 'idle') return;
    setPhase('connecting');
    linesRef.current = [];
    setLines([]);
    setLastMs(null);
    setAllMs([]);
    setTokens(null);
    setSeconds(0);
    setMuted(false);
    setNote(null);
    pendingSearches.current = [];
    pendingLatency.current = null;
    const client = new StsClient(
      { agentId, voice, isolation: isolationAvailable && isolationOn, language: primaryLang, pinLanguage: pin },
      onEvent,
    );
    clientRef.current = client;
    try {
      await client.open();
    } catch (err) {
      clientRef.current = null;
      setPhase('idle');
      toast.error(t('play.toast.micTitle', 'Microphone problem'), err instanceof Error ? err.message : String(err));
    }
  };

  const hangUp = () => {
    clientRef.current?.stop();
    clientRef.current = null;
    setPhase('idle');
    setAgentSpeaking(false);
    for (const l of linesRef.current) l.done = true;
    commit();
  };

  // Leaving the page (or switching back to the pipeline) ends the call.
  useEffect(() => () => clientRef.current?.stop(), []);

  const toggleIsolation = () => {
    onToggleIsolation();
    clientRef.current?.setIsolation(!isolationOn);
  };

  const toggleMute = () => {
    setMuted((m) => {
      clientRef.current?.setMuted(!m);
      return !m;
    });
  };

  const avg = allMs.length ? allMs.reduce((a, b) => a + b, 0) / allMs.length : null;
  const status =
    phase === 'connecting'
      ? t('sts.connecting', 'Connecting…')
      : phase === 'idle'
        ? t('sts.idle', 'Not in a call')
        : agentSpeaking
          ? t('sts.speaking', 'Agent speaking')
          : t('sts.listening', 'Listening');
  const groups = voicesByGender(sts.voices);
  const genderName = { female: t('sts.female', 'Female'), male: t('sts.male', 'Male'), neutral: t('sts.neutral', 'Neutral') };

  return (
    <div className="flex flex-col gap-3 lg:min-h-0 lg:flex-1">
      {/* What answers: the STS model and its voice (fixed for the call, as Google requires). */}
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-[12.5px] text-ink-3">{t('sts.model', 'Model')}</span>
        <ModelMenu
          options={sts.models.map((m) => ({ id: m.id, name: m.name, detail: m.detail, ready: m.available, setup: m.setup }))}
          value={model?.id ?? ''}
          onChange={() => {}}
          needsLabel={t('lab.missing', 'Needs {setup}')}
        />
        <span className="text-[12.5px] text-ink-3">{t('play.voiceLabel', 'Voice')}</span>
        <Select
          value={voice}
          disabled={phase !== 'idle'}
          onChange={(e) => {
            setVoice(e.target.value);
            try {
              localStorage.setItem(VOICE_KEY, e.target.value);
            } catch {
              /* this page only */
            }
          }}
          className="w-auto min-w-[220px]"
        >
          {groups.map(([gender, list]) => (
            <optgroup key={gender} label={`${genderName[gender]} (${list.length})`}>
              {list.map((v) => (
                <option key={v.id} value={v.id}>
                  {voiceLabel(v)}
                </option>
              ))}
            </optgroup>
          ))}
        </Select>
        <label className="flex items-center gap-1.5 text-[12.5px] text-ink-2">
          <input
            type="checkbox"
            checked={pin}
            disabled={phase !== 'idle'}
            onChange={(e) => {
              setPin(e.target.checked);
              try {
                localStorage.setItem(PIN_KEY, e.target.checked ? '1' : '0');
              } catch {
                /* this page only */
              }
            }}
          />
          {t('sts.pin', 'Always answer in {lang}').replace('{lang}', primaryLang.toUpperCase())}
        </label>
      </div>

      <div className="grid gap-4 lg:min-h-0 lg:flex-1 lg:grid-cols-[1fr_320px]">
        <Card padded={false} className="flex min-h-[520px] flex-col overflow-hidden lg:min-h-0">
          <div className="flex flex-wrap items-center justify-between gap-3 px-5 py-3.5 hairline-b">
            <div className="flex items-center gap-2.5">
              <span className="flex h-8 w-8 items-center justify-center rounded-full bg-brand text-white">
                <IconSparkle size={16} />
              </span>
              <div>
                <div className="text-[13.5px] font-semibold text-ink">{agentName}</div>
                <div className="text-[11.5px] text-ink-3">
                  {model?.name ?? 'Gemini 4 Live'} · {t('sts.mode', 'speech to speech')}
                </div>
              </div>
            </div>
            <span
              className={cn(
                'inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-[11.5px] font-medium',
                phase === 'live' && agentSpeaking
                  ? 'bg-warning-soft text-warning'
                  : phase === 'live'
                    ? 'bg-brand-soft text-brand'
                    : 'bg-surface-3 text-ink-3',
              )}
            >
              {phase === 'connecting' ? (
                <Spinner size={12} />
              ) : agentSpeaking ? (
                <IconVolume size={12} />
              ) : (
                <IconMic size={12} />
              )}
              {status}
            </span>
          </div>

          <div ref={scrollRef} className="min-h-0 flex-1 overflow-y-auto">
            <div className="mx-auto flex min-h-full max-w-3xl flex-col gap-3 p-5">
              {lines.length === 0 && phase === 'idle' && (
                <p className="m-auto max-w-sm text-center text-[12.5px] leading-relaxed text-ink-3">
                  {t(
                    'sts.empty',
                    'Answer the call and talk. One model hears you and answers by voice; it searches the knowledge base when it needs a fact. Headphones help: the agent should not hear itself.',
                  )}
                </p>
              )}
              {lines.map((l) => (
                <StsBubble key={l.id} line={l} t={t} />
              ))}
              {note && <p className="text-center text-[11.5px] text-warning">{note}</p>}
            </div>
          </div>

          <div className="bg-surface-2 px-5 py-4 hairline-t">
            <div className="grid items-center gap-3 sm:grid-cols-[1fr_auto_1fr]">
              <div className="flex flex-wrap items-center gap-1.5">
                {isolationAvailable && (
                  <button
                    type="button"
                    onClick={toggleIsolation}
                    aria-pressed={isolationOn}
                    title={t(
                      'sts.isolationHint',
                      'Nearfield on the server turns down voices farther from your microphone before Gemini hears them (80 ms). Can be switched mid-call.',
                    )}
                    className={cn(
                      'inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-[11px] font-medium transition-colors',
                      isolationOn ? 'bg-brand text-white shadow-e1' : 'bg-surface-3 text-ink-2 hover:text-ink',
                    )}
                  >
                    <span aria-hidden className={cn('h-1.5 w-1.5 rounded-full', isolationOn ? 'bg-white' : 'bg-ink-3')} />
                    {t('play.isolation', 'Voice isolation')}
                  </button>
                )}
                {phase === 'live' && (
                  <div className="ml-1 h-1.5 w-20 overflow-hidden rounded-full bg-surface-3" aria-hidden>
                    <div
                      className="h-full bg-success transition-[width] duration-100"
                      style={{ width: `${Math.min(100, level * 600)}%` }}
                    />
                  </div>
                )}
              </div>

              <div className="flex flex-col items-center gap-2 justify-self-center">
                {phase === 'idle' ? (
                  <button
                    type="button"
                    onClick={() => void startCall()}
                    disabled={!sts.available}
                    aria-label={t('play.call.answer', 'Answer')}
                    title={sts.available ? undefined : t('lab.missing', 'Needs {setup}').replace('{setup}', 'GEMINI_API_KEY')}
                    style={{ color: '#ffffff' }}
                    className="flex h-[72px] w-[72px] items-center justify-center rounded-full bg-success shadow-e2 transition-all duration-200 hover:scale-105 hover:brightness-110 disabled:opacity-40"
                  >
                    <IconHandset width={30} height={30} fill="currentColor" stroke="none" />
                  </button>
                ) : (
                  <div className="flex items-center gap-4">
                    <button
                      type="button"
                      onClick={toggleMute}
                      disabled={phase !== 'live'}
                      aria-pressed={muted}
                      aria-label={muted ? t('play.call.unmute', 'Turn mic on') : t('play.call.mute', 'Turn mic off')}
                      className={cn(
                        'flex h-12 w-12 items-center justify-center rounded-full shadow-e1 transition-colors disabled:opacity-40',
                        muted ? 'bg-ink text-white' : 'bg-surface text-ink hairline',
                      )}
                    >
                      {muted ? <IconMicOff size={18} /> : <IconMic size={18} />}
                    </button>
                    <button
                      type="button"
                      onClick={hangUp}
                      aria-label={t('play.call.hangUp', 'Hang up')}
                      style={{ color: '#ffffff' }}
                      className="flex h-[60px] w-[60px] items-center justify-center rounded-full bg-danger shadow-e2 transition-all duration-200 hover:brightness-110"
                    >
                      <IconHangUp width={26} height={26} fill="currentColor" stroke="none" />
                    </button>
                  </div>
                )}
              </div>
              <div className="text-right text-[11.5px] text-ink-3 tabular">
                {phase !== 'idle' && `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`}
              </div>
            </div>
          </div>
        </Card>

        {/* The numbers of this call. */}
        <Card className="flex flex-col gap-3 self-start">
          <div className="text-[12px] font-semibold uppercase tracking-[0.04em] text-ink-3">
            {t('sts.thisCall', 'This call')}
          </div>
          <Stat label={t('sts.lastReply', 'Reply started after you stopped')} value={lastMs === null ? '—' : `${(lastMs / 1000).toFixed(2)} s`} />
          <Stat label={t('sts.avgReply', 'Average this call')} value={avg === null ? '—' : `${(avg / 1000).toFixed(2)} s`} />
          <Stat label={t('sts.tokens', 'Tokens (last usage report)')} value={tokens === null ? '—' : String(tokens)} />
          <Stat
            label={t('sts.searches', 'Knowledge-base searches')}
            value={String(lines.reduce((n, l) => n + l.searches.length, 0))}
          />
          <p className="text-[11.5px] leading-relaxed text-ink-3">
            {t(
              'sts.how',
              'Reply time is measured from your microphone going quiet, so it includes Google’s own end-of-speech wait. The model decides when to search; each search is shown under the answer it fed.',
            )}
          </p>
        </Card>
      </div>
    </div>
  );
}

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-[10px] bg-surface-2 px-3 py-2">
      <div className="text-[17px] font-semibold text-ink tabular">{value}</div>
      <div className="text-[11px] text-ink-3">{label}</div>
    </div>
  );
}

function StsBubble({ line, t }: { line: Line; t: Translate }) {
  const isCaller = line.role === 'caller';
  return (
    <div className={cn('flex', isCaller ? 'justify-end' : 'justify-start')}>
      <div className={cn('max-w-[78%]', isCaller && 'text-right')}>
        <div
          className={cn(
            'inline-block rounded-[14px] px-3.5 py-2.5 text-left text-[13.5px] leading-relaxed',
            isCaller ? 'rounded-br-[5px] bg-brand text-white' : 'rounded-bl-[5px] bg-surface-3 text-ink',
            !line.done && 'opacity-70',
          )}
        >
          {line.text}
        </div>
        {!isCaller && (line.searches.length > 0 || line.latencyMs !== undefined) && (
          <div className="mt-1 flex flex-col gap-1 text-[11px] text-ink-3">
            {line.latencyMs !== undefined && <span className="tabular">{(line.latencyMs / 1000).toFixed(2)} s</span>}
            {line.searches.map((s, i) => (
              <span key={i} className="inline-flex flex-wrap items-center gap-1">
                <IconBook size={11} />
                {s.open ? (
                  <>
                    {t('sts.opened', 'Opened page')} {s.query}: {s.hits[0]?.title ?? t('sts.noSuchPage', 'no such page')}
                  </>
                ) : (
                  <>
                    {t('sts.searched', 'Searched')}: “{s.query}” →{' '}
                    {s.failed
                      ? t('sts.searchFailed', 'search failed')
                      : s.hits.length
                        ? s.hits.map((h) => h.title).join(', ')
                        : t('sts.nothingFound', 'nothing found')}
                  </>
                )}
                <span className="tabular">· {s.ms} ms</span>
              </span>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
