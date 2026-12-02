// Unit tests for src/lib/voice/endpointer.ts (the end of the caller's turn). Run: node --test tests/web/
import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  EARLY_MS,
  FALLBACK_MAX_MS,
  MAX_OFFERS_LOCAL,
  NO_CALLER_MS,
  SILENCE_MS,
  STALE_MS,
  TurnEndpointer,
} from '../../src/lib/voice/endpointer.ts';

const FRAME = 16;

/** Run frames from `from` to `to` (page ms); `input(t)` gives each frame; stops at a finalize. */
function run(ep, from, to, input, onAction = () => {}) {
  const actions = [];
  for (let t = from; t <= to; t += FRAME) {
    const a = ep.frame(t, input(t));
    if (a.kind !== 'none') {
      actions.push({ t, ...a });
      onAction(a, t);
    }
    if (a.kind === 'speculate') ep.noteOffered();
    if (a.kind === 'finalize' || a.kind === 'drop') break;
  }
  return actions;
}

const finalOf = (actions) => actions.find((a) => a.kind === 'finalize');

/** A server answer for phrase 0 of turn 1, `processed` ms in, the caller last heard until `lastEnd`. */
const answer = (chunk, processed, lastEnd, extra = {}) => ({
  turnId: 1,
  seq: 0,
  chunk,
  startMs: chunk * 250,
  endMs: chunk * 250 + 250,
  processedMs: processed,
  speech: false,
  lastSpeechEndMs: lastEnd,
  speechMs: lastEnd ?? 0,
  status: 'ok',
  ...extra,
});

test('mic mode: the rule from before — offer at a short pause, finalize on silence with the offer', () => {
  const ep = new TurnEndpointer();
  ep.start(0, { callerAware: false, turnId: 1, seq: -1, phraseStartAt: null });
  const actions = run(ep, 0, 5000, (t) => ({ loud: t < 1000, neural: null }));
  const offer = actions.find((a) => a.kind === 'speculate');
  assert.ok(offer && offer.t >= 1000 + EARLY_MS - FRAME && offer.t < 1000 + EARLY_MS + FRAME);
  const end = finalOf(actions);
  assert.equal(end.reason, 'silence');
  assert.equal(end.useOffered, true);
  assert.ok(end.t >= 1000 + SILENCE_MS - FRAME && end.t < 1000 + SILENCE_MS + 2 * FRAME);
  assert.equal(ep.mode, 'mic');
});

test('mic mode: loud background holds the turn open (it cannot know who speaks)', () => {
  const ep = new TurnEndpointer();
  ep.start(0, { callerAware: false, turnId: 1, seq: -1, phraseStartAt: null });
  const actions = run(ep, 0, 29_000, () => ({ loud: true, neural: null }));
  assert.equal(finalOf(actions), undefined);
});

test('mic mode: background flicker makes at most MAX_OFFERS_LOCAL offers per turn', () => {
  const ep = new TurnEndpointer();
  ep.start(0, { callerAware: false, turnId: 1, seq: -1, phraseStartAt: null });
  // 400 ms pauses between 600 ms bursts, for 12 s: before, every pause was an STT request.
  const actions = run(ep, 0, 12_000, (t) => ({ loud: t % 1000 < 600, neural: null }));
  assert.equal(actions.filter((a) => a.kind === 'speculate').length, MAX_OFFERS_LOCAL);
});

test('mic mode: a one-frame blip after an offer does not earn a new one', () => {
  const ep = new TurnEndpointer();
  ep.start(0, { callerAware: false, turnId: 1, seq: -1, phraseStartAt: null });
  const blip = (t) => t < 1000 || (t >= 1600 && t < 1616);
  const actions = run(ep, 0, 2400, (t) => ({ loud: blip(t), neural: null }));
  assert.equal(actions.filter((a) => a.kind === 'speculate').length, 1);
  assert.equal(actions.filter((a) => a.kind === 'resumed').length, 1);
});

