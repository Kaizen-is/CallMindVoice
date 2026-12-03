'use client';

import { useEffect, useMemo, useRef, useState } from 'react';
import Link from 'next/link';
import { translator } from '@/lib/i18n';
import type { UiLocale } from '@/lib/types';
import { cn } from '@/lib/utils';
import type { StsModel, StsVoice } from '@/lib/sts';
import { Badge, Card, PageHeader, Spinner } from '@/components/ui/primitives';
import { Input } from '@/components/ui/forms';
import { useToast } from '@/components/ui/overlays';
import { IconPlay, IconStop } from '@/components/icons';
import { GenderBadge } from '@/components/ui/gender-badge';

/** A voice with its sample line (said by gemini-4-live itself, backend/app/sts_samples.py). */
type SampledVoice = StsVoice & { sample?: string; sampleReady?: boolean };

/**
 * Models ▸ STS: speech-to-speech models (one model hears the caller and answers by voice, in place of
 * STT, an LLM and TTS). Today: Google's Gemini 4 Live, tried in the Playground with the STS button.
 */
export function StsModels({
  locale,
  available,
  isolation,
  models,
  voices,
  tool,
  tools,
}: {
  locale: UiLocale;
  available: boolean;
  isolation: boolean;
  models: StsModel[];
  voices: SampledVoice[];
  tool: { name: string; description: string };
  tools?: Array<{ name: string; description: string }>;
}) {
  const t = translator(locale);
  const toast = useToast();
  const [loading, setLoading] = useState<string | null>(null);
  const [playing, setPlaying] = useState<string | null>(null);
  const audio = useRef<HTMLAudioElement | null>(null);
  const cache = useRef(new Map<string, string>());
  useEffect(
    () => () => {
      audio.current?.pause();
      for (const url of cache.current.values()) URL.revokeObjectURL(url);
    },
    [],
  );
  const stop = () => {
    audio.current?.pause();
    setPlaying(null);
  };
  const play = async (v: SampledVoice) => {
    if (playing === v.id) return stop();
    stop();
    let url = cache.current.get(v.id);
    if (!url) {
      setLoading(v.id);
      const res = await fetch(`/api/playground/sts/sample?voice=${encodeURIComponent(v.id)}`).catch(() => null);
      setLoading(null);
      if (!res?.ok) {
        toast.error(t('voices.failed', 'Could not play this voice'), `${v.name} · Gemini 4 Live`);
        return;
      }
      url = URL.createObjectURL(await res.blob());
      cache.current.set(v.id, url);
    }
    const el = new Audio(url);
    audio.current = el;
    el.onended = () => setPlaying((p) => (p === v.id ? null : p));
    setPlaying(v.id);
    void el.play().catch(() => setPlaying(null));
  };
  const modelName = models[0]?.name ?? 'Gemini 4 Live';
  const [gender, setGender] = useState<'' | StsVoice['gender']>('');
  const [query, setQuery] = useState('');
  const shown = useMemo(() => {
    const q = query.trim().toLowerCase();
    return voices.filter(
      (v) =>
        (!gender || v.gender === gender) &&
        (!q || [v.id, v.name, v.lang, v.persona, v.note].join(' ').toLowerCase().includes(q)),
    );
  }, [voices, gender, query]);
  const count = (g: StsVoice['gender']) => voices.filter((v) => v.gender === g).length;

  return (
    <div className="flex w-full flex-col gap-4">
      <PageHeader
        title={t('sts.page.title', 'Speech to speech')}
        subtitle={t(
          'sts.page.subtitle',
          'One model hears the caller and answers by voice: no separate STT, language model or TTS. Try it in the Playground with the STS button.',
        )}
      />

      {models.map((m) => (
        <Card key={m.id} className="flex flex-col gap-3">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-[15px] font-semibold text-ink">{m.name}</span>
            <Badge tone="neutral">{m.vendor}</Badge>
            <code className="rounded bg-surface-3 px-1.5 py-0.5 text-[11.5px] text-ink-2">{m.id}</code>
            {available ? (
              <Badge tone="success" dot>
                {t('sts.page.ready', 'Ready')}
              </Badge>
            ) : (
              <Badge tone="warning" dot>
                {t('lab.missing', 'Needs {setup}').replace('{setup}', m.setup)}
              </Badge>
            )}
            <Link
              href="/app/playground"
              className="ml-auto text-[12.5px] font-medium text-brand hover:underline"
            >
              {t('sts.page.try', 'Try it in the Playground →')}
            </Link>
          </div>
          <p className="text-[13px] leading-relaxed text-ink-2">{m.detail}</p>
          <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
            <Fact label={t('sts.page.in', 'Hears')} value="16 kHz PCM · 100 ms" />
            <Fact label={t('sts.page.out', 'Speaks')} value={t('sts.page.outValue', '24 kHz PCM, as it is made')} />
            <Fact label={t('sts.page.turns', 'Turn-taking')} value={t('sts.page.turnsValue', 'Google’s; talking over it stops it')} />
            <Fact label={t('sts.page.session', 'One connection')} value={t('sts.page.sessionValue', 'about 10 minutes')} />
          </div>
          <div className="rounded-[10px] bg-surface-2 p-3 text-[12.5px] leading-relaxed text-ink-2">
            <div className="mb-1 font-semibold text-ink">{t('sts.page.rag', 'Knowledge base')}</div>
            {t(
              'sts.page.ragBody',
              'At the start of each call the model gets a catalog of the agent’s knowledge base: every page by number and title (a website’s news only when there are few; the rest are searched). It decides by itself when it needs a fact: it opens a page from the catalog in full, or searches every page, as often as it needs. CallMind answers each call from the agent’s knowledge base or shared library. Each search and opened page shows under the answer in the Playground and is saved with the call as its sources.',
            )}
            {(tools ?? [tool]).map((x) => (
              <div key={x.name} className="mt-1.5 text-ink-3">
                <code className="text-[11.5px] text-ink-2">{x.name}</code> — {x.description}
              </div>
            ))}
          </div>
          <div className="rounded-[10px] bg-surface-2 p-3 text-[12.5px] leading-relaxed text-ink-2">
            <div className="mb-1 font-semibold text-ink">{t('play.isolation', 'Voice isolation')}</div>
            {isolation
              ? t(
                  'sts.page.isolationOn',
                  'Works with this model: Nearfield cleans the microphone on the server before Gemini hears it (80 ms). The speaker check does not: it judges a phrase after it ends, when Gemini is already answering.',
                )
              : t('sts.page.isolationOff', 'The Nearfield model is not installed on this server.')}
          </div>
        </Card>
      ))}

      <section className="mt-2 flex flex-col gap-3">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-[14px] font-semibold text-ink">
            {t('sts.page.voices', 'Voices')} · {voices.length}
          </span>
          <span className="text-[12px] text-ink-3">
            {t('sts.female', 'Female')} {count('female')} · {t('sts.male', 'Male')} {count('male')} · {t('sts.neutral', 'Neutral')} {count('neutral')}
          </span>
          <div className="ml-auto flex flex-wrap items-center gap-1.5">
            {(['', 'female', 'male', 'neutral'] as const).map((g) => (
              <button
                key={g || 'all'}
                type="button"
                onClick={() => setGender(g)}
                style={{ fontSize: 12, lineHeight: '18px' }}
                className={cn(
                  'rounded-full px-2.5 py-0.5 font-medium',
                  gender === g ? 'bg-brand text-white' : 'bg-surface-3 text-ink-2 hover:text-ink',
                )}
              >
                {g === '' ? t('sts.page.all', 'All') : t(`sts.${g}`, g)}
              </button>
            ))}
            <Input
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder={t('sts.page.search', 'Search name, accent, style…')}
              className="w-[220px]"
            />
          </div>
        </div>
        <p className="text-[12px] leading-relaxed text-ink-3">
          {t(
            'sts.page.voicesNote',
            '45 of Google’s 2,150 prebuilt voices, chosen to sound as close to Uzbek as possible. Google has no Uzbek voice, and a voice’s home language colours its Uzbek, so: Turkish (the only Turkic voices), Persian, Urdu and Russian first, then Arabic, which has Uzbek’s q, x and gʻ sounds; Hindi only among the neutral voices. Each sample is the voice speaking Uzbek through Gemini 4 Live. A voice is fixed for the whole call.',
          )}
        </p>
        <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
          {shown.map((v) => (
            <Card key={v.id} padded={false} className={cn('flex items-start gap-3 p-4', !available && !v.sampleReady && 'opacity-50')}>
              <button
                type="button"
                disabled={(!available && !v.sampleReady) || loading !== null}
                onClick={() => void play(v)}
                aria-label={`${t('voices.listen', 'Listen')} ${v.name}`}
                title={v.note}
                className={cn(
                  'flex h-10 w-10 shrink-0 items-center justify-center rounded-full transition-colors disabled:cursor-not-allowed',
                  playing === v.id ? 'bg-brand text-white' : 'bg-surface-2 text-ink hairline hover:bg-surface-3',
                )}
              >
                {loading === v.id ? <Spinner size={14} /> : playing === v.id ? <IconStop size={14} /> : <IconPlay size={14} />}
              </button>
              <div className="min-w-0 flex-1" title={v.note}>
                <div className="flex items-baseline justify-between gap-2">
                  <span className="truncate text-[14px] font-semibold text-ink">{v.name}</span>
                  <span className="shrink-0 text-[11px] text-ink-3">{modelName}</span>
                </div>
                <div className="mt-0.5 flex min-w-0 items-center gap-1.5">
                  <GenderBadge gender={v.gender} t={t} />
                  <span className="truncate text-[11.5px] text-ink-3">
                    {v.language ?? v.lang} · {v.persona}
                  </span>
                </div>
                {v.sample && <p className="mt-2 text-[12.5px] leading-snug text-ink-2">“{v.sample}”</p>}
              </div>
            </Card>
          ))}
        </div>
      </section>
    </div>
  );
}

function Fact({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-[10px] bg-surface-2 px-3 py-2">
      <div className="text-[11px] text-ink-3">{label}</div>
      <div className="text-[12.5px] font-medium text-ink">{value}</div>
    </div>
  );
}
