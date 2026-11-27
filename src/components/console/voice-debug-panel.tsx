'use client';

import { useEffect, useRef, useState } from 'react';
import { Card } from '@/components/ui/primitives';
import type { TurnPhase, VoiceDebugEvent } from '@/lib/voice/turn-gate';
import type { NeuralVadSnapshot } from '@/lib/voice/neural-vad';
import type { IsolationReport, SpeakerCheck } from '@/lib/demo-shared';

/**
 * Live voice debugging for the Playground (developer view, off by default):
 * the turn phase, mic level, the caller's learned level, and every recent
 * accept/reject decision with its reason. Holds no audio and no transcript.
 *
 * Turned on with `?voiceDebug=1` in the URL (remembered in this browser) and
 * off with `?voiceDebug=0`.
 */

const KEY = 'callmind.voiceDebug';
const MAX_EVENTS = 14;

export function useVoiceDebugEnabled(): boolean {
  const [on, setOn] = useState(false);
  useEffect(() => {
    try {
      const flag = new URLSearchParams(window.location.search).get('voiceDebug');
      if (flag === '1') localStorage.setItem(KEY, '1');
      if (flag === '0') localStorage.removeItem(KEY);
      setOn(localStorage.getItem(KEY) === '1');
    } catch {
      setOn(false);
    }
  }, []);
  return on;
}

/** Collects the hook's debug events (pass `push` as `onDebug`). */
export function useVoiceDebugLog(enabled: boolean) {
  const [events, setEvents] = useState<VoiceDebugEvent[]>([]);
  const pending = useRef<VoiceDebugEvent[]>([]);
  const push = useRef((event: VoiceDebugEvent) => {
    pending.current.push(event);
  });
  useEffect(() => {
    if (!enabled) return;
    // Batch into React a few times a second: decisions arrive per animation frame.
    const id = setInterval(() => {
      if (!pending.current.length) return;
      const fresh = pending.current;
      pending.current = [];
      setEvents((list) => [...fresh.reverse(), ...list].slice(0, MAX_EVENTS));
    }, 250);
    return () => clearInterval(id);
  }, [enabled]);
  return { events, onDebug: enabled ? push.current : undefined };
}

const PHASE_TONE: Record<TurnPhase, string> = {
  idle: 'bg-surface-2 text-ink-3',
  listening: 'bg-success-soft text-success',
  capturing: 'bg-brand-soft text-brand',
  finalizing: 'bg-brand-soft text-brand',
  thinking: 'bg-warning-soft text-warning',
  speaking: 'bg-info-soft text-info',
  rearming: 'bg-surface-2 text-ink-2',
  error: 'bg-danger-soft text-danger',
};

/** The server's voice isolation, as it really ran (not a setting read from this page). */
function isolationText(on: boolean | null, last: IsolationReport | null): string {
  if (on === null) return 'no call yet';
  if (!on) return 'off (VOICE_ISOLATION_BROWSER)';
  if (!last) return 'on · waiting for a phrase';
  if (last.status !== 'ran') return `${last.status}${last.error ? `: ${last.error}` : ''} (original audio used)`;
  const db = (v: number | null) => (v === null ? '?' : v.toFixed(0));
  const below = last.belowCallerDb == null ? '' : ` · ${last.belowCallerDb.toFixed(0)} dB below caller`;
  const verdict = last.background ? ' · background, ignored' : '';
  const how = last.streamed ? `ran while spoken (+${last.ms} ms)` : `ran ${last.ms} ms after`;
  return `${how} · ${last.continued ? 'call state' : 'first phrase'} · ${db(last.levelInDb)} → ${db(last.levelOutDb)} dB${below}${verdict}`;
}