test('caller mode: the room stays loud, the caller stopped — the turn ends on the caller', () => {
  const ep = new TurnEndpointer();
  ep.phrase(1, 0, 0);
  ep.start(300, { callerAware: true, turnId: 1, seq: 0, phraseStartAt: 0 });
  // The caller spoke until 2000 ms of audio; answers come every 250 ms, 150 ms behind the audio.
  let chunk = 0;
  const actions = run(ep, 300, 10_000, (t) => {
    if (t % 250 < FRAME && t >= 400) {
      const processed = t - 150;
      ep.activity(answer(chunk++, processed, Math.min(processed, 2000)));
    }
    return { loud: true, neural: true };
  });
  const end = finalOf(actions);
  assert.equal(end.reason, 'silence');
  assert.equal(end.useOffered, false);
  // 1.1 s of the caller's silence in audio, plus the answers' lag.
  assert.ok(end.t >= 2000 + SILENCE_MS && end.t <= 2000 + SILENCE_MS + 150 + 250 + FRAME, `ended at ${end.t}`);
  assert.equal(ep.mode, 'caller');
  assert.equal(ep.speechEndedAt(), 2000);
  // One offer, at the caller's pause; the loud room never made another.
  assert.equal(actions.filter((a) => a.kind === 'speculate').length, 1);
});

test('caller mode: a natural pause shorter than the silence does not end the turn', () => {
  const ep = new TurnEndpointer();
  ep.phrase(1, 0, 0);
  ep.start(300, { callerAware: true, turnId: 1, seq: 0, phraseStartAt: 0 });
  // Speech until 1500, a 900 ms pause, speech again 2400-3500.
  const lastEnd = (p) => (p < 1500 ? p : p < 2400 ? 1500 : Math.min(p, 3500));
  let chunk = 0;
  const actions = run(ep, 300, 8000, (t) => {
    if (t % 250 < FRAME && t >= 400) ep.activity(answer(chunk++, t - 150, lastEnd(t - 150)));
    return { loud: true, neural: true };
  });
  const end = finalOf(actions);
  assert.ok(end.t >= 3500 + SILENCE_MS, `ended at ${end.t}, inside the pause`);
  assert.ok(actions.some((a) => a.kind === 'resumed'), 'the offer at the pause went stale');
});

test('caller mode: silence is audio time — late, bunched answers end the turn on the same audio', () => {
  const ep = new TurnEndpointer();
  ep.phrase(1, 0, 0);
  ep.start(300, { callerAware: true, turnId: 1, seq: 0, phraseStartAt: 0 });
  // The caller stopped at 1000 ms. No answer until 2800 ms of page time, then four at once.
  const actions = run(ep, 300, 6000, (t) => {
    if (t >= 2800 && t < 2800 + FRAME) {
      for (let c = 0; c < 4; c++) ep.activity(answer(c, 1000 + (c + 1) * 300, 1000));
    }
    return { loud: true, neural: true };
  });
  // 2200 processed - 1000 heard = 1200 >= 1100: over as soon as those answers are in.
  const end = finalOf(actions);
  assert.ok(end.t >= 2800 && end.t < 2800 + 2 * FRAME, `ended at ${end.t}`);
});

test('answers for another turn or phrase, or older pieces, are ignored', () => {
  const ep = new TurnEndpointer();
  ep.phrase(2, 1, 0);
  assert.equal(ep.activity({ ...answer(0, 500, 400), turnId: 1 }), false);
  assert.equal(ep.activity({ ...answer(0, 500, 400), turnId: 2, seq: 0 }), false);
  assert.equal(ep.activity({ ...answer(3, 900, 800), turnId: 2, seq: 1 }), true);
  assert.equal(ep.activity({ ...answer(2, 700, 600), turnId: 2, seq: 1 }), false);
});

test('fallback: answers stop — the browser Silero decides, within a bound', () => {
  const ep = new TurnEndpointer();
  ep.phrase(1, 0, 0);
  ep.start(300, { callerAware: true, turnId: 1, seq: 0, phraseStartAt: 0 });
  ep.activity(answer(0, 250, 250));
  ep.activity(answer(1, 500, 500));
  // No more answers; the room is loud, and the browser's Silero hears speech all along.
  const modes = new Set();
  const actions = run(ep, 300, 20_000, () => ({ loud: true, neural: true }), () => modes.add(ep.mode));
  const end = finalOf(actions);
  assert.equal(end.reason, 'fallback_timeout');
  assert.equal(ep.mode, 'fallback');
  const fellBackAt = 500 + STALE_MS;
  assert.ok(end.t >= fellBackAt + FALLBACK_MAX_MS - FRAME && end.t <= fellBackAt + FALLBACK_MAX_MS + 2 * FRAME, `${end.t}`);
});

test('fallback: the browser Silero hears the caller stop — the turn ends on its silence', () => {
  const ep = new TurnEndpointer();
  ep.phrase(1, 0, 0);
  ep.start(300, { callerAware: true, turnId: 1, seq: 0, phraseStartAt: 0 });
  ep.streamBroken();
  const actions = run(ep, 300, 8000, (t) => ({ loud: true, neural: t < 2000 }));
  const end = finalOf(actions);
  assert.equal(end.reason, 'silence');
  assert.equal(end.useOffered, false);
  assert.ok(end.t >= 2000 + SILENCE_MS - FRAME && end.t < 2000 + SILENCE_MS + 2 * FRAME);
  assert.equal(ep.mode, 'fallback');
});

