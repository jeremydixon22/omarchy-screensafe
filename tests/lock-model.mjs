// Exercise the real service lock decisions and its process-exit callback.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const source = fs.readFileSync(new URL('../Service.qml', import.meta.url), 'utf8');
const decision = source.slice(source.indexOf('  function checkPlaybackLock('), source.indexOf('  function observePreparationOutput('));
const exit = source.slice(source.indexOf('  function rendererExited('), source.indexOf('  function statusJson('));
const process = source.slice(source.indexOf('id: lockProc'), source.indexOf('id: photosFolderProc'));
const callback = process.match(/onExited:\s*(function\([^)]*\)\s*\{[^\n]+\})/)[1];

function playback({fromIdle = false, stoppedForLock = false, watching = false} = {}) {
  const launches = [], checks = [], previewEnds = [];
  const lockProc = {running: watching, purpose: watching ? 'watch' : 'start'};
  const context = {
    root: {
      stoppedForLock, fromIdle, fallbackPending: false, usingFallback: false,
      previewPath: '/preview-pack', resolvedPack: () => '/idle-pack', launching: '/chosen-pack',
      defaultPack: '/omarchy', videosOf: () => -1, nameOf: () => 'Chosen pack',
      failureReason: text => text, recordDiagnostic: () => {}, deadlineMs: 10000,
      environment: () => ({}),
      begin: proc => { checks.push(proc.purpose); proc.running = true; },
      launch: path => launches.push(path), previewEnded: dismissed => previewEnds.push(dismissed),
    },
    rendererProc: {running: true},
    rendererErr: {over: false},
    lockOut: {},
    lockProc,
  };
  vm.createContext(context);
  vm.runInContext(decision + exit, context, {timeout: 100});
  for (const name of ['checkPlaybackLock', 'lockResult', 'fallbackLockResult'])
    context.root[name] = context[name];
  const checkExited = vm.runInContext(`(${callback})`, context, {timeout: 100});
  return {
    ...context, launches, checks, previewEnds,
    lockReply(text, code, purpose = lockProc.purpose, over = false, timedOut = false) {
      Object.assign(lockProc, {running: false, purpose, startedAt: Date.now() - (timedOut ? 11000 : 0)});
      Object.assign(context.lockOut, {text, over});
      checkExited(code);
    },
  };
}

function result(text, code, purpose, over = false, fromIdle = false) {
  const run = playback({fromIdle});
  run.lockReply(text, code, purpose, over);
  return {running: run.rendererProc.running, stopped: run.root.stoppedForLock, launches: run.launches};
}

const unsafe = [
  ['true', 0, false], ['', 0, false], ['unknown', 0, false], ['unknown\nfalse', 0, false],
  ['false', 1, false], ['false', 143, false], ['false', 0, true], ['false', 0, false, true],
];
for (const [text, code, over, timedOut] of unsafe) {
  const failed = playback();
  failed.rendererExited(3, 'pack failed');
  assert.deepEqual(failed.checks, ['fallback']);
  assert.deepEqual(failed.launches, [], 'fallback must wait for the new result');
  failed.lockReply(text, code, 'fallback', over, timedOut);
  assert.deepEqual(failed.launches, []);
  assert.deepEqual(failed.previewEnds, [false]);
  assert.equal(failed.root.fallbackPending, false);
  if (timedOut) continue;
  const watched = result(text, code, 'watch', over);
  assert.equal(watched.running, false, `continued with ${JSON.stringify({text, code, over})}`);
  assert.equal(watched.stopped, true, 'unsafe lock state must suppress Preview reopening');
  assert.deepEqual(watched.launches, []);
  assert.deepEqual(result(text, code, 'start', over).launches, [], 'unsafe lock state must refuse startup');
}
const safe = result('false\n', 0, 'watch');
assert.equal(safe.running, true);
assert.equal(safe.stopped, false);
assert.deepEqual(result('false', 0, 'start').launches, ['/preview-pack']);
assert.deepEqual(result('false', 0, 'start', false, true).launches, ['/idle-pack']);
const stopped = playback();
stopped.lockReply('true', 0, 'watch');
stopped.rendererExited(3, 'pack failed during lock stop');
assert.equal(stopped.root.stoppedForLock, true);
assert.deepEqual(stopped.checks, []);
assert.deepEqual(stopped.previewEnds, [false]);
stopped.lockReply('false', 0, 'start');
assert.equal(stopped.root.stoppedForLock, false);
assert.deepEqual(stopped.launches, ['/preview-pack']);

const overlapping = playback({watching: true});
overlapping.rendererExited(3, 'pack failed during watch');
assert.deepEqual(overlapping.checks, [], 'let the pending watch finish first');
overlapping.lockReply('false', 0);
assert.deepEqual(overlapping.checks, ['fallback']);
assert.deepEqual(overlapping.launches, [], 'an older unlocked result cannot authorize fallback');
overlapping.lockReply('false', 0);
assert.deepEqual(overlapping.launches, ['/omarchy']);
assert.equal(overlapping.root.usingFallback, true);
assert.deepEqual(overlapping.previewEnds, []);

const lockedDuringWatch = playback({watching: true});
lockedDuringWatch.rendererExited(3, 'pack failed during watch');
lockedDuringWatch.lockReply('true', 0);
assert.deepEqual(lockedDuringWatch.checks, []);
assert.deepEqual(lockedDuringWatch.launches, []);
assert.deepEqual(lockedDuringWatch.previewEnds, [false]);
assert.equal(lockedDuringWatch.root.fallbackPending, false);
console.log('Fullscreen fallback preserves lock stops and requires a fresh explicit unlock.');
