'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useRouter } from 'next/navigation';
import {
  endPlaygroundCallAction,
  listPlaygroundChatsAction,
  loadPlaygroundChatAction,
  playgroundTurnAction,
  type PlaygroundChat,
  type PlaygroundReply,
} from '@/app/actions/agent';
import { translator, type Translate } from '@/lib/i18n';
import type { Locale, UiLocale } from '@/lib/types';
import { cn, fmtLatency } from '@/lib/utils';
import { voiceInputAvailable } from '@/lib/catalog';
import { micSupported, type RecordingResult } from '@/lib/audio';
import {
  SILENCE_TIMEOUT_MS,
  useVoiceSession,
  type BargeInCheck,
  type UtteranceTiming,
  type VoiceState,
} from '@/hooks/use-voice-session';
import { isRealInterruption, pauseFor, sameWords } from '@/lib/voice/endpointing';
import { FillerGate } from '@/lib/voice/filler-gate';
import { CallSocket, callSocketUrl, socketFields } from '@/lib/voice/call-socket';
import { GUARDED_START } from '@/lib/voice/turn-gate';
import { NativePilot } from './native-pilot';
import { useLiveTranscript } from '@/hooks/use-live-transcript';
import { useWordReveal } from '@/hooks/use-word-reveal';
import { playTtsStream } from '@/lib/tts-stream';
import { decodePcm, speakWithBrowser, VoiceOut } from '@/app/demo/voice-out';
import { IconHandset, IconHangUp } from '@/app/demo/icons';
import { readCallEvents, type CallEvent, type TurnDetail } from '@/lib/playground-shared';
import type { AcceptanceReport, IsolationReport, SpeakerCheck } from '@/lib/demo-shared';
import { ModelMenu } from '@/components/ui/model-menu';
import {
  GEMINI_TTS,
  LIVE_STT,
  liveFinishMs as finishWaitMs,
  modelOptions,
  STT_MODELS,
  TTS_MODELS,
  useModelChoice,
  type SttChoice,
  type TtsChoice,
} from './model-picker';
import { ScenarioCard } from './scenario-card';
import { Badge, Button, Card, EmptyState, PageHeader, Spinner } from '@/components/ui/primitives';
import { Input, Select } from '@/components/ui/forms';
import { useToast } from '@/components/ui/overlays';
import {
  IconAlert,
  IconBook,
  IconCheckCircle,
  IconHeadset,
  IconMic,
  IconMicOff,
  IconPlus,
  IconRefresh,
  IconSend,
  IconSparkle,
  IconVolume,
  IconZap,
} from '@/components/icons';
import { TimeAgo } from '@/components/ui/time-ago';
import { useVoiceDebugEnabled, useVoiceDebugLog, VoiceDebugPanel } from '@/components/console/voice-debug-panel';

/* ── Web Speech typings (not in lib.dom for all targets) ─────── */

interface SpeechRecognitionAlternativeLike {
  transcript: string;
  confidence: number;
}
interface SpeechRecognitionResultLike {
  isFinal: boolean;
  0: SpeechRecognitionAlternativeLike;
  length: number;
}
interface SpeechRecognitionEventLike {
  resultIndex: number;
  results: { length: number; [i: number]: SpeechRecognitionResultLike };
}
interface SpeechRecognitionLike {
  lang: string;
  continuous: boolean;
  interimResults: boolean;
  maxAlternatives: number;
  start(): void;
  stop(): void;
  abort(): void;
  onresult: ((e: SpeechRecognitionEventLike) => void) | null;
  onerror: ((e: { error: string }) => void) | null;
  onend: (() => void) | null;
}

const SPEECH_LANG: Record<Locale, string> = { uz: 'uz-UZ', ru: 'ru-RU', en: 'en-GB' };
const LANG_NAME: Record<Locale, string> = { uz: 'Uzbek', ru: 'Russian', en: 'English' };

// Simple client-side unique id for transcript rows, so a reply's stored audio
// can be attached back to the exact message it belongs to.
let _seq = 0;
const nextId = () => `m${Date.now().toString(36)}_${(_seq++).toString(36)}`;

// The chat that was on screen for each agent, so a page refresh reopens it.
const chatKey = (agentId: string) => `callmind.playground.chat.${agentId}`;
function rememberChat(agentId: string, callId: string | null) {
  try {
    if (callId) localStorage.setItem(chatKey(agentId), callId);
    else localStorage.removeItem(chatKey(agentId));
  } catch {
    /* storage unavailable — the history still lives on the server */
  }
}
function rememberedChat(agentId: string): string | null {
  try {
    return localStorage.getItem(chatKey(agentId));
  } catch {
    return null;
  }
}

/* Streamed playback (chunks scheduled on the Web Audio clock) lives in @/lib/tts-stream,
   shared with the TTS page so a voice starts and sounds the same in both. */

/**
 * One voice turn's clock on the page (`performance.now()`): when the caller
 * really stopped talking, when the silence wait ended, and when the phrase
 * left for the server.
 */
interface TurnClock {
  speechEndedAt: number;
  decidedAt: number;
  sentAt: number;
  /** L3: the end-of-turn model at this phrase's pauses (scores 0–1), and whether it ended the phrase. */
  model?: { end: number; mid: number; mids: number; used: boolean };
}

/** The page's own lap times of a turn, kept with the turn on the server (app/turn_timings.py). */
const BROWSER_LAPS = [
  'tmEnd',
  'tmMid',
  'tmMids',
  'tmUsed',
  'silenceWaitMs',
  'endpointMs',
  'mouthToEarMs',
  'replyRecvMs',
  'fillerAtMs',
  'gapCount',
  'gapMs',
];

function saveLaps(
  callId: string,
  turnId: string,
  timings: Record<string, number>,
  socket?: CallSocket | null,
): Promise<unknown> {
  const laps = Object.fromEntries(BROWSER_LAPS.filter((k) => timings[k] != null).map((k) => [k, timings[k]]));
  if (socket?.open) return socket.timings(callId, turnId, laps);
  return fetch(callApi('/playground/timings'), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ callId, turnId, laps }),
  }).catch(() => undefined);
}

/**
 * `?legacy=1` on the Playground's address voices turns the way they were
 * before the latency work, to compare both on the same agent.
 */
/** Q7: how long a cut-in may wait for words before it counts as noise, and speech per character. */
const CONFIRM_INTERRUPT_MS = 1800;
const MS_PER_CHAR = 60;

/**
 * ?pauseDecide=1: a cut-in only pauses the agent until the live words show it was meant (Q7). Off by
 * default since 27 Nov 2026: the live words of a cut-in come late or are dropped as the phrase begins,
 * so "stop, stop" timed out as noise and the agent talked on. By default a cut-in stops it at once.
 */
/**
 * How the call learns whose voice is the caller's. `tap` (default): after the greeting the agent
 * waits for the caller to tap "speak" and talk; that phrase, if clean, locks their voice, and only
 * then does the mic take turns on its own (hands-free). `?firstTurn=auto`: hands-free from the start,
 * the first voice heard is only a candidate (backend/app/audio/speaker.py): no reliable target cue,
 * so whose voice it is cannot be guaranteed. Tap is the safe default for noisy rooms.
 */
function firstTurnMode(): 'tap' | 'hands_free' {
  return typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('firstTurn') === 'auto'
    ? 'hands_free'
    : 'tap';
}

function pauseThenDecide(): boolean {
  return typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('pauseDecide') === '1';
}

/**
 * L3, the end-of-turn model: it always scores the phrase at each early pause (what it would decide is
 * kept with the turn), but ends a phrase on its own only with ?turnModel=1 — on Uzbek it is not proven
 * yet. ?turnModelSure=0.85 sets how sure it must be (default 0.9).
 */
function turnModelInCharge(): boolean {
  return typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('turnModel') === '1';
}

function turnModelSure(): number {
  const raw = typeof window === 'undefined' ? null : new URLSearchParams(window.location.search).get('turnModelSure');
  const value = raw ? Number(raw) : NaN;
  return value > 0 && value <= 1 ? value : 0.9;
}

/** ?native=1 shows the L8 pilot: the same agent answered natively by Gemini Live. */
function nativePilotOn(): boolean {
  return typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('native') === '1';
}

/** ?ws=0 keeps the call on separate requests (L2 off, for comparing). */
function callSocketOn(): boolean {
  return typeof window === 'undefined' || new URLSearchParams(window.location.search).get('ws') !== '0';
}

/** ?smartPause=0 goes back to the fixed end-of-phrase wait (for comparing). */
function smartPause(): boolean {
  return typeof window === 'undefined' || new URLSearchParams(window.location.search).get('smartPause') !== '0';
}

function legacyVoice(): boolean {
  return typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('legacy') === '1';
}

/** A voice-call endpoint (`/playground/call`, `/playground/turn`…), served by the Python backend. */
function callApi(path: string): string {
  return `/api${path}`;
}

/** The hang-up body: JSON in a Blob, so `keepalive` and beacons say `application/json` (the edge refuses text/plain). */
function hangUpBody(callId: string): Blob {
  return new Blob([JSON.stringify({ callId })], { type: 'application/json' });
}

/** The caller's words while they speak, appearing one word at a time. */
function LiveWords({ text, t }: { text: string; t: Translate }) {
  const shown = useWordReveal(text);
  return <Bubble msg={{ id: 'live', role: 'caller', text: shown, interim: true }} t={t} />;
}

interface Msg {
  id: string;
  role: 'caller' | 'agent';
  text: string;
  reply?: PlaygroundReply;
  interim?: boolean;
  /** Spoken language of the reply. */
  lang?: Locale;
}


