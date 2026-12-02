// The browser's end-of-turn decision (src/lib/voice/endpointer.ts, the real module: Node strips its
// types) run over timelines from backend/tools/endpoint_replay.py: the microphone's frames and the
// server's answers, each at the page time it would arrive. Reads {runs: [...]} on stdin, writes
// {results: [...]} on stdout. Not used by the site.
import { TurnEndpointer } from '../../src/lib/voice/endpointer.ts';

let input = '';
for await (const chunk of process.stdin) input += chunk;
const { runs } = JSON.parse(input);

const results = runs.map((run) => {
  const ep = new TurnEndpointer(run.config ?? {});
  const answers = [...(run.answers ?? [])].sort((a, b) => a[0] - b[0]);
  let ai = 0;
  const deliver = (t) => {
    while (ai < answers.length && answers[ai][0] <= t) ep.activity(answers[ai++][1]);
  };
  if (run.callerAware) {
    ep.phrase(run.turnId, run.seq, run.phraseStartAt);
    deliver(run.startAt);
  }
  ep.start(run.startAt, {
    callerAware: run.callerAware,
    turnId: run.turnId,
    seq: run.seq,
    phraseStartAt: run.phraseStartAt,
  });
  let offered = false;
  let broken = false;
  let mode = ep.mode;
  const modes = [{ t: run.startAt, mode }];
  const offers = [];
  let final = null;
  for (const [t, loud, neural] of run.frames) {
    if (run.callerAware) deliver(t);
    if (run.brokenAt != null && !broken && t >= run.brokenAt) {
      ep.streamBroken();
      broken = true;
    }
    const a = ep.frame(t, { loud: !!loud, neural: neural === null ? null : !!neural });
    if (ep.mode !== mode) {
      mode = ep.mode;
      modes.push({ t, mode });
    }
    if (a.kind === 'resumed') offered = false;
    else if (a.kind === 'speculate' && !offered) {
      // The hook's speculate(): the phrase so far is offered (all its samples sent up to now).
      ep.noteOffered();
      offered = true;
      offers.push({ t, snapshot: ep.snapshot(t) });
    } else if (a.kind === 'finalize') {
      final = { t, reason: a.reason, useOffered: a.useOffered && offered, snapshot: ep.snapshot(t) };
      break;
    } else if (a.kind === 'drop') {
      final = { t, reason: 'drop', from: a.from, useOffered: false, snapshot: ep.snapshot(t) };
      break;
    }
  }
  return { id: run.id, final, offers, modes, speechEndedAt: ep.speechEndedAt() };
});

process.stdout.write(JSON.stringify({ results }));
