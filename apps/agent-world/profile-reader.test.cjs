const fs=require('node:fs'),vm=require('node:vm'),test=require('node:test'),assert=require('node:assert/strict'),crypto=require('node:crypto');
const office=fs.readFileSync(require('node:path').join(__dirname,'office.js'),'utf8');
const sessions=fs.readFileSync(require('node:path').join(__dirname,'sessions.js'),'utf8');
function between(source,start,end){const first=source.indexOf(start),last=source.indexOf(end,first);assert.ok(first>=0&&last>first,`actual source extraction ${start}`);return source.slice(first,last);}
const production={
 helper:between(office,'  function invalidateProfileTranscript(){','  function inspect('),
 reader:between(sessions,'  const transcriptCache=new Map();','  function valid(value)'),
 setup:between(office,"    const previousBody=selected===actor.id?$('agent-detail').querySelector('.session-output pre'):null;",'    if(manual)selectedPinned=true;'),
 output:between(office,"    if(actor.id.startsWith('session-')){",'    if(manual){')
};
function harness(){
 let now=Date.parse('2026-10-20T00:00:00Z');const epoch=now;class Clock extends Date{static now(){return now;}}
 class Element{
  constructor(tag,cls='',text=''){this.tagName=tag;this.className=cls;this.textContent=text;this.children=[];this.parentElement=null;this.isConnected=false;this.scrollTop=0;this.clientHeight=0;this.scrollHeight=0;}
  connect(value){this.isConnected=value;for(const child of this.children)child.connect(value);}
  append(...children){for(const child of children){if(child.parentElement){const old=child.parentElement.children;old.splice(old.indexOf(child),1);}child.parentElement=this;this.children.push(child);child.connect(this.isConnected);}}
  replaceChildren(){for(const child of this.children){child.connect(false);child.parentElement=null;}this.children=[];}
  querySelector(selector){for(const child of this.children){if(selector==='h4'&&child.tagName==='h4'||selector==='pre'&&child.tagName==='pre')return child;if(selector==='.session-output pre'&&child.className==='session-output')return child.querySelector('pre');const found=child.querySelector(selector);if(found)return found;}return null;}
 }
 const detail=new Element('div');detail.connect(true);
 const requests=[],stamp=new Date(now).toISOString(),id='a'.repeat(32),metadata={entries:[{id,kind:'session',updatedAt:stamp,transcriptRevision:'unchanged-revision',transcriptLive:true}],token:'offline-fixture-only'};
 const actor={id:`session-${id}`,sourceId:id,provider:'Codex',updatedAt:stamp,transcriptRevision:'unchanged-revision',transcriptLive:true};const actors=new Map([[actor.id,{data:actor}]]);
 const context=vm.createContext({Map,Date:Clock,Number,AbortSignal,Promise,data:metadata,selected:null,transcriptGeneration:0,transcriptPending:null,profileSourceKey:null,activeFloor:'all',actors,$:()=>detail,node:(tag,cls,text)=>new Element(tag,cls,text),window:{LocalSessions:{}},fetch:(url,options)=>new Promise((resolve,reject)=>requests.push({url,options,resolve,reject,started:now-epoch}))});
 vm.runInContext(production.reader+'\nglobalThis.productionTranscript=transcript;',context);
 context.window.LocalSessions.transcript=context.productionTranscript;
 // Execute the exact actual inspector generation setup and complete session-output
 // block. No replacement pending/helper logic and no copied reader implementation.
 vm.runInContext(production.helper+'globalThis.invalidate=invalidateProfileTranscript;globalThis.inspectOutput=function(actor,manual=false){'+production.setup+"$('agent-detail').replaceChildren();"+production.output+'};',context);
 return {requests,detail,actor,metadata,actors,context,inspect:(manual=false)=>context.inspectOutput(actor,manual),advance(ms){now+=ms;},async respond(index,text){requests[index].resolve({ok:true,json:async()=>({available:true,live:true,updatedAt:stamp,entries:[{at:stamp,speaker:'Assistant',text}]})});await new Promise(setImmediate);await new Promise(setImmediate);},body:()=>detail.querySelector('.session-output pre')};
}

test('ordinary profile refreshes display a slow valid Unicode response',async()=>{
 const h=harness(),text='🧪'.repeat(3000);h.inspect();const original=h.body();h.advance(4000);h.inspect();assert.equal(h.body(),original);assert.equal(h.requests.length,1);
 await h.respond(0,text);assert.ok(h.body().textContent.includes(text));
});
test('new revision rejects old output without releasing a newer pending read',async()=>{
 const h=harness();h.inspect();h.advance(4000);h.actor.transcriptRevision='next';h.inspect();await h.respond(0,'Obsolete output');h.inspect();assert.equal(h.requests.length,2);await h.respond(1,'Current revision');assert.match(h.body().textContent,/Current revision/);assert.doesNotMatch(h.body().textContent,/Obsolete/);
});
test('explicitly selecting the same profile preserves newer-response precedence',async()=>{
 const h=harness();h.inspect();h.advance(4000);h.inspect(true);await h.respond(1,'New selection');await h.respond(0,'Old selection');assert.match(h.body().textContent,/New selection/);assert.doesNotMatch(h.body().textContent,/Old selection/);
});
test('selecting another session cannot display the previous private output',async()=>{
 const h=harness();h.inspect();const firstBody=h.body();h.actor={...h.actor,id:'session-'+ 'b'.repeat(32),sourceId:'b'.repeat(32)};h.metadata.entries.push({...h.metadata.entries[0],id:h.actor.sourceId});h.actors.set(h.actor.id,{data:h.actor});h.context.inspectOutput(h.actor,true);await h.respond(0,'Previous owner');await h.respond(1,'Current owner');assert.doesNotMatch(h.body().textContent,/Previous owner/);assert.match(h.body().textContent,/Current owner/);assert.doesNotMatch(firstBody.textContent,/Previous owner/);
});
test('removed actor or cleared floor invalidates pending profile content',async()=>{
 for(const mode of ['remove','floor']){const h=harness();h.inspect();if(mode==='remove')h.actors.delete(h.actor.id);else{h.context.activeFloor='another';h.context.invalidate();}await h.respond(0,'Obsolete private response');assert.doesNotMatch(h.body().textContent,/Obsolete private response/);}
});
test('unavailable profile read releases its slot for an ordinary refresh',async()=>{
 const h=harness();h.inspect();h.requests[0].reject(new Error('offline'));await new Promise(setImmediate);await new Promise(setImmediate);assert.match(h.body().textContent,/reader unavailable/);h.advance(4000);h.inspect();await h.respond(1,'Recovered profile');assert.match(h.body().textContent,/Recovered profile/);
});
test('live profile output preserves a manually scrolled position',async()=>{
 const h=harness();h.inspect();await h.respond(0,'First output');h.body().clientHeight=50;h.body().scrollHeight=500;h.body().scrollTop=40;h.advance(4000);h.inspect();await h.respond(1,'Updated output');assert.equal(h.body().scrollTop,40);assert.match(h.body().textContent,/Updated output/);
});