test('fallback: a server without VAD is never trusted as caller-aware', () => {
  const ep = new TurnEndpointer();
  ep.phrase(1, 0, 0);
  ep.start(300, { callerAware: true, turnId: 1, seq: 0, phraseStartAt: 0 });
  ep.activity({ turnId: 1, seq: 0, chunk: 0, startMs: 0, endMs: 250, status: 'vad_unavailable' });
  ep.frame(320, { loud: true, neural: null });
  assert.equal(ep.mode, 'fallback');
});

test('fallback: answers coming back return the turn to caller mode', () => {
  const ep = new TurnEndpointer();
  ep.phrase(1, 0, 0);
  ep.start(300, { callerAware: true, turnId: 1, seq: 0, phraseStartAt: 0 });
  ep.frame(2000, { loud: true, neural: true });
  assert.equal(ep.mode, 'fallback');
  ep.activity(answer(0, 1900, 1900));
  ep.frame(2016, { loud: true, neural: true });
  assert.equal(ep.mode, 'caller');
});

test('isolation off is never caller mode, whatever answers arrive', () => {
  const ep = new TurnEndpointer();
  ep.start(0, { callerAware: false, turnId: 1, seq: 0, phraseStartAt: 0 });
  ep.activity(answer(0, 3000, 100));
  run(ep, 0, 3000, () => ({ loud: true, neural: false }));
  assert.equal(ep.mode, 'mic');
  assert.equal(ep.speechEndedAt(), null);
});

test('caller mode: a turn the room started is dropped unsent, never held open on the room', () => {
  const ep = new TurnEndpointer();
  ep.phrase(1, 0, 0);
  ep.start(300, { callerAware: true, turnId: 1, seq: 0, phraseStartAt: 0 });
  let chunk = 0;
  const actions = run(ep, 300, 30_000, (t) => {
    if (t % 250 < FRAME && t >= 400) ep.activity(answer(chunk++, t - 150, null));
    return { loud: true, neural: true };
  });
  const drop = actions.find((a) => a.kind === 'drop');
  assert.ok(drop && !finalOf(actions), 'dropped, not handed over');
  assert.ok(drop.t <= NO_CALLER_MS + 150 + 250 + FRAME, `dropped at ${drop.t}`);
  // The next phrase streams from the end of what the server had checked: nothing after it is lost.
  assert.ok(drop.from >= NO_CALLER_MS && drop.from <= drop.t);
  assert.equal(actions.filter((a) => a.kind === 'speculate').length, 0);
});

test('caller mode: the room starts the turn, the caller speaks a moment later — kept whole', () => {
  const ep = new TurnEndpointer();
  ep.phrase(1, 0, 0);
  ep.start(300, { callerAware: true, turnId: 1, seq: 0, phraseStartAt: 0 });
  // No caller until 1500 ms of audio (over 1.1 s of the room), then the caller until 3500.
  const lastEnd = (p) => (p < 1600 ? null : Math.min(p, 3500));
  let chunk = 0;
  const actions = run(ep, 300, 10_000, (t) => {
    if (t % 250 < FRAME && t >= 400) ep.activity(answer(chunk++, t - 150, lastEnd(t - 150)));
    return { loud: true, neural: true };
  });
  assert.equal(actions.find((a) => a.kind === 'drop'), undefined);
  const end = finalOf(actions);
  assert.ok(end.t >= 3500 + SILENCE_MS, `ended at ${end.t}, before the caller was done`);
});

test('caller mode: a colleague syllable leaking at the phrase start is not yet the caller', () => {
  const ep = new TurnEndpointer();
  ep.phrase(1, 0, 0);
  ep.start(300, { callerAware: true, turnId: 1, seq: 0, phraseStartAt: 0 });
  // 96 ms of "speech" at 128-224 ms (isolation settling), then nothing of the caller's.
  let chunk = 0;
  const actions = run(ep, 300, 6000, (t) => {
    if (t % 250 < FRAME && t >= 400) ep.activity(answer(chunk++, t - 150, 224, { speechMs: 96 }));
    return { loud: true, neural: true };
  });
  assert.equal(finalOf(actions), undefined, 'not handed over on 1.1 s after a leak');
  assert.ok(actions.find((a) => a.kind === 'drop'));
});
