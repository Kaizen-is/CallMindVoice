// Speaker-aware turn rules of src/lib/voice/turn-gate.ts: loudness as a pre-filter only where the
// server checks the voice, the greeting phase, and stage B of an interruption. Run: node --test tests/web/
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { DEFAULT_GATE, GUARDED_START, interruptionOutcome, phaseOf, SpeakerLevel } from '../../src/lib/voice/turn-gate.ts';

const learn = (level, rms, frames = 30) => {
  for (let i = 0; i < frames; i++) level.observeFrame(rms);
  level.commitUtterance();
};

test('a quiet caller is sent to the server voice check instead of being dropped for being quiet', () => {
  const level = new SpeakerLevel();
  learn(level, 0.1); // the caller's first phrase was loud
  const quiet = 0.012; // the same caller, leaning back: about -18 dB
  assert.equal(level.admitStart(0.06, { serverChecksVoice: false, isSpeech: true }), 'yes');
  // Without a server voice check, loudness is all there is: the old gate decides.
  assert.equal(level.admitStart(quiet, { serverChecksVoice: false, isSpeech: true }), 'no');
  // With one, quiet speech goes on to it ...
  assert.equal(level.admitStart(quiet, { serverChecksVoice: true, isSpeech: true }), 'server_check');
  // ... but quiet sound the neural VAD does not hear as speech (a fan, typing) still does not.
  assert.equal(level.admitStart(quiet, { serverChecksVoice: true, isSpeech: false }), 'no');
});

test('the greeting is its own phase until the caller has spoken', () => {
  assert.equal(phaseOf('ai_speaking', { greeting: true }), 'greeting');
  assert.equal(phaseOf('ai_speaking', { greeting: false }), 'speaking');
  const guarded = new SpeakerLevel({ ...DEFAULT_GATE, ...GUARDED_START });
  assert.equal(phaseOf('ai_speaking', { greeting: !guarded.interruptionsOpen() }), 'greeting');
  learn(guarded, 0.06);
  assert.equal(phaseOf('ai_speaking', { greeting: !guarded.interruptionsOpen() }), 'speaking');
  guarded.reset(); // a new call: protected again
  assert.equal(phaseOf('ai_speaking', { greeting: !guarded.interruptionsOpen() }), 'greeting');
});

test('stage B: the caller stops the agent, anyone else does not', () => {
  for (const atCallerLevel of [true, false]) {
    for (const extended of [true, false]) {
      assert.equal(interruptionOutcome({ verdict: 'caller' }, { atCallerLevel, extended }), 'confirm');
      assert.equal(interruptionOutcome({ verdict: 'other' }, { atCallerLevel, extended }), 'reject');
    }
  }
});

test('stage B: too short to judge gets one more look, then the conservative rule', () => {
  const short = { verdict: 'unknown', reason: 'too_short' };
  assert.equal(interruptionOutcome(short, { atCallerLevel: true, extended: false }), 'extend');
  assert.equal(interruptionOutcome(short, { atCallerLevel: false, extended: false }), 'extend');
  // Still unknown after the extra look: "stop!" at the caller's level stops the agent ...
  assert.equal(interruptionOutcome(short, { atCallerLevel: true, extended: true }), 'confirm');
  // ... a quieter voice the server could not place does not.
  assert.equal(interruptionOutcome(short, { atCallerLevel: false, extended: true }), 'reject');
});

test('stage B: an unconfirmed voiceprint, a timeout or a failure never extend', () => {
  for (const reason of ['unconfirmed_voiceprint', 'timeout', 'failed', 'no_voiceprint', undefined]) {
    const check = { verdict: 'unknown', reason };
    assert.equal(interruptionOutcome(check, { atCallerLevel: true, extended: false }), 'confirm');
    assert.equal(interruptionOutcome(check, { atCallerLevel: false, extended: false }), 'reject');
  }
});

test('the caller level is learned only from phrases the server took as the caller', () => {
  const level = new SpeakerLevel();
  const speak = (rms) => {
    for (let i = 0; i < 30; i++) level.observeFrame(rms);
    level.holdUtterance();
  };
  speak(0.2); // a loud colleague spoke first ...
  assert.equal(level.reference(), 0); // ... nothing learned before the server's verdict
  level.settle('commit'); // first voice: nothing against it yet
  assert.ok(Math.abs(level.reference() - 0.2) < 1e-9);
  speak(0.05); // the real caller
  level.settle('restart'); // the server: this is the caller, not the first voice
  assert.ok(Math.abs(level.reference() - 0.05) < 1e-9);
  assert.equal(level.admitStart(0.03, { serverChecksVoice: false, isSpeech: true }), 'yes'); // not too quiet for the gate any more
  speak(0.3); // the colleague again
  level.settle('discard'); // rejected: teaches nothing
  assert.ok(Math.abs(level.reference() - 0.05) < 1e-9);
  // No verdict ever came (filters off): the next utterance commits the held one, as before.
  speak(0.06);
  speak(0.06);
  assert.ok(level.reference() > 0.05);
});

test('tap-to-speak mode: listening is AWAITING_FIRST_USER until the voice is locked', () => {
  assert.equal(phaseOf('listening', { awaitingFirstUser: true }), 'awaiting_first_user');
  assert.equal(phaseOf('listening', { awaitingFirstUser: false }), 'listening');
  // The rearm guard after the greeting still shows first; then the wait for the caller's tap.
  assert.equal(phaseOf('listening', { inTailGuard: true, awaitingFirstUser: true }), 'rearming');
  assert.equal(phaseOf('ai_speaking', { greeting: true, awaitingFirstUser: true }), 'greeting');
});
