// Execute the real service paths that retain a failure across fallback/reset.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
const source = fs.readFileSync(new URL('../Service.qml', import.meta.url), 'utf8');
function fn(name) {
  const start = source.indexOf(`  function ${name}(`);
  const end = source.indexOf('\n  }', start)+4;
  return source.slice(start, end);
}
const logs = [], launches = [], checks = [];
const context = {Date, JSON, diagnosticProc:{running:true}, rendererErr:{over:false}, lockProc:{running:false}, root:{
  diagnosticQueue:[], diagnosticSerial:0, token:'s-test', diagnosticsState:'idle',
  recordDiagnostic:(...args)=>logs.push(args), failureReason:null,
  launching:'/videos', resolvedPack:()=>'/videos', defaultPack:'/omarchy',
  videosOf:()=>1, nameOf:()=> 'Videos', launch:path=>launches.push(path),
  checkPlaybackLock:purpose=>checks.push(purpose),
  fromIdle:true, rendererSession:'s-1', rendererStartedAt:1,
}};
vm.createContext(context);
vm.runInContext(fn('failureReason'), context);
context.root.failureReason = context.failureReason;
const cause = 'screensafe: video frame 17 failed: SSVv2 pixel stream ended early';
const errors = `${cause}\n{"ssv2":{"failures":0}}\nscreensafe-video: decoder channel disconnected before renderer exit\n`;
assert.equal(context.failureReason(errors), cause.replace('screensafe: ',''));
vm.runInContext(fn('rendererExited'), context);
vm.runInContext(fn('fallbackLockResult'), context);
context.rendererExited(3, errors);
assert.deepEqual(checks, ['fallback']);
assert.deepEqual(launches, []);
context.fallbackLockResult(true);
assert.deepEqual(launches, ['/omarchy']);
assert.equal(logs[0][6], errors, 'capture stderr before fallback resets the process buffer');
assert.match(context.root.problem, /pixel stream ended early/);
for(const code of [0,15,130,143]) {
  launches.length=0; context.rendererExited(code,errors);
  assert.equal(launches.length,0,'cancellation must never trigger fallback');
}
launches.length=0;context.rendererExited(2, errors);
context.fallbackLockResult(true);
assert.equal(launches[0], '/omarchy','hardware/broker startup errors also fall back');
context.root.recordDiagnostic=null;
vm.runInContext(fn('recordDiagnostic'), context);
context.root.nextDiagnostic=()=>{};
for(let i=0;i<40;i++) context.recordDiagnostic('exit','fullscreen','/videos',`s-${i}`,Date.now(),3,errors,false,'video-hardware','idle');
assert.equal(context.root.diagnosticQueue.length,8);
assert.equal(JSON.parse(context.root.diagnosticQueue.at(-1)).session,'s-39');
const reader = source.slice(source.indexOf('  component BoundedOutput:'), source.indexOf('    id: diagnosticProc'));
const onRead = reader.match(/onRead: data => \{([\s\S]*?)\n    \}/)[1];
for(const retain of [false,true]) {
  const state={text:'original cause\n',over:false,limit:32,retainOnOverflow:retain,process:retain?null:{running:true},trackRecovery:false};
  vm.createContext(state);
  vm.runInContext(`(function(data){${onRead}})('x'.repeat(10000))`,state);
  assert.equal(state.over,true);
  if(retain) {assert.match(state.text,/^original cause/);assert.equal(state.text.length,32)}
  else {assert.equal(state.text,'');assert.equal(state.process.running,false)}
  const previous=state.text;
  vm.runInContext(`(function(data){${onRead}})('more')`,state);
  assert.equal(state.text,previous,'overflow never keeps accumulating output');
}

const readRecovery = reader.match(/    function readRecovery\(data\) \{[\s\S]*?\n    \}/)[0];
const performance = fs.readFileSync(new URL('../PerformanceModel.js', import.meta.url), 'utf8').replace(/^\.pragma library\s*/,'');
const model = vm.createContext({});
vm.runInContext(performance, model);
const events = [];
const live = vm.createContext({
  Date, PerformanceModel:model, trackRecovery:true, over:true, text:'retained excerpt',
  recoveryRemainder:'', recentRecoveryRecords:[], recoveryRead:event=>events.push(event),
});
vm.runInContext(readRecovery, live);
const receive = vm.runInContext(`(function(data){${onRead}})`,live);
receive('screensafe-recovery: attempted 1130');
assert.equal(events.length,0,'no event until the whole line arrives');
receive(' 42 1795450000000\nscreensafe-recovery: recovered 1130 42 1795450000042\n');
receive('x'.repeat(200) + 'screensafe-recovery: failed 1130 42 1795450000050\n');
receive('screensafe-recovery: failed 65535 42 1795450000050\n');
assert.deepEqual(events.map(r=>r.phase),['attempted','recovered']);
assert.equal(live.text,'retained excerpt','events arrive after ordinary stderr has overflowed');
assert.equal(events[1].timeMs-events[0].timeMs,42,'keep the renderer timestamp across queued log writes');
receive('screensafe-recovery: attempted 1 7 1795450000100\n'.repeat(30));
receive('screensafe-recovery: attempted 1 8 1795450000101\n');
assert.equal(events.length,8,'even repeated valid markers cannot flood the writer');
context.root.diagnosticQueue=[];
context.recordDiagnostic('video-recovery','fullscreen','/videos','s-1',1795449999900,0,'',false,'video-hardware','preview',events[0]);
const saved=JSON.parse(context.root.diagnosticQueue[0]);
assert.equal(saved.timeMs,1795450000000);
assert.equal(saved.durationMs,100);
assert.deepEqual(saved.recovery,{phase:'attempted',frame:1130,request:42});
console.log('Failure, cancellation, and live recovery diagnostics stay bounded.');
