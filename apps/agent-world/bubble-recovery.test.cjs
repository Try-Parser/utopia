const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync(require('node:path').join(__dirname,'office.js'),'utf8');
const between=(start,end)=>source.slice(source.indexOf(start),source.indexOf(end,source.indexOf(start)));
const settle=()=>new Promise(setImmediate);
function harness(reader){
  const timers=new Map(),delays=[];let next=0,requests=0;
  const element={querySelector:()=>({}),classList:{remove(){},add(){}},dataset:{},remove(){}};
  const actor={data:{id:'session-test',sourceId:'source-test',updatedAt:'2026-10-20T00:00:00Z',transcriptRevision:'revision1',transcriptLive:false},element,owned:true,bubbleVersion:null,bubbleGeneration:0,bubbleValue:null};
  const actors=new Map([[actor.data.id,actor]]);
  const context=vm.createContext({actors,selected:null,geometry:{},performance:{now:()=>0},routeQueue:new Map(),motionEnabled:()=>false,showViewportBubble(){},O:{departureTarget:()=>({x:0,y:0}),transcriptBubble:value=>value.available?{text:value.entries.at(-1)?.text}:null},showBubble(){},updateBubbleDensity(){},layoutBubbles(){},setTimeout(callback,delay){const id=++next;timers.set(id,callback);delays.push(delay);return id;},clearTimeout:id=>timers.delete(id),window:{LocalSessions:{transcript:async id=>{requests++;return reader(id);}}}});
  // Execute the real closure functions, keeping browser/network dependencies at their boundaries.
  vm.runInContext(between('  function refreshBubble(a){','  function renderFlow(')+between('  function removeActor(id,a){','  function beginDeparture(')+between('  function beginDeparture(a,kind){','  function syncHelpLinks(')+'\nglobalThis.api={refreshBubble,removeActor,beginDeparture};',context);
  return {actor,actors,timers,delays,api:context.api,get requests(){return requests;},async tick(){const [id,callback]=timers.entries().next().value;timers.delete(id);callback();await settle();}};
}
const unavailable={available:false,reason:'Session output reader unavailable.'};
const output=text=>({available:true,entries:[{text}]});
test('a transient unavailable reader recovers unchanged text with one coalesced retry',async()=>{
  let healthy=false;const h=harness(()=>healthy?output('Recovered current text'):unavailable);
  h.api.refreshBubble(h.actor);await settle();h.api.refreshBubble(h.actor);await settle();
  assert.equal(h.requests,1);assert.equal(h.timers.size,1);assert.equal(h.delays[0],1500);assert.equal(h.actor.bubbleValue,null);
  healthy=true;await h.tick();assert.equal(h.requests,2);assert.equal(h.actor.bubbleValue.text,'Recovered current text');assert.equal(h.timers.size,0);
  h.api.refreshBubble(h.actor);assert.equal(h.requests,2);
});
test('repeated reader failures have one timer and bounded exponential backoff',async()=>{
  const h=harness(()=>unavailable);h.api.refreshBubble(h.actor);await settle();
  for(let i=0;i<7;i++){assert.equal(h.timers.size,1);await h.tick();}
  assert.deepEqual(h.delays,[1500,3000,6000,12000,24000,30000,30000,30000]);assert.equal(h.timers.size,1);
});
test('a newer revision cancels the obsolete retry and rejects an already queued callback',async()=>{
  let healthy=false;const h=harness(()=>healthy?output('Newest revision'):unavailable);h.api.refreshBubble(h.actor);await settle();
  const stale=h.timers.values().next().value;healthy=true;h.actor.data.transcriptRevision='revision2';h.api.refreshBubble(h.actor);await settle();
  assert.equal(h.timers.size,0);stale();await settle();assert.equal(h.requests,2);assert.equal(h.actor.bubbleValue.text,'Newest revision');
});
test('an older in-flight response cannot replace a newer transcript',async()=>{
  let first;const h=harness(()=>first?output('Newer text'):new Promise(resolve=>{first=resolve;}));h.api.refreshBubble(h.actor);
  h.actor.data.transcriptRevision='revision2';h.api.refreshBubble(h.actor);await settle();first(output('Obsolete text'));await settle();
  assert.equal(h.actor.bubbleValue.text,'Newer text');assert.equal(h.timers.size,0);
});
test('an obsolete queued retry cannot clear the current retry handle',async()=>{
  const h=harness(()=>unavailable);h.api.refreshBubble(h.actor);await settle();const stale=h.timers.values().next().value;
  h.actor.data.transcriptRevision='revision2';h.api.refreshBubble(h.actor);await settle();const current=h.actor.bubbleRetryTimer;
  stale();await settle();assert.equal(h.actor.bubbleRetryTimer,current);assert.equal(h.timers.size,1);
  h.api.removeActor(h.actor.data.id,h.actor);assert.equal(h.timers.size,0);
});
test('departure cancels retries and invalidates consumed text so returning actors can reload',async()=>{
  const h=harness(()=>unavailable);h.api.refreshBubble(h.actor);await settle();const stale=h.timers.values().next().value;
  h.api.beginDeparture(h.actor,'exit');assert.equal(h.timers.size,0);assert.equal(h.actor.bubbleVersion,null);stale();await settle();assert.equal(h.requests,1);
});
test('removal cancels retries and stale callbacks cannot read a removed source',async()=>{
  const h=harness(()=>unavailable);h.api.refreshBubble(h.actor);await settle();const stale=h.timers.values().next().value;
  h.api.removeActor(h.actor.data.id,h.actor);assert.equal(h.timers.size,0);stale();await settle();assert.equal(h.requests,1);assert.equal(h.actors.size,0);
});
test('sources without a known local transcript revision do not enter a retry loop',async()=>{
  const h=harness(()=>unavailable);h.actor.data.transcriptRevision=null;h.api.refreshBubble(h.actor);await settle();assert.equal(h.requests,1);assert.equal(h.timers.size,0);
});