export function VoiceDebugPanel({
  events,
  getPhase,
  getTurnId,
  getSpeakerReference,
  getVadSnapshot,
  level,
  speakerCheck,
  isolationOn = null,
  isolation = null,
}: {
  events: VoiceDebugEvent[];
  getPhase: () => TurnPhase;
  getTurnId: () => number;
  getSpeakerReference: () => number;
  getVadSnapshot: () => NeuralVadSnapshot;
  level: number;
  /** The server's speaker check on the last phrase (null: off or not yet). */
  speakerCheck?: SpeakerCheck | null;
  /** Whether the server isolates the caller's voice in this call (null: no call yet). */
  isolationOn?: boolean | null;
  /** What isolation did on the last phrase. */
  isolation?: IsolationReport | null;
}) {
  const [, tick] = useState(0);
  useEffect(() => {
    const id = setInterval(() => tick((n) => n + 1), 200);
    return () => clearInterval(id);
  }, []);
  const phase = getPhase();
  const reference = getSpeakerReference();
  const vad = getVadSnapshot();
  return (
    <Card>
      <div className="flex items-center justify-between gap-2">
        <h3 className="text-[14px] font-semibold text-ink">Voice debug</h3>
        <span className={`rounded-full px-2 py-0.5 text-[11px] font-semibold ${PHASE_TONE[phase]}`}>{phase}</span>
      </div>
      <dl className="mt-3 grid grid-cols-2 gap-x-3 gap-y-1 text-[12px]">
        <dt className="text-ink-3">Turn</dt>
        <dd className="text-right font-mono text-ink">{getTurnId()}</dd>
        <dt className="text-ink-3">Mic level</dt>
        <dd className="text-right font-mono text-ink">{level.toFixed(2)}</dd>
        <dt className="text-ink-3">Caller level (learned)</dt>
        <dd className="text-right font-mono text-ink">{reference ? reference.toFixed(3) : '—'}</dd>
        <dt className="text-ink-3">VAD</dt>
        <dd className="text-right font-mono text-ink">
          {vad.engine === 'silero'
            ? `silero p=${vad.prob.toFixed(2)} · ${vad.inferenceMs.toFixed(1)} ms${vad.dropped ? ` · ${vad.dropped} dropped` : ''}`
            : 'energy'}
        </dd>
        <dt className="text-ink-3">Gating</dt>
        <dd className="text-right text-ink">strict (thinking ignores the mic)</dd>
        <dt className="text-ink-3">Voice isolation</dt>
        <dd className="text-right text-ink">{isolationText(isolationOn, isolation)}</dd>
      </dl>
      <div className="mt-3 rounded-[10px] bg-surface-2 p-2.5 text-[12px]">
        <div className="flex items-center justify-between gap-2">
          <span className="font-medium text-ink">Speaker check</span>
          <span className="font-mono text-ink-2">
            {speakerCheck ? speakerCheck.status : 'off / no phrase yet'}
          </span>
        </div>
        {speakerCheck && speakerCheck.pieces.length > 0 && (
          <>
            <div className="mt-1 text-ink-3">
              kept {(speakerCheck.keptMs / 1000).toFixed(1)} s · muted {(speakerCheck.mutedMs / 1000).toFixed(1)} s ·
              threshold {speakerCheck.threshold.toFixed(2)} · {speakerCheck.ms.toFixed(0)} ms
            </div>
            <div className="mt-1 flex flex-wrap gap-1">
              {speakerCheck.pieces.map((p, i) => (
                <span
                  key={i}
                  title={`${(p.startMs / 1000).toFixed(1)}–${(p.endMs / 1000).toFixed(1)} s`}
                  className={`rounded-full px-1.5 py-0.5 font-mono text-[10.5px] ${p.kept ? 'bg-success-soft text-success' : 'bg-danger-soft text-danger'}`}
                >
                  {p.score === null ? 'short' : p.score.toFixed(2)}
                </span>
              ))}
            </div>
          </>
        )}
      </div>
      <ul className="mt-3 max-h-56 space-y-0.5 overflow-y-auto font-mono text-[11px]">
        {events.map((e, i) => (
          <li key={`${e.at}-${i}`} className="flex justify-between gap-2">
            <span className={e.kind === 'rejected' ? 'text-danger' : e.kind === 'accepted' ? 'text-success' : 'text-ink-2'}>
              {e.kind}
              {e.reason ? `: ${e.reason}` : ''}
            </span>
            <span className="text-ink-3">
              #{e.turnId} {e.phase}
              {e.level !== undefined ? ` ${e.level.toFixed(3)}` : ''}
            </span>
          </li>
        ))}
        {!events.length && <li className="text-ink-3">No decisions yet.</li>}
      </ul>
    </Card>
  );
}
