const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
const screens=fs.readFileSync(path.join(__dirname,'screens.js'),'utf8'),sessions=fs.readFileSync(path.join(__dirname,'sessions.js'),'utf8');
function between(source,start,end){const first=source.indexOf(start),last=source.indexOf(end,first);assert.ok(first>=0&&last>first);return source.slice(first,last);}
const settle=()=>new Promise(setImmediate),stamp='2026-10-20T00:00:00.000Z';
function harness(){
  let now=Date.parse(stamp);class Clock extends Date{static now(){return now;}}
  const result={dataset:{},textContent:''},requests=[],metadata={entries:[{id:'source-a',kind:'session',updatedAt:stamp,transcriptRevision:'revision1',transcriptLive:true}],token:'offline-fixture-only'},view={sessionId:'source-a',result:''};
  const context=vm.createContext({Map,Date:Clock,Number,AbortSignal,Promise,data:metadata,sessions:metadata,projectFloor:'all',role:'builder',station:0,$:()=>result,dialog:{open:true},tab:'code',transcriptGeneration:0,transcriptPending:null,projection:()=>view,window:{LocalSessions:{}},fetch:(url,options)=>new Promise((resolve,reject)=>requests.push({url,options,resolve,reject}))});
  // Execute the actual authenticated reader/cache/validation and private render
  // closure. Only DOM, time and network boundaries are controlled by the test.
  vm.runInContext(between(sessions,'  const transcriptCache=new Map();','  function valid(value)')+'\nglobalThis.productionTranscript=transcript;',context);
  context.window.LocalSessions.transcript=context.productionTranscript;
  vm.runInContext(between(screens,'  function invalidateTranscript(){','  function render()')+'\nglobalThis.renderPrivate=function(data){'+between(screens,"    const result=$('computer-result')",'    const focus=')+'};globalThis.invalidate=invalidateTranscript;',context);
  return {result,requests,metadata,view,context,render:()=>context.renderPrivate(view),invalidate:()=>context.invalidate(),advance:()=>{now+=4000;},async respond(index,text){requests[index].resolve({ok:true,json:async()=>({available:true,live:true,updatedAt:stamp,entries:[{at:stamp,speaker:'Assistant',text}]})});await settle();await settle();}};
}
test('ordinary refreshes cannot starve a slow unchanged-source Unicode response',async()=>{
  const h=harness(),emoji='🧪'.repeat(3000);h.render();for(let i=0;i<4;i++){h.advance();h.render();}
  assert.equal(h.requests.length,1,'one pending authenticated read for the unchanged source');
  await h.respond(0,emoji);assert.ok(h.result.textContent.includes(emoji));
});
test('an unavailable private read releases its slot for the existing next refresh',async()=>{
  const h=harness();h.render();h.requests[0].reject(new Error('offline'));await settle();await settle();assert.match(h.result.textContent,/reader unavailable/);
  h.advance();h.render();await h.respond(1,'Recovered current output');assert.match(h.result.textContent,/Recovered current output/);
});
test('a changed revision rejects old output without clearing the newer pending read',async()=>{
  const h=harness();h.render();h.metadata.entries[0].transcriptRevision='revision2';h.advance();h.render();await h.respond(0,'Obsolete text');h.advance();h.render();assert.equal(h.requests.length,2);
  await h.respond(1,'Newest revision');assert.match(h.result.textContent,/Newest revision/);assert.doesNotMatch(h.result.textContent,/Obsolete text/);
});
test('a workstation reassigned to another source cannot display the former owner',async()=>{
  const h=harness();h.render();h.metadata.entries.push({...h.metadata.entries[0],id:'source-b'});h.view.sessionId='source-b';h.render();await h.respond(0,'Former private owner');await h.respond(1,'Current private owner');
  assert.match(h.result.textContent,/Current private owner/);assert.doesNotMatch(h.result.textContent,/Former private owner/);assert.ok(h.requests[1].url.includes('source-b'));
});
test('explicitly reopening the same computer preserves newer-response precedence',async()=>{
  const h=harness();h.render();h.advance();h.invalidate();h.render();await h.respond(0,'Old request');h.render();assert.equal(h.requests.length,2);await h.respond(1,'New request');assert.match(h.result.textContent,/New request/);assert.doesNotMatch(h.result.textContent,/Old request/);
});
test('closing then reopening cannot revive an obsolete response',async()=>{
  const h=harness();h.render();h.context.dialog.open=false;h.invalidate();await h.respond(0,'Closed private output');assert.doesNotMatch(h.result.textContent,/Closed private output/);
  h.context.dialog.open=true;h.advance();h.render();await h.respond(1,'Reopened private output');assert.match(h.result.textContent,/Reopened private output/);
});
test('switching away from code drops the pending private display',async()=>{
  const h=harness();h.render();h.context.tab='preview';h.invalidate();await h.respond(0,'Hidden code response');assert.doesNotMatch(h.result.textContent,/Hidden code response/);
  h.context.tab='code';h.advance();h.render();await h.respond(1,'Visible code response');assert.match(h.result.textContent,/Visible code response/);
});
test('an unassigned computer clears pending private content',async()=>{
  const h=harness();h.render();h.view.sessionId=null;h.view.result='No task screen';h.render();await h.respond(0,'Departed private output');assert.equal(h.result.textContent,'No task screen');assert.equal(h.result.dataset.sessionId,'');
});
