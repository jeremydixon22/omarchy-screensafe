import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const service = fs.readFileSync(new URL('../Service.qml', import.meta.url), 'utf8');
const decisions = service.slice(service.indexOf('  function checkVideoImportLock('),
  service.indexOf('  function videoImportFinished('));

function fixture() {
  const starts = [];
  const context = {
    videoImportLock: {running: false},
    videoImportLockOut: {text: 'false', over: false},
    videoImportProc: {running: false},
    root: {
      videoImportAllowed: true, videoConverting: false, videoAutoConvert: false,
      videoAutoAfter: 0, videoPending: 1, videoLibraryFull: false, omarchyPath: '/omarchy',
      environment: () => ({}), videoImportEnvironment: () => ({}),
      videoImportCommand: action => ['importer', action],
      lastLine: text => text.trim(),
      begin: process => { process.running = true; starts.push(process.command.join(' ')); },
    },
  };
  vm.createContext(context);
  vm.runInContext(decisions, context, {timeout: 100});
  context.root.checkVideoImportLock = context.checkVideoImportLock;
  return {context, starts};
}

{
  const {context, starts} = fixture();
  context.checkVideoImportLock('automatic');
  assert.deepEqual(starts, []);
  context.root.videoAutoConvert = true;
  context.checkVideoImportLock('automatic');
  assert.deepEqual(starts, ['/omarchy/bin/omarchy-shell lock isLocked']);
  // Turning conversion off while the check is pending must still prevent a launch.
  context.root.videoAutoConvert = false;
  context.videoImportLockResult(0);
  assert.equal(starts.length, 1);
}

for (const [text, code, over] of [['true', 0, false], ['false', 1, false], ['false', 0, true], ['', 0, false]]) {
  const {context, starts} = fixture();
  Object.assign(context.videoImportLockOut, {text, over});
  context.convertVideos();
  context.videoImportLockResult(code);
  assert.equal(starts.length, 1);
  context.videoImportLock.action = 'watch';
  context.videoImportProc.running = true;
  context.videoImportLockResult(code);
  assert.equal(context.videoImportProc.running, false);
}

for (const action of ['manual', 'automatic']) {
  const {context, starts} = fixture();
  context.root.videoAutoConvert = action === 'automatic';
  context.checkVideoImportLock(action);
  context.videoImportLockResult(0);
  assert.deepEqual(starts, ['/omarchy/bin/omarchy-shell lock isLocked', `importer ${action}`]);
}

console.log('Video import requires explicit opt-in for automatic work and a confirmed unlock for both paths.');