export function Playground({
  agent,
  agents,
  allVoices,
  elevenVoices,
  geminiVoices = [],
  locale,
  industry,
  engine,
  agentEngines,
  agentVoices = {},
  speech,
}: {
  agent: {
    id: string;
    name: string;
    greeting: string;
    voiceId: string;
    speakingRate: number;
    primaryLang: Locale;
    languages: Locale[];
    threshold: number;
    status: string;
  } | null;
  agents: Array<{ id: string; name: string; status: 'draft' | 'live' | 'paused' }>;
  allVoices: Array<{ id: string; name: string; group: 'builtin' | 'clone' | 'design' }>;
  elevenVoices: Array<{ id: string; name: string }>;
  /** Gemini's voices, for the Gemini TTS models. */
  geminiVoices?: Array<{ id: string; name: string }>;
  locale: UiLocale;
  industry: string;
  engine: string;
  /** The model each agent answers with, by agent id (its own choice or the account default). */
  agentEngines?: Record<string, string>;
  /** Agents set to an ElevenLabs model in the agent editor: their model and voice, by agent id. */
  agentVoices?: Record<string, { engine: string; voice: string }>;
  speech: { stt: Record<SttChoice, boolean>; tts: Record<TtsChoice, boolean>; streamUrl: string | null };
}) {
  const router = useRouter();
  const toast = useToast();
  const t = translator(locale);
  // Which STT/TTS engines the turns use — the model buttons by the voice and under the call button.
  const { sttEngine, setSttEngine, ttsEngine, setTtsEngine } = useModelChoice(speech.stt, speech.tts);
  const sttOn = speech.stt[sttEngine];
  const ttsOn = speech.tts[ttsEngine];
  // Whose voices speak: our own TTS (Laylo, Isomiddin, clones), the chosen
  // Speko model's voices (ElevenLabs' or Gemini's), or the BRB model's single voice.
  // 'eleven' covers every Speko model; the list itself follows the model.
  const voiceProvider: 'own' | 'eleven' | 'brb' =
    ttsEngine === 'default' ? 'own' : ttsEngine === 'brb' ? 'brb' : 'eleven';
  const modelVoices = GEMINI_TTS.has(ttsEngine) ? geminiVoices : elevenVoices;
  const langName = (l: Locale) => t(`play.lang.${l}`, LANG_NAME[l]);

  // Which agent the conversation is aimed at. The server resolves this exact
  // agent for every turn; the client's voice/language chrome stays with the
  // initially-loaded agent DTO (a known, minor cosmetic limitation).
  const [selectedAgentId, setSelectedAgentId] = useState<string>(agent?.id ?? '');
  // '' = speak with the selected agent's own voice; anything else overrides it
  // (built-in speakers plus the tenant's cloned/designed voices).
  const [voiceOverride, setVoiceOverride] = useState<string>('');
  // The voice list belongs to the model: switching to another model's voices
  // lands on that model's first voice.
  useEffect(() => {
    const ofModel = modelVoices.some((v) => v.id === voiceOverride);
    if (voiceProvider === 'eleven' && !ofModel) setVoiceOverride(modelVoices[0]?.id ?? '');
    if (voiceProvider !== 'eleven' && ofModel) setVoiceOverride('');
  }, [voiceProvider, voiceOverride, modelVoices]);
  // An agent set to an ElevenLabs model in the agent editor starts on that
  // model and voice; both can still be switched here. Agents on our own TTS
  // keep whatever model is picked. Declared after the effect above so its
  // voice is set last when both run in the same render.
  useEffect(() => {
    const own = agentVoices[selectedAgentId];
    if (!own || !speech.tts[own.engine as TtsChoice]) return;
    setTtsEngine(own.engine as TtsChoice);
    setVoiceOverride(own.voice);
    // Only when the agent changes; the setters are stable.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedAgentId]);
  const [callId, setCallId] = useState<string | null>(null);
  // Bumped each time a turn's lap times are saved: the recent-turns summary reloads.
  const [timingsTick, setTimingsTick] = useState(0);
  // What the end-of-phrase wait is read from (Q4): the live words so far and the agent's last line.
  const liveWordsRef = useRef('');
  const lastAskedRef = useRef('');
  // Talked over (Q7): the reply's audio so far (to know how much was heard), the interruption waiting
  // for words to confirm it, and what the voice session calls when the caller cuts in.
  const replyAudioRef = useRef<{ seq: number; startAt: number; endAt: number; chars: number; done: boolean } | null>(
    null,
  );
  const interruptRef = useRef<{ seq: number; heard: number; timer: ReturnType<typeof setTimeout> } | null>(null);
  const interruptHandlerRef = useRef<() => void>(() => {});
  const echoWarnedRef = useRef(false);
  // L3: the model's scores at this phrase's early pauses, the pause they belong to, and whether it ended it.
  const pauseScoresRef = useRef<number[]>([]);
  const pauseSeqRef = useRef(0);
  const modelEndedRef = useRef(false);
  // L2: the call's one WebSocket (null: the call goes over separate requests, as before).
  const socketRef = useRef<CallSocket | null>(null);
  const [callSocket, setCallSocket] = useState<CallSocket | null>(null);
  const [messages, setMessages] = useState<Msg[]>([]);
  // Saved conversations with the selected agent, most recent first.
  const [chats, setChats] = useState<PlaygroundChat[]>([]);
  const [openingChat, setOpeningChat] = useState<string | null>(null);
  const refreshChats = useCallback(async () => {
    if (!selectedAgentId) return;
    try {
      setChats(await listPlaygroundChatsAction(selectedAgentId));
    } catch {
      /* keep the list we have */
    }
  }, [selectedAgentId]);
  const [input, setInput] = useState('');
  /** The keyboard is opt-in: this page is for talking, not typing. */
  const [typing, setTyping] = useState(false);
  const [thinking, setThinking] = useState(false);
  const [listening, setListening] = useState(false);
  const [micBusy, setMicBusy] = useState(false);
  // Voice input is gated to languages with a working recogniser (Uzbek today).
  // Start on the agent's primary language only if it is available, else the
  // first available one, else Uzbek — never RU/EN, which are "available soon".
  const [speechLang, setSpeechLang] = useState<Locale>(
    agent?.primaryLang && voiceInputAvailable(agent.primaryLang)
      ? agent.primaryLang
      : agent?.languages?.find(voiceInputAvailable) ?? 'uz',
  );
  const [speechSupported, setSpeechSupported] = useState(false);
  // Read after mount, like `speechSupported`: the server cannot see the browser's
  // microphone, and checking during render made the first paint disagree.
  const [micAvailable, setMicAvailable] = useState(false);
  useEffect(() => setMicAvailable(micSupported()), []);
  const [ttsEnabled, setTtsEnabled] = useState(true);

  const recognitionRef = useRef<SpeechRecognitionLike | null>(null);
  const audioElRef = useRef<HTMLAudioElement | null>(null);
  const speechStartRef = useRef<number>(0);
  const scrollRef = useRef<HTMLDivElement>(null);
  const processingRef = useRef<number | null>(null);
  const processingSeqRef = useRef(0);
  const voiceRunRef = useRef(0);
  const ttsPlaybackRef = useRef(0);
  // Web Audio playback of the streamed reply. The scheduled sources are kept so
  // a barge-in can cut the voice mid-sentence instead of at the next boundary.
  const audioCtxRef = useRef<AudioContext | null>(null);
  const scheduledRef = useRef<AudioBufferSourceNode[]>([]);
  const streamAbortRef = useRef<AbortController | null>(null);

  const stopStream = useCallback(() => {
    for (const src of scheduledRef.current) {
      try {
        src.stop();
      } catch {
        /* already finished */
      }
    }
    scheduledRef.current = [];
    streamAbortRef.current?.abort();
    streamAbortRef.current = null;
  }, []);
  /* ── the voice call: the public /demo's architecture ───────────
     One button answers the call (the agent speaks first when it is the one
     calling), one mutes the mic, one hangs up. Each phrase is one streamed
     request to /api/playground/turn — what was heard, the reply as the model
     writes it, and its voice — played back to back on one Web Audio clock,
     with the phrase transcribed during the pause and the caller free to talk
     over the agent. */
  const outRef = useRef<VoiceOut | null>(null);
  /** The caller talked over the agent: this turn's live words may hold the agent's echo. */
  const bargedInRef = useRef(false);
  /** Bumped whenever the turn in flight stops mattering (barge-in, hang-up). */
  const callSeqRef = useRef(0);
  const callAbortRef = useRef<AbortController | null>(null);
  const callIdRef = useRef<string | null>(null);
  /** The server removes other people's voices from each phrase (voice isolation / speaker check):
   *  a streaming model's words come from the raw microphone, so the phrase goes as audio instead. */
  const [voiceFilter, setVoiceFilter] = useState<boolean | null>(null); // null: the call has not said yet
  const [callPhase, setCallPhaseState] = useState<'idle' | 'connecting' | 'live'>('idle');
  const callPhaseRef = useRef<'idle' | 'connecting' | 'live'>('idle');
  const setCallPhase = (next: 'idle' | 'connecting' | 'live') => {
    callPhaseRef.current = next;
    setCallPhaseState(next);
  };
  const [muted, setMuted] = useState(false);
  const callUtteranceRef = useRef<(recording: RecordingResult, timing?: UtteranceTiming) => Promise<void>>(
    async () => {},
  );
  const callPrefetchRef = useRef<(recording: RecordingResult) => void>(() => {});

  /** Stop the agent mid-word and forget the turn that was speaking. */
  const silenceAgent = () => {
    callSeqRef.current += 1;
    callAbortRef.current?.abort();
    callAbortRef.current = null;
    outRef.current?.stop();
    ttsPlaybackRef.current += 1;
    stopStream();
    window.speechSynthesis?.cancel();
    setThinking(false);
  };

  // Developer view of the turn gate (?voiceDebug=1): state, decisions and why.
  const voiceDebugOn = useVoiceDebugEnabled();
  const voiceDebugLog = useVoiceDebugLog(voiceDebugOn);
  /** Set below, once the live transcript exists: drops room words heard between turns. */
  const liveQuietResetRef = useRef<() => void>(() => {});
  const [speakerCheck, setSpeakerCheck] = useState<SpeakerCheck | null>(null);
  /** The server's voice isolation in this call (null: no call yet) and what it did on the last phrase. */
  const [isolationOn, setIsolationOn] = useState<boolean | null>(null);
  const [isolation, setIsolation] = useState<IsolationReport | null>(null);
  /** The server's acceptance decision on the last phrase (accept / reject / uncertain, and why). */
  const [acceptance, setAcceptance] = useState<AcceptanceReport | null>(null);
  /** The server learned this call's caller (it forgets them at hang-up): interruptions can be checked. */
  const [voiceprintReady, setVoiceprintReady] = useState(false);
  /** Tap-to-speak mode: the caller's voice is locked (from a clean tapped phrase): hands-free from now on. */
  const firstTurn = useMemo(() => firstTurnMode(), []);
  const [speakerLocked, setSpeakerLocked] = useState(false);
  /** The caller asked to re-learn their voice: their next tapped phrase enrolls again. */
  const [relearn, setRelearn] = useState(false);
  const relearnRef = useRef(false);
  relearnRef.current = relearn;
  const speakerLockedRef = useRef(false);
  speakerLockedRef.current = speakerLocked;
  /** The phrase being sent was tapped by the caller (set from the recording before the request). */
  const tappedRef = useRef(false);
  /** One piece of the phrase being spoken, to the server that isolates it as it comes (204: taken). */
  const postPhrasePiece = async (seq: number, offset: number, pcm: Blob): Promise<boolean> => {
    const id = callIdRef.current;
    if (!id) return false;
    const form = new FormData();
    form.append('callId', id);
    form.append('seq', String(seq));
    form.append('offset', String(offset));
    form.append('audio', pcm, 'piece.pcm');
    const res = await fetch(callApi('/playground/listen'), { method: 'POST', body: form }).catch(() => null);
    return res?.status === 204;
  };
  const verifyInterruption = async (wav: Blob): Promise<BargeInCheck> => {
    const form = new FormData();
    form.append('audio', wav, 'interruption.wav');
    form.append('callId', callIdRef.current ?? '');
    const res = await fetch(callApi('/playground/verify'), { method: 'POST', body: form });
    if (!res.ok) return { verdict: 'unknown', reason: `http_${res.status}` };
    const body = (await res.json().catch(() => ({}))) as Partial<BargeInCheck>;
    const verdict = body.verdict === 'other' || body.verdict === 'caller' ? body.verdict : 'unknown';
    return { verdict, reason: body.reason, score: body.score ?? null };
  };

  const {
    voiceState,
    level: voiceLevel,
    error: voiceError,
    isSessionActive,
    startSession,
    stopSession,
    setAiSpeaking,
    resumeListening,
    failAndResume,
    sessionIsActive,
    setMuted: setMicMuted,
    getPhase: getVoicePhase,
    getTurnId: getVoiceTurnId,
    getSpeakerReference,
    getVadSnapshot,
    endPhraseNow,
    settleSpeakerLevel,
    startManualTurn,
    endManualTurn,
  } = useVoiceSession({
    onUtterance: (recording, _turn, timing) => callUtteranceRef.current(recording, timing),
    onSpeculate: (recording) => callPrefetchRef.current(recording),
    onBargeIn: () => {
      // Words the live stream caught during the agent's turn may be its own echo: this turn is
      // transcribed from the recording instead.
      bargedInRef.current = true;
      interruptHandlerRef.current();
    },
    // Once the server knows the caller's voice (speaker check), an interruption is checked
    // against it before the agent stops: a colleague talking over the agent only turns it down.
    verifyBargeIn: voiceprintReady ? verifyInterruption : undefined,
    onBargeInPending: (pending) => outRef.current?.duck(pending),
    // The server checks each phrase's voice (voice filter on, a voiceprint learned): a quiet caller is
    // then sent to that check instead of being dropped for being quiet (backend/app/audio/acceptance.py).
    serverChecksVoice: voiceprintReady && voiceFilter === true,
    // ... and the caller's level is learned only from phrases the server took as theirs.
    levelAwaitsServer: true,
    // Tap-to-speak mode: until the caller's voice is locked, only their tap starts a turn.
    handsFree: firstTurn === 'hands_free' || speakerLocked,
    onError: (message) => toast.error(t('play.toast.micTitle', 'Microphone problem'), message),
    // The agent's own voice in the mic is not the caller talking (echo guard).
    getPlaybackLevel: () => outRef.current?.rms() ?? 0,
    onListeningQuiet: () => liveQuietResetRef.current(),
    onDebug: voiceDebugLog.onDebug,
    // Room talk must not interrupt the greeting or pass for the caller's first phrase.
    gate: GUARDED_START,
    // With voice isolation on, each phrase is isolated on the server while it is spoken.
    streamPhrases: isolationOn === true,
    postPhrasePiece: postPhrasePiece,
    // How long a pause ends the phrase, from the live words so far and the agent's last line (Q4).
    silenceTimeoutMs: () =>
      smartPause() ? pauseFor(liveWordsRef.current, lastAskedRef.current).ms : SILENCE_TIMEOUT_MS,
    // Q10: echo cancellation is a request; without it the agent hears itself and cuts itself off.
    onMicReady: (settings) => {
      if (settings.echoCancellation === false && !echoWarnedRef.current) {
        echoWarnedRef.current = true;
        toast.error(
          t('play.toast.noEchoTitle', 'Echo cancellation is off'),
          t('play.toast.noEchoBody', 'This browser or microphone did not turn it on: use headphones, or the agent may hear itself.'),
        );
      }
    },
  });

  // With the local streaming model picked, words appear while the caller is
  // still speaking; the turn itself still uses the finished utterance.
  // Muting closes this stream too: it opens its own microphone, so a muted
  // caller would otherwise still be transcribed, and those words would be sent
  // with the next phrase.
  const live = useLiveTranscript({
    url: speech.streamUrl,
    engine: sttEngine,
    language: speechLang,
    active: LIVE_STT.has(sttEngine) && speech.stt[sttEngine] && isSessionActive && !muted && voiceFilter === false,
    agentId: selectedAgentId,
    socket: callSocket,
  });
  liveWordsRef.current = live.connected ? live.text : '';
  /** The caller's tapped phrase is being recorded (the button reads "Done"). */
  const [tapping, setTapping] = useState(false);
  useEffect(() => {
    if (voiceState !== 'user_speaking') setTapping(false);
  }, [voiceState]);
  /** AWAITING_FIRST_USER: tap-to-speak mode and the caller's voice not locked yet. */
  const awaitingFirst = firstTurn === 'tap' && !speakerLocked;

  /* ── talked over (Q7) ───────────────────────────────────────────── */

  /** The share of the current reply's audio the caller has heard so far (0–1). */
  const heardShare = (now: number): number => {
    const audio = replyAudioRef.current;
    if (!audio || audio.seq !== callSeqRef.current) return 0;
    const played = now - audio.startAt;
    if (played <= 0) return 0;
    const received = Math.max(0, audio.endAt - audio.startAt);
    // Until the reply is complete, its length is estimated from its text (as the phone line does).
    const total = audio.done ? received : Math.max(received, audio.chars * MS_PER_CHAR);
    return total > 0 ? Math.min(1, played / total) : 0;
  };
  /** A real interruption: the voice and the model stop together, and only what was heard is kept. */
  const confirmInterruption = () => {
    const pending = interruptRef.current;
    interruptRef.current = null;
    if (pending) clearTimeout(pending.timer);
    const heard = pending ? pending.heard : heardShare(performance.now());
    const id = callIdRef.current;
    silenceAgent();
    void outRef.current?.resume();
    const share = Math.round(heard * 1000) / 1000;
    if (id && socketRef.current?.open) void socketRef.current.cut(id, share);
    else if (id) {
      void fetch(callApi('/playground/cut'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ callId: id, heard: share }),
      }).catch(() => {});
    }
  };
  /** No words came (the wind, a car, a cough) or only "ha": the agent goes on from where it paused. */
  const resumeAfterNoise = () => {
    const pending = interruptRef.current;
    if (!pending) return;
    clearTimeout(pending.timer);
    interruptRef.current = null;
    bargedInRef.current = false;
    if (pending.seq !== callSeqRef.current) return; // the reply was replaced meanwhile
    setAiSpeaking();
    void outRef.current?.resume();
  };
  // A cut-in stops the agent at once. With ?pauseDecide=1 and live words, its voice pauses instead
  // and the words decide within CONFIRM_INTERRUPT_MS.
  interruptHandlerRef.current = () => {
    const out = outRef.current;
    if (!out || !pauseThenDecide() || !(LIVE_STT.has(sttEngine) && live.connected) || interruptRef.current) {
      confirmInterruption();
      return;
    }
    const heard = heardShare(performance.now());
    void out.ctx.suspend();
    interruptRef.current = {
      seq: callSeqRef.current,
      heard,
      timer: setTimeout(resumeAfterNoise, CONFIRM_INTERRUPT_MS),
    };
  };
  useEffect(() => {
    if (interruptRef.current && isRealInterruption(live.text)) confirmInterruption();
    // eslint-disable-next-line react-hooks/exhaustive-deps -- runs on new live words only
  }, [live.text]);
  lastAskedRef.current = messages.findLast((m) => m.role === 'agent')?.text ?? '';
  // The agent's own voice is not the caller's words; drop it between turns — when the agent
  // starts, and again when it has finished (its echo may have been streamed meanwhile). When the
  // caller starts a phrase, words heard before it that no turn took up (the end of a sentence said
  // over the agent, too late to interrupt it) are not the phrase's either.
  useEffect(() => {
    if (voiceState === 'ai_speaking' || voiceState === 'listening') live.reset();
    else if (voiceState === 'user_speaking') live.begin();
  }, [voiceState, live.reset, live.begin]);
  // Listening with nobody speaking to the agent: whatever the streaming model picked up from the
  // room since the last reset is not the caller's next phrase. (It used to be sent along with it.)
  liveQuietResetRef.current = () => {
    if (LIVE_STT.has(sttEngine) && live.connected) live.reset();
  };

  useEffect(() => {
    const w = window as unknown as {
      SpeechRecognition?: new () => SpeechRecognitionLike;
      webkitSpeechRecognition?: new () => SpeechRecognitionLike;
    };
    setSpeechSupported(Boolean(w.SpeechRecognition || w.webkitSpeechRecognition));
  }, []);

  useEffect(() => {
    scrollRef.current?.scrollTo({ top: scrollRef.current.scrollHeight, behavior: 'smooth' });
  }, [messages, thinking]);

  useEffect(
    () => () => {
      stopStream();
      recognitionRef.current?.abort();
      window.speechSynthesis?.cancel();
      const audio = audioElRef.current;
      if (audio) {
        audio.pause();
        audio.removeAttribute('src');
        audio.load();
      }
    },
    [],
  );

  /* ── speech synthesis ───────────────────────────────────────── */

  // Browser voice (used for RU/EN, and as a fallback when the internal TTS is
  // unavailable). `force` lets an explicit replay play even when auto-voice is off.
  const speak = useCallback(
    (text: string, lang: Locale, force = false) =>
      new Promise<void>((resolve) => {
        if ((!force && !ttsEnabled) || typeof window === 'undefined' || !window.speechSynthesis) {
          resolve();
          return;
        }
        window.speechSynthesis.cancel();
        const u = new SpeechSynthesisUtterance(text);
        u.lang = SPEECH_LANG[lang] ?? 'ru-RU';
        u.rate = agent?.speakingRate ?? 1;
        u.onend = () => resolve();
        u.onerror = () => resolve();
        // Prefer a voice that actually matches the language rather than the default.
        const voices = window.speechSynthesis.getVoices();
        const match =
          voices.find((v) => v.lang.toLowerCase().startsWith(u.lang.slice(0, 2))) ??
          voices.find((v) => v.lang.toLowerCase().startsWith('ru'));
        if (match) u.voice = match;
        window.speechSynthesis.speak(u);
      }),
    [ttsEnabled, agent?.speakingRate],
  );

  // The picked voice model failed and the browser's own voice read the reply:
  // said once, not on every reply, until a model voice plays again.
  const voiceWarnedRef = useRef(false);
  const warnBrowserVoice = useCallback(() => {
    if (voiceWarnedRef.current) return;
    voiceWarnedRef.current = true;
    toast.toast({
      tone: 'error',
      title: t('play.toast.voiceFallbackTitle', 'Voice model did not answer'),
      description:
        ttsEngine === 'brb'
          ? t(
              'play.toast.voiceFallbackBrb',
              'BRB TTS could not be reached, so the browser read the reply in its own voice. BRB works only through the BRB VPN.',
            )
          : t(
              'play.toast.voiceFallbackBody',
              'The voice model did not answer, so the browser read the reply in its own voice.',
            ),
    });
  }, [toast, t, ttsEngine]);
  useEffect(() => {
    voiceWarnedRef.current = false;
  }, [ttsEngine]);

  /**
   * Speak `text` from the streaming TTS endpoint.
   *
   * One request: the server splits the reply into sentences and streams each as
   * it renders, so speech starts after the first sentence rather than after the
   * last. Chunks are queued on the audio clock, each starting exactly where the
   * previous ended, so the seams are inaudible.
   *
   * `stale()` is polled throughout — it reports a barge-in or a superseded
   * playback generation, and stopping on it is what lets the caller cut the
   * agent off mid-sentence. Resolves false if the stream was unusable, so the
   * caller can fall back to the browser voice.
   */
  const speakStream = useCallback(
    async (
      msgId: string,
      text: string,
      lang: Locale,
      stale: () => boolean,
      onFirstAudio: () => void,
    ): Promise<boolean> => {
      const ctx = (audioCtxRef.current ??= new AudioContext());
      // Autoplay policy keeps the context suspended until a user gesture; by the
      // time a reply exists the caller has clicked or spoken, so this succeeds.
      if (ctx.state === 'suspended') await ctx.resume().catch(() => {});

      const controller = new AbortController();
      streamAbortRef.current = controller;
      scheduledRef.current = [];

      const played = await playTtsStream(
        ctx,
        { text, voice: voiceOverride || agent?.voiceId, language: lang, engine: ttsEngine },
        {
          signal: controller.signal,
          stale,
          onFirstAudio,
          onSource: (source) => scheduledRef.current.push(source),
        },
      );
      if (!played) return false; // aborted, offline or no audio: fall back to the browser voice
      const { playhead } = played;

      // Wait out the scheduled audio, polling often enough that a barge-in stops
      // the voice mid-sentence rather than at the next chunk boundary.
      while (ctx.currentTime < playhead) {
        if (stale()) {
          stopStream();
          break;
        }
        await new Promise((r) => setTimeout(r, 60));
      }
      scheduledRef.current = [];
      streamAbortRef.current = null;
      return true;
    },
    [agent?.voiceId, voiceOverride, ttsEngine, stopStream],
  );

  // Generate a reply's audio and play it. For Uzbek this is a single streamed
  // request that starts speaking as soon as the first sentence renders; other
  // languages fall back to the browser synthesiser.
  const speakReply = useCallback(
    async (msgId: string, text: string, lang: Locale, continueSession = false) => {
      const playbackId = continueSession ? ++ttsPlaybackRef.current : 0;
      if (!ttsEnabled || !text.trim()) {
        if (continueSession) resumeListening();
        return;
      }
      // The internal and BRB voices are Uzbek-only; ElevenLabs speaks every language.
      if (ttsOn && (lang === 'uz' || (ttsEngine !== 'default' && ttsEngine !== 'brb'))) {
        // Stale once this playback has been superseded (barge-in, new call) or
        // the session has ended under us.
        const stale = () =>
          continueSession && (ttsPlaybackRef.current !== playbackId || !sessionIsActive());
        const spoke = await speakStream(msgId, text, lang, stale, () => {
          if (continueSession && !stale()) setAiSpeaking();
        });
        if (spoke) {
          voiceWarnedRef.current = false;
          if (continueSession && ttsPlaybackRef.current === playbackId) resumeListening();
          return;
        }
        // Stopped on purpose (talked over, new call) is not a failure.
        if (!stale()) warnBrowserVoice();
      }
      if (continueSession) {
        if (!sessionIsActive()) return;
        setAiSpeaking();
      }
      await speak(text, lang);
      if (continueSession && ttsPlaybackRef.current === playbackId) resumeListening();
    },
    [ttsEnabled, ttsOn, ttsEngine, speakStream, speak, resumeListening, sessionIsActive, setAiSpeaking, warnBrowserVoice],
  );

  /* ── the turn ───────────────────────────────────────────────── */

  // The existing agent/RAG turn remains unchanged; `fromVoice` only controls
  // whether playback returns the active hands-free session to listening.
  const send = useCallback(
    async (text: string, sttMs = 0, fromVoice = false, voiceRun = 0) => {
      const utterance = text.trim();
      if (!utterance || processingRef.current !== null) return;
      const requestId = ++processingSeqRef.current;
      processingRef.current = requestId;
      setMessages((m) => [
        ...m.filter((x) => !x.interim),
        { id: nextId(), role: 'caller', text: utterance },
      ]);
      setInput('');
      setThinking(true);

      let res: PlaygroundReply;
      let obsolete = false;
      try {
        res = await playgroundTurnAction({
          callId,
          utterance,
          sttMs,
          agentId: selectedAgentId || undefined,
        });
      } catch (cause) {
        if (processingRef.current !== requestId) return;
        const message = cause instanceof Error ? cause.message : t('play.toast.answerFailTitle', 'Could not answer');
        toast.error(t('play.toast.answerFailTitle', 'Could not answer'), message);
        if (fromVoice) failAndResume(message, false);
        return;
      } finally {
        obsolete = processingRef.current !== requestId;
        if (!obsolete) {
          processingRef.current = null;
          setThinking(false);
        }
      }

      if (obsolete || (fromVoice && (voiceRunRef.current !== voiceRun || !sessionIsActive()))) return;

      if (!res.ok) {
        toast.error(t('play.toast.answerFailTitle', 'Could not answer'), res.message);
        if (fromVoice) failAndResume(res.message ?? t('play.toast.answerFailTitle', 'Could not answer'), false);
        return;
      }
      setCallId(res.callId ?? null);
      if (res.callId) rememberChat(selectedAgentId, res.callId);
      void refreshChats();
      const replyLang = (res.language as Locale) ?? speechLang;
      const msgId = nextId();
      setMessages((m) => [...m, { id: msgId, role: 'agent', text: res.reply ?? '', reply: res, lang: replyLang }]);
      await speakReply(msgId, res.reply ?? '', replyLang, fromVoice);
      if (res.escalate) {
        toast.toast({
          tone: 'info',
          title: t('play.toast.handedTitle', 'Handed to an operator'),
          description: t('play.toast.handedBody', 'It is now waiting in the operator inbox with a summary.'),
        });
      }
    },
    [callId, failAndResume, refreshChats, selectedAgentId, sessionIsActive, speakReply, speechLang, toast, t],
  );

  /* ── speech recognition ─────────────────────────────────────── */

  const startListening = useCallback(() => {
    const w = window as unknown as {
      SpeechRecognition?: new () => SpeechRecognitionLike;
      webkitSpeechRecognition?: new () => SpeechRecognitionLike;
    };
    const Ctor = w.SpeechRecognition || w.webkitSpeechRecognition;
    if (!Ctor) {
      toast.error(
        t('play.toast.speechUnavailTitle', 'Speech input unavailable'),
        t('play.toast.speechUnavailBody', 'Chrome or Edge is needed for in-browser recognition.'),
      );
      return;
    }
    const rec = new Ctor();
    rec.lang = SPEECH_LANG[speechLang];
    rec.continuous = false;
    rec.interimResults = true;
    rec.maxAlternatives = 1;
    speechStartRef.current = performance.now();

    rec.onresult = (e) => {
      let interim = '';
      let final = '';
      for (let i = e.resultIndex; i < e.results.length; i++) {
        const r = e.results[i];
        if (r.isFinal) final += r[0].transcript;
        else interim += r[0].transcript;
      }
      if (interim) {
        setMessages((m) => [
          ...m.filter((x) => !x.interim),
          { id: nextId(), role: 'caller', text: interim, interim: true },
        ]);
      }
      if (final) {
        const sttMs = performance.now() - speechStartRef.current;
        void send(final, sttMs);
      }
    };
    rec.onerror = (e) => {
      setListening(false);
      if (e.error !== 'aborted' && e.error !== 'no-speech') {
        toast.error(t('play.toast.micTitle', 'Microphone problem'), e.error);
      }
      setMessages((m) => m.filter((x) => !x.interim));
    };
    rec.onend = () => {
      setListening(false);
      setMessages((m) => m.filter((x) => !x.interim));
    };

    recognitionRef.current = rec;
    rec.start();
    setListening(true);
  }, [speechLang, send, toast, t]);

  const stopListening = useCallback(() => {
    recognitionRef.current?.stop();
    setListening(false);
  }, []);

  /* ── the voice call (see the note at `outRef`) ─────────────────── */

  /** The fields every call request carries: who, which language, which engines and voice. */
  const callForm = (wav: Blob, streamedText = '', phrase?: { seq: number; samples: number }) => {
    const form = new FormData();
    // The phrase as streamed while spoken: the server has already isolated it.
    if (phrase) {
      form.append('phraseSeq', String(phrase.seq));
      form.append('phraseSamples', String(phrase.samples));
    }
    // A streaming model already has the words: send them. The audio always goes too, so a server
    // that removes other people's voices (voice isolation, speaker check) can use it instead.
    if (streamedText) form.append('text', streamedText);
    form.append('audio', wav, 'speech.wav');
    form.append('callId', callIdRef.current ?? '');
    form.append('lang', speechLang);
    form.append('sttEngine', sttEngine);
    form.append('ttsEngine', ttsEngine);
    form.append('voice', voiceOverride || agent?.voiceId || '');
    if (legacyVoice()) form.append('legacy', '1');
    // How the server may learn the caller's voice from this phrase (backend/app/audio/acceptance.py).
    form.append('firstTurn', firstTurn);
    if (tappedRef.current) {
      form.append('deliberate', '1');
      if (!speakerLockedRef.current || relearnRef.current) form.append('enroll', '1');
    }
    return form;
  };

  /**
   * Play one streamed response: register the call, show what was heard, add the
   * reply and voice it as it arrives, fill the side panels, then hand the line
   * back to the caller.
   */
  const exchange = async (
    res: Response | AsyncIterable<CallEvent>,
    seq: number,
    userMsgId?: string,
    clock?: TurnClock,
  ) => {
    const out = outRef.current!;
    // Measured on this page: when the filler and the reply's first audio
    // actually start playing, and any gaps between the reply's audio pieces.
    let fillerPlayAt = 0;
    // The "one moment" line is held and plays only if the answer's voice is late (Q6).
    let heldFiller: { pcm: string; rate?: number; bytes?: Uint8Array } | null = null;
    const filler = new FillerGate(() => {
      if (!heldFiller || seq !== callSeqRef.current) return;
      const nowPage = performance.now();
      const nowAudio = out.now;
      const span = out.enqueue(heldFiller.bytes ?? decodePcm(heldFiller.pcm), heldFiller.rate);
      if (span) fillerPlayAt ||= nowPage + (span.start - nowAudio) * 1000;
    });
    let replyPlayAt = 0;
    let replyRecvAt = 0;
    let lastEnd = 0;
    let gapCount = 0;
    let gapMs = 0;
    let serverMs: Record<string, number> | undefined;
    let turnId: string | null = null;
    let replyDone = false;
    let agentMsgId = '';
    let replyText = '';
    let replyLang: Locale = speechLang;
    let voiced = false;
    let dropped = false;
    let detail: TurnDetail | null = null;
    let heardBack = false;
    // Superseded (the caller spoke again, or hung up) before the STT answered:
    // the phrase's "…" placeholder would never fill in, so it goes.
    const dropPlaceholder = () => {
      if (userMsgId && !heardBack) setMessages((m) => m.filter((x) => x.id !== userMsgId));
    };

    try {
      for await (const event of res instanceof Response ? readCallEvents(res) : res) {
        if (seq !== callSeqRef.current) return dropPlaceholder();
        if (event.t === 'call') {
          callIdRef.current = event.callId;
          setCallId(event.callId);
          setVoiceFilter(event.voiceFilter === true);
          setIsolationOn(event.voiceIsolation === true);
          rememberChat(selectedAgentId, event.callId);
        } else if (event.t === 'heard' && userMsgId) {
          heardBack = true;
          setSpeakerCheck(event.speaker ?? null);
          setIsolation(event.isolation ?? null);
          setAcceptance(event.acceptance ?? null);
          // The browser learns the caller's level only from phrases the server took as theirs.
          const decided = event.acceptance;
          settleSpeakerLevel(
            !decided
              ? 'commit'
              : decided.reason === 'caller_reassigned' || decided.reason === 'enrolled_deliberate'
                ? 'restart'
                : decided.action === 'keep' && decided.learns !== false
                  ? 'commit'
                  : 'discard',
          );
          if (event.speaker?.status === 'enrolled' || event.speaker?.status === 'checked') setVoiceprintReady(true);
          // Tap to speak: the server locked the caller's voice, or says why it could not.
          if (event.speaker?.reference === 'locked') {
            if (!speakerLockedRef.current || relearnRef.current) {
              voiceDebugLog.onDebug?.({
                at: performance.now(),
                phase: getVoicePhase(),
                turnId: getVoiceTurnId(),
                kind: 'enrollment',
                stage: 'confirmed',
                note: `voice locked · ${event.speaker.note ?? ''} · hands-free on`,
              });
            }
            setSpeakerLocked(true);
            setRelearn(false);
          } else if (decided?.reason === 'enrollment_failed') {
            const why = event.speaker?.note ?? 'unknown';
            voiceDebugLog.onDebug?.({
              at: performance.now(),
              phase: getVoicePhase(),
              turnId: getVoiceTurnId(),
              kind: 'enrollment',
              stage: 'rejected',
              reason: why,
              note: 'not learned: tap and speak again',
            });
            toast.error(
              t('play.enroll.failTitle', 'Your voice was not learned'),
              why === 'too_short'
                ? t('play.enroll.tooShort', 'Tap and speak for a few seconds.')
                : t('play.enroll.notClean', 'Another voice was mixed in. Tap and speak again, ideally with less noise around.'),
            );
          }
          if (decided) {
            voiceDebugLog.onDebug?.({
              at: performance.now(),
              phase: getVoicePhase(),
              turnId: getVoiceTurnId(),
              kind: 'decision',
              stage: decided.action === 'drop' ? 'rejected' : 'confirmed',
              reason: decided.reason,
              note: `${decided.decision}${decided.learns === false ? ' · learns nothing' : ''}`,
            });
          }
          live.reset();
          const heard = event.text.trim();
          setMessages((m) =>
            heard
              ? m.map((x) => (x.id === userMsgId ? { ...x, text: heard, interim: false } : x))
              : m.filter((x) => x.id !== userMsgId),
          );
        } else if (event.t === 'reply') {
          replyText = event.text;
          replyLang = event.lang;
          agentMsgId = nextId();
          const id = agentMsgId;
          setMessages((m) => [...m, { id, role: 'agent', text: event.text, lang: event.lang }]);
        } else if ((event.t === 'more' || event.t === 'final') && agentMsgId) {
          // The reply grows a sentence at a time as the model writes it.
          replyText = event.text;
          if (event.t === 'final') {
            serverMs = event.ms;
            turnId = event.turn ?? null;
            replyDone = true;
          }
          const audio = replyAudioRef.current;
          if (audio && audio.seq === seq) {
            audio.chars = event.text.length;
            audio.done = replyDone;
          }
          const id = agentMsgId;
          setMessages((m) => m.map((x) => (x.id === id ? { ...x, text: event.text } : x)));
        } else if (event.t === 'filler' && ttsEnabled) {
          // Held until `afterMs` past the moment the turn left; the answer's voice cancels it.
          heldFiller = event;
          filler.offer((clock?.sentAt ?? performance.now()) + (event.afterMs ?? 1200) - performance.now());
        } else if (event.t === 'audio' && ttsEnabled) {
          filler.answer();
          const nowPage = performance.now();
          const nowAudio = out.now;
          const span = out.enqueue(event.bytes ?? decodePcm(event.pcm), event.rate);
          if (span) {
            const playAt = nowPage + (span.start - nowAudio) * 1000;
            if (!replyPlayAt) {
              replyPlayAt = playAt;
              replyRecvAt = nowPage;
            } else if (span.start - lastEnd > 0.015) {
              // The voice ran dry and restarted: an audible gap.
              gapCount += 1;
              gapMs += (span.start - lastEnd) * 1000;
            }
            lastEnd = span.end;
            replyAudioRef.current = {
              seq,
              startAt: replyPlayAt,
              endAt: nowPage + (span.end - nowAudio) * 1000,
              chars: replyText.length,
              done: replyDone,
            };
          }
          if (span && !voiced) {
            voiced = true;
            voiceWarnedRef.current = false;
            setThinking(false);
            setAiSpeaking();
          }
        } else if (event.t === 'detail') {
          detail = event.detail;
        } else if (event.t === 'error') {
          if (event.code === 'stt') {
            toast.error(
              t('play.toast.transcribeFailTitle', 'Transcription failed'),
              t('play.toast.transcribeFailBody', 'The STT service returned an error.'),
            );
            dropPlaceholder();
            heardBack = true; // handled: no second "line dropped" message
            break;
          }
          throw new Error(event.code);
        }
      }
    } catch {
      if (seq !== callSeqRef.current) return dropPlaceholder(); // stopped on purpose
      dropped = true; // the line dropped mid-reply: what arrived still plays out
    }
    filler.answer(); // the turn is over: a filler still waiting is not needed any more
    if (seq !== callSeqRef.current) return dropPlaceholder();
    callAbortRef.current = null;
    setThinking(false);

    if (detail && agentMsgId) {
      const id = agentMsgId;
      const timings: Record<string, number> = { ...detail.timings };
      if (serverMs) {
        // Server marks, in ms from when the server read the phrase.
        for (const [key, value] of Object.entries(serverMs)) timings[`srv_${key}`] = value;
      }
      if (clock && replyPlayAt) {
        timings.mouthToEarMs = replyPlayAt - clock.speechEndedAt;
        timings.silenceWaitMs = clock.decidedAt - clock.speechEndedAt;
        timings.endpointMs = clock.sentAt - clock.speechEndedAt;
        if (fillerPlayAt) timings.fillerAtMs = fillerPlayAt - clock.speechEndedAt;
        timings.gapCount = gapCount;
        timings.gapMs = gapMs;
        timings.replyRecvMs = replyRecvAt - clock.speechEndedAt;
      }
      if (clock?.model) {
        timings.tmEnd = Math.round(clock.model.end * 1000);
        timings.tmMid = Math.round(clock.model.mid * 1000);
        timings.tmMids = clock.model.mids;
        timings.tmUsed = clock.model.used ? 1 : 0;
      }
      const reply: PlaygroundReply = {
        ok: true,
        callId: callIdRef.current ?? undefined,
        reply: replyText,
        ...detail,
        timings,
      };
      setMessages((m) => m.map((x) => (x.id === id ? { ...x, reply } : x)));
      if (clock && replyPlayAt && turnId && callIdRef.current) {
        void saveLaps(callIdRef.current, turnId, timings, socketRef.current).then(() => setTimingsTick((n) => n + 1));
      }
    }
    if (dropped) toast.error(t('play.toast.answerFailTitle', 'Could not answer'), t('play.callDropped', 'The line dropped.'));

    if (agentMsgId && ttsEnabled) {
      if (!voiced) {
        // No voice could be rendered: the browser reads the line rather than go silent.
        // A dropped line already has its own message; it is not the voice model's fault.
        if (ttsOn && !dropped) warnBrowserVoice();
        // The browser's speech bypasses echo cancellation: it must not interrupt itself.
        setAiSpeaking({ bargeIn: false });
        await speakWithBrowser(replyText, replyLang, () => seq !== callSeqRef.current);
      } else {
        while (out.remaining > 0.02 && seq === callSeqRef.current) await new Promise((r) => setTimeout(r, 40));
      }
    }
    if (seq !== callSeqRef.current) return;
    if (callPhaseRef.current === 'live') resumeListening();
  };

  /** Zipformer is streaming the call: the words exist as they are spoken. */
  const streamingStt = () => LIVE_STT.has(sttEngine) && live.connected && voiceFilter === false;
  /** How long to wait for a streaming model's last words once the phrase ends. */
  const liveFinishMs = finishWaitMs(sttEngine);

  /**
   * The caller paused (0.35 s): send the phrase ahead, so the server transcribes it and starts the
   * answer while the pause lasts. With live words, those words, settled by the model, are the phrase.
   * The turn uses that answer only when its own input is exactly the same (app/engine/early.py).
   */
  callPrefetchRef.current = ({ wav, durationSec, rms, phrase, manual }) => {
    tappedRef.current = !!manual;
    if (callPhaseRef.current !== 'live' || !callIdRef.current) return;
    const ahead = (body: FormData) => {
      const sock = socketRef.current;
      if (sock?.open) void socketFields(body).then(({ fields, audio }) => sock.prefetch(fields, audio));
      else void fetch(callApi('/playground/turn?prefetch=1'), { method: 'POST', body }).catch(() => {});
    };
    // After a barge-in the turn goes by the recording, not the live words: that is what goes ahead.
    if (streamingStt() && !bargedInRef.current) {
      // The words already on screen go ahead at once (Q5): the answer starts now, not after the model
      // settles them. The server uses it when the settled words are the same words; only if they are
      // not does the settled phrase go ahead in its place.
      // L3: the end-of-turn model first (quick, no recogniser), then the flush that settles the words.
      const pause = ++pauseSeqRef.current;
      void live.endpoint().then((end) => {
        if (!end || pause !== pauseSeqRef.current || callPhaseRef.current !== 'live') return;
        pauseScoresRef.current.push(end.prob);
        if (turnModelInCharge() && end.prob >= turnModelSure() && endPhraseNow()) modelEndedRef.current = true;
      });
      const onScreen = live.text.trim();
      if (onScreen) ahead(callForm(wav, onScreen));
      void live.flush().then((text) => {
        if (!text || callPhaseRef.current !== 'live' || !callIdRef.current) return;
        if (sameWords(text) !== sameWords(onScreen)) ahead(callForm(wav, text));
      });
      return;
    }
    if (durationSec < 0.3 || rms < 0.0015 || wav.size <= 44) return;
    ahead(callForm(wav, '', phrase));
  };

  callUtteranceRef.current = async ({ wav, durationSec, rms, phrase, manual }, timing) => {
    const decidedAt = performance.now(); // the silence wait has just ended: the phrase is over
    tappedRef.current = !!manual;
    if (interruptRef.current) {
      // They stopped before their words decided it (Q7): real words cut the agent off; none, or only
      // "ha"/"mhm", and this was noise or listening — the agent's voice carries on.
      if (isRealInterruption(live.text)) confirmInterruption();
      else {
        resumeAfterNoise();
        return;
      }
    }
    // A cough, a click, or a phrase while the line is still connecting.
    if (callPhaseRef.current !== 'live' || !callIdRef.current || durationSec < 0.3 || rms < 0.0015 || wav.size <= 44) {
      if (callPhaseRef.current === 'live') resumeListening();
      return;
    }
    const seq = ++callSeqRef.current;
    const userMsgId = nextId();
    // Streaming Zipformer: flush its last words (milliseconds) and the phrase is
    // known before anything is uploaded. Empty — sidecar gone, nothing caught —
    // falls back to sending the audio.
    const bargedIn = bargedInRef.current;
    bargedInRef.current = false;
    const streamedText = streamingStt() && !bargedIn ? await live.finish(liveFinishMs) : '';
    if (streamedText || bargedIn) live.reset();
    // L3: the last score is the pause that ended the phrase; any before it, pauses the caller went on after.
    const scores = pauseScoresRef.current;
    pauseScoresRef.current = [];
    pauseSeqRef.current++;
    const modelUsed = modelEndedRef.current;
    modelEndedRef.current = false;
    const model = scores.length
      ? { end: scores[scores.length - 1], mid: Math.max(0, ...scores.slice(0, -1)), mids: scores.length - 1, used: modelUsed }
      : undefined;
    if (seq !== callSeqRef.current) return;
    setMessages((m) => [...m, { id: userMsgId, role: 'caller', text: streamedText || '…', interim: !streamedText }]);
    setThinking(true);

    const controller = new AbortController();
    callAbortRef.current = controller;
    let res: Response | null = null;
    let viaSocket: AsyncIterable<CallEvent> | null = null;
    let socketStatus = 0;
    const clock: TurnClock | undefined = timing
      ? { speechEndedAt: timing.speechEndedAt, decidedAt, sentAt: performance.now(), model }
      : undefined;
    const sock = socketRef.current;
    if (sock?.open) {
      // L2: the turn on the call's socket. Its first event tells a refusal (409 busy, 410 ended) apart.
      const { fields, audio } = await socketFields(callForm(wav, streamedText, phrase));
      for (let attempt = 0; attempt < 3; attempt++) {
        const sent = sock.turn(fields, audio);
        controller.signal.addEventListener('abort', () => sock.abort(sent.seq));
        const iterator = sent.events[Symbol.asyncIterator]();
        const first = await iterator.next();
        const head = first.value as (CallEvent & { status?: number }) | undefined;
        socketStatus = head?.t === 'error' ? (head.status ?? 500) : 200;
        if (socketStatus === 409) {
          await new Promise((r) => setTimeout(r, 350));
          continue;
        }
        if (socketStatus === 200 && head) {
          viaSocket = {
            [Symbol.asyncIterator]: () => {
              let gaveHead = false;
              return {
                next: () =>
                  gaveHead ? iterator.next() : ((gaveHead = true), Promise.resolve({ value: head, done: false })),
              };
            },
          };
        }
        break;
      }
    } else {
      // A 409 means the previous turn is still being written down — a moment's wait.
      for (let attempt = 0; attempt < 3; attempt++) {
        try {
          res = await fetch(callApi('/playground/turn'), {
            method: 'POST',
            body: callForm(wav, streamedText, phrase),
            signal: controller.signal,
          });
        } catch {
          res = null;
          break;
        }
        if (res.status !== 409) break;
        await new Promise((r) => setTimeout(r, 350));
      }
    }
    if (seq !== callSeqRef.current) {
      setMessages((m) => m.filter((x) => x.id !== userMsgId));
      return;
    }
    if (viaSocket) {
      await exchange(viaSocket, seq, userMsgId, clock);
      return;
    }
    if (socketStatus === 410) {
      hangUpCall();
      return;
    }

    if (res?.status === 410) {
      hangUpCall();
      return;
    }
    if (!res || !res.ok || !res.body) {
      setMessages((m) => m.filter((x) => x.id !== userMsgId));
      setThinking(false);
      toast.error(t('play.toast.answerFailTitle', 'Could not answer'), t('play.callDropped', 'The line dropped.'));
      resumeListening();
      return;
    }
    await exchange(res, seq, userMsgId, clock);
  };

  /** Pick up: open the mic and the call together; the agent speaks first. */
  const answerCall = async () => {
    if (callPhaseRef.current !== 'idle') return;
    // Created inside the click: the only moment every browser lets audio start.
    const out = (outRef.current ??= new VoiceOut());
    void out.resume();
    stopVoiceConversation();
    clearConversation();
    rememberChat(selectedAgentId, null);
    callIdRef.current = null;
    setVoiceFilter(null);
    setSpeakerCheck(null);
    setVoiceprintReady(false);
    setSpeakerLocked(false);
    setRelearn(false);
    setIsolation(null);
    setAcceptance(null);
    setMuted(false);
    setMicMuted(false);
    setCallPhase('connecting');
    setThinking(true);

    const seq = ++callSeqRef.current;
    const controller = new AbortController();
    callAbortRef.current = controller;
    const call = fetch(callApi('/playground/call'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        agentId: selectedAgentId || undefined,
        lang: speechLang,
        voice: voiceOverride || agent?.voiceId || '',
        ttsEngine,
      }),
      signal: controller.signal,
    }).catch(() => null);
    const opening = callSocketOn() ? CallSocket.open(callSocketUrl()) : Promise.resolve(null);
    const [micReady, res, sock] = await Promise.all([startSession({ context: out.ctx }), call, opening]);
    if (seq !== callSeqRef.current) {
      sock?.close();
      return; // hung up while connecting
    }
    socketRef.current?.close();
    socketRef.current = sock;
    setCallSocket(sock);

    if (!micReady || !res?.ok || !res.body) {
      controller.abort();
      callAbortRef.current = null;
      socketRef.current?.close();
      socketRef.current = null;
      setCallSocket(null);
      stopSession();
      setThinking(false);
      setCallPhase('idle');
      // A mic failure has already said why, through onError.
      if (micReady) toast.error(t('play.toast.answerFailTitle', 'Could not answer'), t('play.callDropped', 'The line dropped.'));
      return;
    }
    out.tone('connect');
    setCallPhase('live');
    await exchange(res, seq);
    void refreshChats();
  };

  /** End the call: stop the voice and the mic, and bill the call once. */
  const hangUpCall = () => {
    if (callPhaseRef.current === 'idle') return;
    silenceAgent();
    stopSession();
    setMicMuted(false);
    setMuted(false);
    const id = callIdRef.current;
    callIdRef.current = null;
    if (id) {
      void fetch(callApi('/playground/end'), { method: 'POST', body: hangUpBody(id), keepalive: true }).catch(() => {});
    }
    socketRef.current?.close();
    socketRef.current = null;
    setCallSocket(null);
    outRef.current?.tone('hangup');
    setCallPhase('idle');
    setVoiceprintReady(false);
    setSpeakerLocked(false);
    setRelearn(false);
    // The transcript stays on screen; the next message or call starts a new chat.
    setCallId(null);
    rememberChat(selectedAgentId, null);
    void refreshChats();
  };

  const toggleMute = () => {
    const next = !muted;
    setMuted(next);
    setMicMuted(next);
  };

  // Closing the tab mid-call still ends (and bills) it.
  useEffect(() => {
    const onHide = () => {
      const id = callIdRef.current;
      if (id && callPhaseRef.current !== 'idle') {
        navigator.sendBeacon?.(callApi('/playground/end'), hangUpBody(id));
      }
    };
    window.addEventListener('pagehide', onHide);
    return () => window.removeEventListener('pagehide', onHide);
  }, []);

  // Drop the current conversation.
  const clearConversation = useCallback(() => {
    setMessages([]);
    setCallId(null);
    stopStream();
    window.speechSynthesis?.cancel();
    try {
      audioElRef.current?.pause();
    } catch {
      /* nothing playing */
    }
  }, [stopStream]);

  // Switching agent, opening a saved chat or starting over also ends a live call.
  const hangUpRef = useRef(hangUpCall);
  hangUpRef.current = hangUpCall;
  // Leaving the page inside the app (no pagehide): end and bill the call, and silence the agent.
  useEffect(
    () => () => {
      hangUpRef.current();
      outRef.current?.close();
      outRef.current = null;
    },
    [],
  );
  const stopVoiceConversation = useCallback(() => {
    hangUpRef.current();
    ttsPlaybackRef.current += 1;
    voiceRunRef.current += 1;
    processingRef.current = null;
    setThinking(false);
    stopSession();
    recognitionRef.current?.abort();
    recognitionRef.current = null;
    setListening(false);
    stopStream();
    window.speechSynthesis?.cancel();
    try {
      audioElRef.current?.pause();
    } catch {
      /* nothing playing */
    }
  }, [stopSession, stopStream]);

  const reset = async () => {
    stopVoiceConversation();
    if (callId) await endPlaygroundCallAction(callId, 5);
    clearConversation();
    rememberChat(selectedAgentId, null);
    void refreshChats();
    router.refresh();
  };

  // Reopen a saved conversation: its transcript returns to the screen and the
  // next message continues it, so the agent remembers everything said there.
  const openChat = useCallback(
    async (id: string) => {
      if (id === callId) return;
      stopVoiceConversation();
      if (callId) void endPlaygroundCallAction(callId, 5);
      clearConversation();
      setOpeningChat(id);
      try {
        const res = await loadPlaygroundChatAction(id);
        if (!res.ok || !res.turns) {
          rememberChat(selectedAgentId, null);
          toast.error(t('play.chatOpenFail', 'Could not open this chat'), res.message);
          void refreshChats();
          return;
        }
        setMessages(
          res.turns.map((turn) => ({
            id: nextId(),
            role: turn.role,
            text: turn.text,
            reply: turn.reply,
            lang: (turn.language ?? undefined) as Locale | undefined,
          })),
        );
        setCallId(id);
        rememberChat(selectedAgentId, id);
      } catch (cause) {
        toast.error(
          t('play.chatOpenFail', 'Could not open this chat'),
          cause instanceof Error ? cause.message : undefined,
        );
      } finally {
        setOpeningChat(null);
      }
    },
    [callId, clearConversation, refreshChats, selectedAgentId, stopVoiceConversation, t, toast],
  );

  // Each agent keeps its own history: load its chats and reopen the one that
  // was on screen last time. Runs on first load and whenever the agent changes.
  useEffect(() => {
    void refreshChats();
    const saved = selectedAgentId ? rememberedChat(selectedAgentId) : null;
    if (saved) void openChat(saved);
  }, [selectedAgentId]);

  // Switching who you talk to starts a fresh session with a clean transcript.
  const switchAgent = (agentId: string) => {
    if (agentId === selectedAgentId) return;
    stopVoiceConversation();
    if (callId) void endPlaygroundCallAction(callId, 5);
    setSelectedAgentId(agentId);
    clearConversation();
  };

  const lastReply = [...messages].reverse().find((m) => m.reply)?.reply;

  // Uzbek speech goes to your STT model; RU/EN use the browser recogniser
  // (the internal model is Uzbek-only).
  const internalStt = sttOn && speechLang === 'uz';
  const micReady = internalStt ? micAvailable : speechSupported;
  const displayedVoiceState: VoiceState = internalStt
    ? voiceState
    : listening
      ? 'user_speaking'
      : thinking
        ? 'processing'
        : 'idle';
  const voiceSessionRunning = internalStt ? isSessionActive : listening;
  const voiceStatusText: Record<VoiceState, string> = {
    idle: t('play.voice.idle', 'Ovozli suhbatni boshlash'),
    listening: t('play.voice.listening', 'Tinglayapman...'),
    user_speaking: t('play.voice.userSpeaking', 'Siz gapiryapsiz...'),
    processing: t('play.voice.processing', 'Javob tayyorlanmoqda...'),
    ai_speaking: t('play.voice.aiSpeaking', 'Agent gapiryapti...'),
    error: voiceError ?? t('play.voice.error', 'Mikrofon bilan xatolik yuz berdi'),
  };

  // The browser's own recogniser (languages our STT does not cover yet): one
  // click starts listening, the next stops it. Uzbek uses the call controls.
  const micToggle = async () => {
    if (micBusy || !voiceInputAvailable(speechLang)) return;
    setMicBusy(true);
    try {
      if (listening) {
        stopListening();
      } else {
        startListening();
      }
    } finally {
      setMicBusy(false);
    }
  };

  if (!agent) {
    return (
      <EmptyState
        icon={<IconAlert size={20} />}
        title={t('play.noAgentTitle', 'No agent configured')}
        description={t('play.noAgentBody', 'Set one up in the agent studio first.')}
      />
    );
  }

  // Name/status follow the picked agent; the rest of the DTO is the initial agent.
  const selected = agents.find((a) => a.id === selectedAgentId);
  const agentName = selected?.name ?? agent.name;
  const agentStatus = selected?.status ?? agent.status;

  return (
    // On desktop, fill the viewport (100vh − 64px top bar − 48px main padding) and
    // lay out as a column so the chat card's own header/footer stay pinned and only
    // the message list scrolls. On mobile the height is auto and the page flows.
    <div className="flex w-full flex-col lg:h-[calc(100vh_-_112px)]">
      <PageHeader
        title={t('play.title')}
        subtitle={t('play.subtitle')}
        actions={
          <>
            <Button
              variant="secondary"
              icon={ttsEnabled ? <IconVolume size={15} /> : <IconMicOff size={15} />}
              onClick={() => {
                setTtsEnabled((v) => !v);
                if (ttsEnabled) {
                  ttsPlaybackRef.current += 1;
                  stopStream();
                  window.speechSynthesis?.cancel();
                  audioElRef.current?.pause();
                  if (sessionIsActive()) resumeListening();
                }
              }}
            >
              {ttsEnabled ? t('play.voiceOn', 'Voice on') : t('play.voiceOff', 'Voice off')}
            </Button>
            <Button variant="secondary" icon={<IconRefresh size={15} />} onClick={() => void reset()}>
              {t('play.newCall', 'New call')}
            </Button>
          </>
        }
      />

      {/* Choose which of the tenant's agents to talk to — switching resets the chat. */}
      <div className="mb-4 flex flex-wrap items-center gap-2">
        <span className="text-[12.5px] text-ink-3">{t('play.talkingTo', 'Talking to')}</span>
        <Select
          value={selectedAgentId}
          onChange={(e) => switchAgent(e.target.value)}
          className="w-auto min-w-[200px]"
        >
          {agents.map((a) => (
            <option key={a.id} value={a.id}>
              {a.name}
            </option>
          ))}
        </Select>
        <span className="text-[12.5px] text-ink-3">{t('play.voiceLabel', 'Voice')}</span>
        <ModelMenu
          options={modelOptions(TTS_MODELS, speech.tts)}
          value={ttsEngine}
          onChange={(id) => setTtsEngine(id as TtsChoice)}
          needsLabel={t('lab.missing', 'Needs {setup}')}
        />
        {voiceProvider === 'brb' ? null : voiceProvider === 'eleven' ? (
          <Select
            value={voiceOverride}
            onChange={(e) => setVoiceOverride(e.target.value)}
            className="w-auto min-w-[180px]"
          >
            {modelVoices.map((v) => (
              <option key={v.id} value={v.id}>{v.name}</option>
            ))}
          </Select>
        ) : (
        <Select
          value={voiceOverride}
          onChange={(e) => setVoiceOverride(e.target.value)}
          className="w-auto min-w-[180px]"
        >
          <option value="">{t('play.voiceAgentDefault', 'Agent voice')}</option>
          <optgroup label={t('dev.tts.voiceBaseGroup', 'Base voices')}>
            {allVoices.filter((v) => v.group === 'builtin').map((v) => (
              <option key={v.id} value={v.id}>{v.name}</option>
            ))}
          </optgroup>
          {allVoices.some((v) => v.group === 'clone') && (
            <optgroup label={t('dev.voices.badgeClone', 'Clone')}>
              {allVoices.filter((v) => v.group === 'clone').map((v) => (
                <option key={v.id} value={v.id}>{v.name}</option>
              ))}
            </optgroup>
          )}
          {allVoices.some((v) => v.group === 'design') && (
            <optgroup label={t('dev.voices.badgeDesign', 'Design')}>
              {allVoices.filter((v) => v.group === 'design').map((v) => (
                <option key={v.id} value={v.id}>{v.name}</option>
              ))}
            </optgroup>
          )}
        </Select>
        )}
      </div>

      {/* A goal-led agent calls the tester: who to play and what it will ask (Python backend only). */}
      <ScenarioCard agentId={selectedAgentId} callId={callId} t={t} />

      <div className="grid gap-4 lg:min-h-0 lg:flex-1 lg:grid-cols-[1fr_320px]">
        {/* ── The call surface. This page exists to rehearse a real phone call,
            so the microphone is the anchor of the layout and the transcript is
            what it produces. Typing is still available — it is the same engine
            and the same transcript — but it is deliberately the secondary
            affordance, one tap away rather than occupying the composer. ── */}
        <Card padded={false} className="flex min-h-[560px] flex-col overflow-hidden lg:min-h-0">
          <div className="flex flex-wrap items-center justify-between gap-3 px-5 py-3.5 hairline-b">
            <div className="flex items-center gap-2.5">
              <span className="flex h-8 w-8 items-center justify-center rounded-full bg-brand text-white">
                <IconSparkle size={16} />
              </span>
              <div>
                <div className="text-[13.5px] font-semibold text-ink">{agentName}</div>
                <div className="text-[11.5px] text-ink-3">
                  {agentStatus === 'live' ? t('play.statusLive', 'Live') : t('play.statusDraft', 'Draft')} ·{' '}
                  {agentEngines?.[selectedAgentId] ?? engine}
                </div>
              </div>
            </div>
            {/* Call state, so the caller-facing status is legible at a glance
                from across the room while you are actually speaking. */}
            <span
              className={cn(
                'inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-[11.5px] font-medium',
                displayedVoiceState === 'user_speaking'
                  ? 'bg-danger-soft text-danger'
                  : displayedVoiceState === 'processing'
                    ? 'bg-warning-soft text-warning'
                    : displayedVoiceState === 'listening'
                      ? 'bg-brand-soft text-brand'
                      : 'bg-surface-3 text-ink-3',
              )}
            >
              {displayedVoiceState === 'processing' ? (
                <Spinner size={12} />
              ) : displayedVoiceState === 'ai_speaking' ? (
                <IconVolume size={12} />
              ) : displayedVoiceState === 'error' ? (
                <IconAlert size={12} />
              ) : (
                <IconMic size={12} />
              )}
              {voiceStatusText[displayedVoiceState]}
            </span>
          </div>

          <div ref={scrollRef} className="min-h-0 flex-1 overflow-y-auto">
            {/* Inner column keeps the conversation to a readable width. Before the
                first message it stays empty: the call controls below say what to do. */}
            <div className="mx-auto flex min-h-full max-w-3xl flex-col gap-3 p-5">
              {messages.map((m) => (
                <Bubble key={m.id} msg={m} t={t} />
              ))}
              {/* Only while a phrase is under way: words in between belong to no turn. */}
              {live.text && (voiceState === 'user_speaking' || voiceState === 'processing') && (
                <LiveWords text={live.text} t={t} />
              )}

              {thinking && (
                <div className="flex items-center gap-2 text-[12.5px] text-ink-3">
                  <Spinner size={14} />
                  {t('play.thinking')}
                </div>
              )}
            </div>
          </div>

          {/* ── The dock. Three columns on desktop so the mic sits optically
              centred under the transcript regardless of how wide the language
              pills or the type toggle grow. ── */}
          <div className="bg-surface-2 px-5 py-4 hairline-t">
            {typing ? (
              <form
                onSubmit={(e) => {
                  e.preventDefault();
                  void send(input);
                }}
                className="flex gap-2"
              >
                <Input
                  value={input}
                  onChange={(e) => setInput(e.target.value)}
                  placeholder={t('play.inputPlaceholder', 'Ask exactly what a caller would ask…')}
                  className="flex-1"
                  disabled={thinking}
                  autoFocus
                />
                <Button type="submit" variant="primary" icon={<IconSend size={15} />} disabled={thinking}>
                  {t('play.send', 'Send')}
                </Button>
                <Button variant="secondary" icon={<IconMic size={15} />} onClick={() => setTyping(false)}>
                  {t('play.backToVoice', 'Back to voice')}
                </Button>
              </form>
            ) : (
              <div className="grid items-center gap-3 sm:grid-cols-[1fr_auto_1fr]">
                {agent.languages.some((l) => !voiceInputAvailable(l)) && (
                  <p className="text-[11px] leading-snug text-ink-3 sm:col-span-3 sm:text-center">
                    {t(
                      'play.voiceUzOnly',
                      'Voice input is Uzbek-only for now — Russian and English recognition are coming soon.',
                    )}
                  </p>
                )}
                {/* Left: what the mic will do — which language, which engine. */}
                <div className="flex flex-wrap items-center gap-1.5">
                  {agent.languages.map((l) => {
                    const available = voiceInputAvailable(l);
                    const active = speechLang === l && available;
                    return (
                      <button
                        key={l}
                        type="button"
                        onClick={() => {
                          if (!available || l === speechLang) return;
                          stopVoiceConversation();
                          setSpeechLang(l);
                        }}
                        disabled={!available}
                        aria-disabled={!available}
                        // Inline: the global `button { font: inherit }` reset outranks text-size classes.
                        style={{ fontSize: 11, lineHeight: '16px' }}
                        title={
                          available
                            ? undefined
                            : t('play.voiceSoonTitle', '{lang} voice recognition — available soon').replace(
                                '{lang}',
                                langName(l),
                              )
                        }
                        className={cn(
                          'inline-flex items-center gap-1 rounded-full px-2 py-0.5 font-medium transition-colors',
                          active
                            ? 'bg-brand text-white shadow-e1'
                            : available
                              ? 'bg-surface-3 text-ink-2 hover:text-ink'
                              : 'cursor-not-allowed bg-surface-3/40 text-ink-3 opacity-60',
                        )}
                      >
                        {l.toUpperCase()}
                        {!available && (
                          <span className="rounded-full bg-surface px-1 text-[8px] leading-[12px] font-semibold text-ink-3 hairline">
                            {t('play.soon', 'soon')}
                          </span>
                        )}
                      </button>
                    );
                  })}
                  {speechLang === 'uz' ? (
                    // Which recogniser hears Uzbek: our own model, GAPI, the in-app
                    // streaming Zipformer or gemini-3.5.
                    <ModelMenu
                      size="sm"
                      side="top"
                      options={modelOptions(STT_MODELS, speech.stt)}
                      value={sttEngine}
                      onChange={(id) => setSttEngine(id as SttChoice)}
                      needsLabel={t('lab.missing', 'Needs {setup}')}
                    />
                  ) : (
                    <span className="rounded-full bg-surface px-2.5 py-0.5 text-[11px] text-ink-3 hairline">
                      {t('play.sttBrowser', '{lang} → browser voice').replace('{lang}', speechLang.toUpperCase())}
                    </span>
                  )}
                </div>

                {/* Centre: the reason this page exists. Uzbek runs as a real call,
                    as on /demo: answer, then mute or hang up. */}
                {internalStt ? (
                  <div className="flex flex-col items-center gap-2 justify-self-center">
                    {callPhase === 'idle' ? (
                      <button
                        type="button"
                        onClick={() => void answerCall()}
                        disabled={!micReady}
                        aria-label={t('play.call.answer', 'Answer')}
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
                          disabled={callPhase !== 'live'}
                          aria-pressed={muted}
                          aria-label={muted ? t('play.call.unmute', 'Turn mic on') : t('play.call.mute', 'Turn mic off')}
                          title={muted ? t('play.call.unmute', 'Turn mic on') : t('play.call.mute', 'Turn mic off')}
                          className={cn(
                            'relative flex h-[56px] w-[56px] items-center justify-center rounded-full shadow-e1 transition-colors disabled:opacity-40',
                            muted ? 'bg-surface-3 text-ink-3' : 'bg-surface-2 text-ink hairline hover:bg-surface-3',
                          )}
                        >
                          {muted ? <IconMicOff size={24} /> : <IconMic size={24} />}
                          {!muted && voiceState === 'user_speaking' && (
                            <span
                              className="absolute inset-0 rounded-full ring-4 ring-brand/30 transition-transform"
                              style={{ transform: `scale(${1 + voiceLevel * 0.35})` }}
                            />
                          )}
                        </button>
                        <button
                          type="button"
                          onClick={hangUpCall}
                          aria-label={t('play.call.hangUp', 'Hang up')}
                          title={t('play.call.hangUp', 'Hang up')}
                          style={{ color: '#ffffff' }}
                          className="flex h-[64px] w-[64px] items-center justify-center rounded-full bg-danger shadow-e2 transition-all hover:brightness-110"
                        >
                          <IconHangUp width={28} height={28} fill="currentColor" stroke="none" />
                        </button>
                      </div>
                    )}
                    {callPhase === 'live' && !muted && (
                      <div className="flex flex-wrap items-center justify-center gap-2">
                        {voiceState === 'user_speaking' && tapping ? (
                          <Button size="sm" onClick={() => endManualTurn()}>
                            {t('play.tap.done', 'Done')}
                          </Button>
                        ) : (
                          <Button
                            size="sm"
                            variant={awaitingFirst ? 'primary' : 'secondary'}
                            disabled={voiceState !== 'listening'}
                            onClick={() => {
                              if (startManualTurn()) setTapping(true);
                            }}
                          >
                            {relearn
                              ? t('play.tap.relearn', 'Tap and say a few words to re-learn your voice')
                              : t('play.tap.speak', 'Tap to speak')}
                          </Button>
                        )}
                        {speakerLocked && firstTurn === 'tap' && !relearn && (
                          <Button size="sm" variant="ghost" onClick={() => setRelearn(true)}>
                            {t('play.tap.relearnButton', 'Re-learn my voice')}
                          </Button>
                        )}
                      </div>
                    )}
                    {callPhase === 'live' && firstTurn === 'tap' && (
                      <p className="max-w-[18rem] text-center text-[11.5px] leading-snug text-ink-3">
                        {speakerLocked
                          ? t('play.tap.locked', 'Your voice is learned: just talk (hands-free).')
                          : t('play.tap.waiting', 'The agent waits for you: tap, then speak a few seconds on your own.')}
                      </p>
                    )}
                    <p className="max-w-[16rem] text-center text-[12px] leading-snug text-ink-3">
                      {!micReady
                        ? t('play.micHttps', 'Microphone needs localhost or HTTPS — open http://localhost:3000')
                        : callPhase === 'idle'
                          ? t('play.call.answer', 'Answer')
                          : callPhase === 'connecting'
                            ? t('play.call.connecting', 'Connecting…')
                            : muted
                              ? t('play.call.muted', 'Your mic is off')
                              : voiceStatusText[displayedVoiceState]}
                    </p>
                  </div>
                ) : (
                <div className="flex flex-col items-center gap-2 justify-self-center">
                  <button
                    onClick={() => void micToggle()}
                    disabled={!micReady || micBusy}
                    aria-label={
                      voiceSessionRunning
                        ? t('play.voice.end', 'Ovozli suhbatni tugatish')
                        : t('play.voice.start', 'Ovozli suhbatni boshlash')
                    }
                    className={cn(
                      'relative flex h-[72px] w-[72px] items-center justify-center rounded-full shadow-e2 transition-all duration-200 disabled:opacity-40',
                      displayedVoiceState === 'user_speaking'
                        ? 'animate-pulse-ring bg-danger text-white'
                        : voiceSessionRunning
                          ? 'bg-brand text-white hover:brightness-110'
                        : 'bg-brand text-white hover:scale-105 hover:brightness-110',
                    )}
                  >
                    {voiceSessionRunning ? <IconMicOff size={28} /> : <IconMic size={28} />}
                    {(displayedVoiceState === 'listening' || displayedVoiceState === 'user_speaking') && (
                      <span
                        className={cn(
                          'absolute inset-0 rounded-full ring-4 transition-transform',
                          displayedVoiceState === 'user_speaking' ? 'ring-danger/30' : 'ring-brand/20',
                        )}
                        style={{ transform: `scale(${1 + voiceLevel * 0.35})` }}
                      />
                    )}
                  </button>
                  <p className="max-w-[16rem] text-center text-[12px] leading-snug text-ink-3">
                    {!micReady
                      ? t('play.micHttps', 'Microphone needs localhost or HTTPS — open http://localhost:3000')
                      : voiceStatusText[displayedVoiceState]}
                  </p>
                </div>
                )}

                {/* Right: the escape hatch to the keyboard. */}
                <div className="flex justify-start sm:justify-end">
                  <Button
                    variant="secondary"
                    icon={<IconSend size={15} />}
                    onClick={() => {
                      stopVoiceConversation();
                      setTyping(true);
                    }}
                  >
                    {t('play.typeInstead', 'Type instead')}
                  </Button>
                </div>
              </div>
            )}
          </div>
        </Card>

        {/* ── Right: what the last turn actually did. The live-voice controls
            used to live here; they now sit in the call surface's dock, because
            a 360 px sidebar is the wrong place for this page's primary action. ── */}
        <div className="space-y-4 lg:min-h-0 lg:overflow-y-auto">
          {voiceDebugOn && (
            <VoiceDebugPanel
              events={voiceDebugLog.events}
              getPhase={getVoicePhase}
              getTurnId={getVoiceTurnId}
              getSpeakerReference={getSpeakerReference}
              getVadSnapshot={getVadSnapshot}
              level={voiceLevel}
              speakerCheck={speakerCheck}
              isolationOn={isolationOn}
              isolation={isolation}
              acceptance={acceptance}
            />
          )}
          <Card>
            <div className="flex items-center justify-between gap-2">
              <h3 className="text-[14px] font-semibold text-ink">{t('play.chatsTitle', 'Chats')}</h3>
              <Button size="xs" variant="secondary" icon={<IconPlus size={13} />} onClick={() => void reset()}>
                {t('play.newChat', 'New chat')}
              </Button>
            </div>
            {chats.length ? (
              <ul className="mt-3 max-h-56 space-y-0.5 overflow-y-auto">
                {chats.map((c) => (
                  <li key={c.callId}>
                    <button
                      type="button"
                      onClick={() => void openChat(c.callId)}
                      disabled={openingChat !== null || thinking}
                      className={cn(
                        'flex w-full items-center gap-2 rounded-[9px] px-2.5 py-2 text-left transition-colors disabled:opacity-60',
                        c.callId === callId ? 'bg-brand-soft text-brand' : 'text-ink-2 hover:bg-surface-2 hover:text-ink',
                      )}
                    >
                      <span className="min-w-0 flex-1 truncate text-[12.5px]">
                        {c.title || t('play.chatUntitled', 'Untitled chat')}
                      </span>
                      {openingChat === c.callId ? (
                        <Spinner size={12} />
                      ) : (
                        <span className="shrink-0 text-[11px] text-ink-3"><TimeAgo iso={c.lastAt} locale={locale} /></span>
                      )}
                    </button>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="mt-3 text-[13px] text-ink-3">
                {t(
                  'play.chatsEmpty',
                  'Conversations with this agent are saved here. Reopen one and the agent remembers everything said in it.',
                )}
              </p>
            )}
          </Card>

          <Card>
            <h3 className="text-[14px] font-semibold text-ink">{t('play.lastTurn', 'Last turn')}</h3>
            {lastReply ? (
              <div className="mt-4 space-y-3">
                {lastReply.timings?.mouthToEarMs != null ? (
                  <>
                    <MetricRow
                      icon={<IconZap size={15} />}
                      label={t('play.metric.mouthToEar', 'You stopped → agent spoke')}
                      value={fmtLatency(lastReply.timings.mouthToEarMs)}
                      good={lastReply.timings.mouthToEarMs < 1000}
                    />
                    <TurnWaterfall timings={lastReply.timings} t={t} />
                  </>
                ) : (
                  <>
                    <MetricRow
                      icon={<IconZap size={15} />}
                      label={t('play.metric.total', 'Total')}
                      value={fmtLatency(lastReply.timings?.totalMs)}
                      good={(lastReply.timings?.totalMs ?? 0) < 1000}
                    />
                    <StageBar timings={lastReply.timings ?? {}} t={t} />
                  </>
                )}
                <div className="space-y-2 pt-2">
                  <MetricRow
                    icon={<IconCheckCircle size={15} />}
                    label={t('play.metric.confidence', 'Confidence')}
                    value={(lastReply.confidence ?? 0).toFixed(2)}
                    good={(lastReply.confidence ?? 0) >= agent.threshold}
                  />
                  <MetricRow
                    icon={<IconBook size={15} />}
                    label={t('play.metric.passages', 'Passages searched')}
                    value={String(lastReply.retrieval?.totalChunks ?? 0)}
                  />
                  <MetricRow
                    icon={<IconSparkle size={15} />}
                    label={t('play.metric.intent', 'Intent')}
                    value={lastReply.intent ?? '—'}
                  />
                  <MetricRow
                    icon={<IconHeadset size={15} />}
                    label={t('play.metric.outcome', 'Outcome')}
                    value={
                      lastReply.escalate
                        ? t('play.escalated', 'Escalated ({reason})').replace('{reason}', lastReply.escalate)
                        : t('play.answered', 'Answered')
                    }
                    good={!lastReply.escalate}
                  />
                  <MetricRow
                    icon={<IconSparkle size={15} />}
                    label={t('play.metric.engine', 'Engine')}
                    value={lastReply.engine ?? '—'}
                  />
                </div>
              </div>
            ) : (
              <p className="mt-3 text-[13px] text-ink-3">
                {t('play.metricEmpty', 'Ask something and the full pipeline breakdown appears here.')}
              </p>
            )}
          </Card>

          {nativePilotOn() && <NativePilot agentId={selectedAgentId} lang={speechLang} t={t} />}
          <TimingSummary tick={timingsTick} t={t} />

          <Card>
            <h3 className="text-[14px] font-semibold text-ink">{t('play.sourcesUsed', 'Sources used')}</h3>
            {lastReply?.citations?.length ? (
              <div className="mt-3 space-y-2.5">
                {lastReply.citations.map((c, i) => (
                  <div key={i} className="rounded-[10px] bg-surface-2 p-3">
                    <div className="flex items-start justify-between gap-2">
                      <span className="text-[12px] font-medium text-ink">
                        {c.documentTitle}
                        {c.heading && <span className="text-ink-3"> › {c.heading}</span>}
                      </span>
                      <Badge tone="brand">{c.score.toFixed(2)}</Badge>
                    </div>
                    <p className="mt-1.5 text-[12px] leading-relaxed text-ink-2">{c.snippet}</p>
                  </div>
                ))}
              </div>
            ) : (
              <p className="mt-3 text-[13px] text-ink-3">
                {t('play.sourcesEmpty', 'Each answer lists the exact passages it came from.')}
              </p>
            )}
          </Card>
        </div>
      </div>
    </div>
  );
}

/* ── pieces ──────────────────────────────────────────────────── */

function Bubble({ msg, t }: { msg: Msg; t: Translate }) {
  const isCaller = msg.role === 'caller';
  return (
    <div className={cn('flex', isCaller ? 'justify-end' : 'justify-start')}>
      <div className={cn('max-w-[78%]', isCaller && 'text-right')}>
        <div
          className={cn(
            'inline-block rounded-[14px] px-3.5 py-2.5 text-left text-[13.5px] leading-relaxed',
            isCaller
              ? 'rounded-br-[5px] bg-brand text-white'
              : 'rounded-bl-[5px] bg-surface-3 text-ink',
            msg.interim && 'opacity-55',
          )}
        >
          {msg.text}
        </div>
        {msg.reply && (
          <div
            className={cn(
              'mt-1 flex flex-wrap items-center gap-2 text-[11px] text-ink-3',
              isCaller ? 'justify-end' : 'justify-start',
            )}
          >
            <span className="tabular">
              {fmtLatency(msg.reply.timings?.mouthToEarMs ?? msg.reply.timings?.totalMs)}
            </span>
            <span className="tabular">
              {t('play.confShort', 'conf')} {(msg.reply.confidence ?? 0).toFixed(2)}
            </span>
            {msg.reply.escalate && (
              <span className="rounded-full bg-warning-soft px-2 py-0.5 text-warning">
                {t('play.toOperator', '→ operator')}
              </span>
            )}
            {msg.reply.promise && (
              <span className="rounded-full bg-success-soft px-2 py-0.5 text-success" title={msg.reply.promise.label}>
                {t('play.promise', 'Promise to pay')}: {msg.reply.promise.date}
                {msg.reply.promise.amountText ? ` · ${msg.reply.promise.amountText}` : ''}
                {msg.reply.promise.parts > 1 ? ` (1/${msg.reply.promise.parts})` : ''}
              </span>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

function MetricRow({
  icon,
  label,
  value,
  good,
}: {
  icon: React.ReactNode;
  label: string;
  value: string;
  good?: boolean;
}) {
  return (
    <div className="flex items-center gap-2.5">
      <span className={cn('shrink-0', good === undefined ? 'text-ink-3' : good ? 'text-success' : 'text-warning')}>
        {icon}
      </span>
      <span className="flex-1 text-[12.5px] text-ink-3">{label}</span>
      <span className="text-[13px] font-medium text-ink tabular">{value}</span>
    </div>
  );
}

/**
 * Where one voice turn's time went, measured end to end: from the moment the
 * caller stopped talking to the moment the agent's voice started playing.
 * Each stage ends at a mark; stages whose mark is missing fold into the next.
 */
function TurnWaterfall({ timings, t }: { timings: Record<string, number>; t: Translate }) {
  const endpoint = timings.endpointMs ?? 0;
  const at = (offset: number | undefined) => (offset == null ? undefined : endpoint + offset);
  const sttEnd = at(timings.srv_stt);
  const marks: Array<{ key: string; label: string; at: number | undefined }> = [
    { key: 'silence', label: t('play.wf.silence', 'Silence wait'), at: timings.silenceWaitMs },
    {
      key: 'endpoint',
      label:
        timings.silenceWaitMs != null
          ? t('play.wf.words', 'Words final')
          : t('play.wf.endpoint', 'Silence wait (end of speech)'),
      at: endpoint,
    },
    { key: 'stt', label: t('play.wf.stt', 'Speech-to-text'), at: sttEnd },
    {
      key: 'retrieval',
      label: t('play.wf.retrieval', 'Knowledge search'),
      at: sttEnd != null && timings.srv_retrieval != null ? sttEnd + timings.srv_retrieval : undefined,
    },
    { key: 'llm', label: t('play.wf.llm', 'AI first words'), at: at(timings.srv_llmFirst) },
    { key: 'segment', label: t('play.wf.segment', 'First phrase ready'), at: at(timings.srv_firstSegment) },
    { key: 'tts', label: t('play.wf.tts', 'Voice first audio'), at: at(timings.srv_firstAudio) },
    { key: 'play', label: t('play.wf.play', 'Network + playback'), at: timings.mouthToEarMs },
  ];
  const stages: Array<{ key: string; label: string; ms: number }> = [];
  let prev = 0;
  for (const mark of marks) {
    if (mark.at == null || mark.at < prev) continue;
    stages.push({ key: mark.key, label: mark.label, ms: mark.at - prev });
    prev = mark.at;
  }
  const total = timings.mouthToEarMs || 1;
  const colors = ['var(--series-1)', 'var(--series-3)', 'var(--series-4)', 'var(--series-2)'];
  return (
    <div>
      <div className="flex h-2 w-full gap-px overflow-hidden rounded-full">
        {stages.map((s, i) =>
          s.ms > 0 ? (
            <div
              key={s.key}
              style={{ width: `${(s.ms / total) * 100}%`, background: colors[i % colors.length] }}
              title={`${s.label} ${Math.round(s.ms)} ms`}
            />
          ) : null,
        )}
      </div>
      <div className="mt-2 space-y-1">
        {stages.map((s, i) => (
          <div key={s.key} className="flex items-center justify-between text-[11.5px]">
            <span className="inline-flex items-center gap-1.5 text-ink-3">
              <span className="h-2 w-2 rounded-[2px]" style={{ background: colors[i % colors.length] }} />
              {s.label}
            </span>
            <span className="text-ink-2 tabular">{Math.round(s.ms)} ms</span>
          </div>
        ))}
        {timings.fillerAtMs != null && (
          <div className="flex items-center justify-between text-[11.5px] text-ink-3">
            <span>{t('play.wf.filler', '“One moment” filler started at')}</span>
            <span className="tabular">{Math.round(timings.fillerAtMs)} ms</span>
          </div>
        )}
        {(timings.gapCount ?? 0) > 0 && (
          <div className="flex items-center justify-between text-[11.5px] text-warning">
            <span>{t('play.wf.gaps', 'Gaps in the voice')}</span>
            <span className="tabular">
              {timings.gapCount} · {Math.round(timings.gapMs ?? 0)} ms
            </span>
          </div>
        )}
        <div className="pt-1 text-[11px] text-ink-3">
          {timings.srv_fast === 0
            ? t('play.wf.legacy', 'Legacy voice (?legacy=1): answer in one piece, no render-ahead')
            : t('play.wf.fast', 'Streaming voice: first phrase starts early, next sentence renders ahead')}
        </div>
      </div>
    </div>
  );
}

interface TimingSummaryData {
  turns: number;
  steps: Array<{ key: string; p50: number | null; p95: number | null }>;
  total: { p50: number | null; p95: number | null };
  earlyShare: number | null;
  fillerShare: number | null;
  /** L3: what the end-of-turn model said on these turns (null: it scored none). */
  turnModel: {
    turns: number;
    sure: number;
    endsSure: number;
    pausedTurns: number;
    cutOffs: number | null;
    used: number;
  } | null;
  llms: string[];
  ttsEngines: string[];
}

/** The summary's steps (app/turn_timings.py STEPS), labelled as in the turn waterfall. */
const SUMMARY_STEPS: Record<string, [string, string]> = {
  silence: ['play.wf.silence', 'Silence wait'],
  words: ['play.wf.words', 'Words final'],
  stt: ['play.wf.stt', 'Speech-to-text'],
  search: ['play.wf.retrieval', 'Knowledge search'],
  llm: ['play.wf.llm', 'AI first words'],
  segment: ['play.wf.segment', 'First phrase ready'],
  voice: ['play.wf.tts', 'Voice first audio'],
  play: ['play.wf.play', 'Network + playback'],
};

/**
 * Typical (half the turns are faster) and worst (95% are faster) time per step over the recent
 * timed voice turns, optionally for one LLM or one voice model. Saved per turn, so it survives reloads.
 */
function TimingSummary({ tick, t }: { tick: number; t: Translate }) {
  const [llm, setLlm] = useState('');
  const [tts, setTts] = useState('');
  const [data, setData] = useState<TimingSummaryData | null>(null);
  useEffect(() => {
    let current = true;
    const q = new URLSearchParams();
    if (llm) q.set('llm', llm);
    if (tts) q.set('tts', tts);
    const query = q.toString();
    fetch(callApi(`/playground/timings${query ? `?${query}` : ''}`))
      .then((r) => (r.ok ? (r.json() as Promise<TimingSummaryData>) : null))
      .then((d) => {
        if (current) setData(d);
      })
      .catch(() => {});
    return () => {
      current = false;
    };
  }, [tick, llm, tts]);
  const pct = (share: number | null) => (share == null ? '—' : `${Math.round(share * 100)}%`);
  return (
    <Card>
      <div className="flex items-baseline justify-between gap-2">
        <h3 className="text-[14px] font-semibold text-ink">{t('play.sum.title', 'Recent turns')}</h3>
        {data && data.turns > 0 && (
          <span className="text-[11.5px] text-ink-3">
            {t('play.sum.turns', '{n} timed turns').replace('{n}', String(data.turns))}
          </span>
        )}
      </div>
      {data && (data.llms.length > 1 || data.ttsEngines.length > 1 || llm || tts) && (
        <div className="mt-3 flex flex-wrap gap-2">
          <Select value={llm} onChange={(e) => setLlm(e.target.value)} className="h-8 w-auto text-[12px]">
            <option value="">{t('play.sum.allModels', 'All LLMs')}</option>
            {data.llms.map((m) => (
              <option key={m} value={m}>
                {m}
              </option>
            ))}
          </Select>
          <Select value={tts} onChange={(e) => setTts(e.target.value)} className="h-8 w-auto text-[12px]">
            <option value="">{t('play.sum.allVoices', 'All voices')}</option>
            {data.ttsEngines.map((m) => (
              <option key={m} value={m}>
                {m}
              </option>
            ))}
          </Select>
        </div>
      )}
      {data && data.turns > 0 ? (
        <div className="mt-3">
          <div className="grid grid-cols-[1fr_auto_auto] gap-x-3 gap-y-1 text-[11.5px]">
            <span className="text-ink-3">{t('play.sum.step', 'Step')}</span>
            <span className="text-right text-ink-3">{t('play.sum.typical', 'Typical')}</span>
            <span className="text-right text-ink-3">{t('play.sum.worst', 'Worst 5%')}</span>
            {data.steps.map((s) => {
              const [key, fallback] = SUMMARY_STEPS[s.key] ?? [s.key, s.key];
              return (
                <div key={s.key} className="contents">
                  <span className="text-ink-2">{t(key, fallback)}</span>
                  <span className="text-right text-ink-2 tabular">{fmtLatency(s.p50)}</span>
                  <span className="text-right text-ink-2 tabular">{fmtLatency(s.p95)}</span>
                </div>
              );
            })}
            <span className="pt-1 font-medium text-ink">{t('play.metric.mouthToEar', 'You stopped → agent spoke')}</span>
            <span className="pt-1 text-right font-medium text-ink tabular">{fmtLatency(data.total.p50)}</span>
            <span className="pt-1 text-right font-medium text-ink tabular">{fmtLatency(data.total.p95)}</span>
          </div>
          <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-ink-3">
            <span>
              {t('play.sum.early', 'Early answer used')}: {pct(data.earlyShare)}
            </span>
            <span>
              {t('play.sum.filler', 'Filler played')}: {pct(data.fillerShare)}
            </span>
          </div>
          {data.turnModel && (
            <p className="mt-1.5 text-[11px] leading-relaxed text-ink-3">
              {t(
                'play.sum.turnModel',
                'Turn model ({n} turns): sure the caller had finished {ends} · sure too early at a pause {cuts} · ended the phrase {used}',
              )
                .replace('{n}', String(data.turnModel.turns))
                .replace('{ends}', pct(data.turnModel.endsSure))
                .replace('{cuts}', pct(data.turnModel.cutOffs))
                .replace('{used}', pct(data.turnModel.used))}
            </p>
          )}
        </div>
      ) : (
        <p className="mt-3 text-[13px] text-ink-3">
          {t('play.sum.empty', "Talk to the agent and each turn's timings are saved here.")}
        </p>
      )}
    </Card>
  );
}

const STAGES = [
  { key: 'sttMs', labelKey: 'play.stage.speech', label: 'Speech', color: 'var(--series-1)' },
  { key: 'retrievalMs', labelKey: 'play.stage.retrieval', label: 'Retrieval', color: 'var(--series-3)' },
  { key: 'llmMs', labelKey: 'play.stage.generation', label: 'Generation', color: 'var(--series-2)' },
  { key: 'ttsMs', labelKey: 'play.stage.synthesis', label: 'Synthesis', color: 'var(--series-4)' },
];

function StageBar({ timings, t }: { timings: Record<string, number>; t: Translate }) {
  const total = STAGES.reduce((a, s) => a + (timings[s.key] ?? 0), 0) || 1;
  return (
    <div>
      <div className="flex h-2 w-full gap-px overflow-hidden rounded-full">
        {STAGES.map((s) => {
          const v = timings[s.key] ?? 0;
          if (!v) return null;
          return (
            <div
              key={s.key}
              style={{ width: `${(v / total) * 100}%`, background: s.color }}
              title={`${t(s.labelKey, s.label)} ${Math.round(v)} ms`}
            />
          );
        })}
      </div>
      <div className="mt-2 grid grid-cols-2 gap-x-3 gap-y-1">
        {STAGES.map((s) => (
          <div key={s.key} className="flex items-center justify-between text-[11.5px]">
            <span className="inline-flex items-center gap-1.5 text-ink-3">
              <span className="h-2 w-2 rounded-[2px]" style={{ background: s.color }} />
              {t(s.labelKey, s.label)}
            </span>
            <span className="text-ink-2 tabular">{Math.round(timings[s.key] ?? 0)} ms</span>
          </div>
        ))}
      </div>
    </div>
  );
}
