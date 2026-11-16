const test=require('node:test'),assert=require('node:assert/strict');
const {create,SILENCE_MS}=require('./voice-input.js');
function harness(){
  const captures=[],texts=[],states=[],timers=new Map();let sent=0,accept=true,now=0,next=0,autoEnd=true;
  const setTimer=(fn,delay)=>{timers.set(++next,{fn,at:now+delay});return next;},clearTimer=id=>timers.delete(id);
  function advance(ms){const target=now+ms;for(;;){const entry=[...timers].filter(([,t])=>t.at<=target).sort((a,b)=>a[1].at-b[1].at)[0];if(!entry)break;now=entry[1].at;timers.delete(entry[0]);entry[1].fn();}now=target;}
  class Recognition{constructor(){captures.push(this);}start(){}stop(){this.stopped=true;if(autoEnd)this.onend();}abort(){this.aborted=true;}}
  const voice=create({Recognition,language:'en-PH',setTimer,clearTimer,onText:text=>{texts.push(text);return accept;},onState:(...state)=>states.push(state),onComplete:()=>sent++});
  function result(capture,text,final=true,index=0){const row=[{transcript:text}];row.isFinal=final;capture.rows??=[];capture.rows[index]=row;capture.onresult({resultIndex:index,results:capture.rows});}
  return {voice,captures,texts,states,result,advance,timers,get sent(){return sent;},reject:()=>{accept=false;},deferStop:()=>{autoEnd=false;}};
}

test('continuous capture waits a full five seconds after final text, then sends exactly once',()=>{
  const h=harness();h.voice.start();const c=h.captures[0];assert.equal(c.lang,'en-PH');assert.equal(c.continuous,true);assert.equal(SILENCE_MS,5000);
  h.result(c,'Review the',false);assert.deepEqual(h.texts,[]);assert.match(h.states.at(-1)[1],/Hearing: Review the/);
  h.result(c,'Review the changes');h.result(c,'Review the changes');assert.deepEqual(h.texts,['Review the changes']);
  h.advance(4999);assert.equal(h.sent,0);h.advance(1);assert.equal(h.sent,1);c.onend();assert.equal(h.sent,1);assert.equal(h.timers.size,0);
});
test('short pauses and resumed speech extend listening and include later phrases',()=>{
  const h=harness();h.voice.start();const c=h.captures[0];h.result(c,'Review this');h.advance(4000);c.onspeechstart();
  h.advance(9000);assert.equal(h.sent,0,'active speech must not hit an old inactivity timer');
  h.result(c,'and explain the risks',true,1);c.onspeechend();h.advance(4999);assert.equal(h.sent,0);h.advance(1);
  assert.equal(h.sent,1);assert.deepEqual(h.texts,['Review this','and explain the risks']);
});
test('browser end at a short pause restarts recognition without sending or resetting the silence deadline',()=>{
  const h=harness();h.voice.start();const c=h.captures[0];h.result(c,'First phrase');h.advance(1000);c.onend();assert.equal(h.sent,0);
  h.advance(150);const resumed=h.captures[1];assert.ok(resumed);c.onend();h.result(c,'Late old result');assert.deepEqual(h.texts,['First phrase']);
  resumed.onspeechstart();h.result(resumed,'second phrase');resumed.onspeechend();h.advance(4999);assert.equal(h.sent,0);h.advance(1);
  assert.equal(h.sent,1);assert.deepEqual(h.texts,['First phrase','second phrase']);
});
test('close/cancel clears silence and restart timers and ignores late callbacks',()=>{
  for(const restart of [false,true]){const h=harness();h.voice.start();const c=h.captures[0];h.result(c,'Draft');if(restart)c.onend();h.voice.cancel();h.advance(20000);h.result(c,'Unwanted');c.onend();assert.equal(h.sent,0);assert.equal(h.timers.size,0);assert.equal(h.captures.length,1);}
});
test('permission, network and no-speech errors never send recognized partial commands',()=>{
  for(const error of ['not-allowed','service-not-allowed','network','no-speech']){const h=harness();h.voice.start();const c=h.captures[0];h.result(c,'Partial');c.onerror({error});c.onend();h.advance(20000);assert.equal(h.sent,0);assert.equal(c.aborted,true);assert.equal(h.timers.size,0);}
});
test('interim-only or oversized speech never automatically sends',()=>{
  const h=harness();h.voice.start();h.result(h.captures[0],'Interim only',false);h.advance(5000);assert.equal(h.sent,0);
  h.voice.start();h.reject();h.result(h.captures[1],'Too long');h.advance(5000);assert.equal(h.sent,0);
});
test('an engine ending with unfinished speech never sends an earlier finalized fragment',()=>{
  const h=harness();h.voice.start();const c=h.captures[0];h.result(c,'Final fragment');h.result(c,'unfinished continuation',false,1);c.onend();h.advance(20000);assert.equal(h.sent,0);assert.equal(h.captures.length,1);assert.match(h.states.at(-1)[1],/not finalized/);
});
test('finish explicitly flushes final recognition and bounds a missing completion event',()=>{
  const h=harness();h.deferStop();h.voice.start();h.voice.start();assert.equal(h.captures.length,1);const c=h.captures[0];h.voice.stop();assert.equal(c.stopped,true);
  h.result(c,'Final command');c.onend();assert.equal(h.sent,1);h.advance(10000);assert.equal(h.sent,1);
  h.voice.start();h.result(h.captures[1],'Unfinished');h.voice.stop();h.advance(3000);assert.equal(h.sent,1);assert.match(h.states.at(-1)[1],/did not finish/);
});
test('rapid browser termination and start failure stop safely without a restart loop',()=>{
  const h=harness();h.voice.start();for(let i=0;i<4;i++){h.captures[i].onend();h.advance(150);}assert.equal(h.captures.length,4);assert.equal(h.sent,0);assert.equal(h.timers.size,0);assert.match(h.states.at(-1)[1],/ended repeatedly/);
  const states=[];class Broken{start(){throw Error('fixture');}}
  const voice=create({Recognition:Broken,onText:()=>{},onState:(...s)=>states.push(s)});voice.start();assert.equal(states.at(-1)[0],false);assert.match(states.at(-1)[1],/could not start/);
});
test('unsupported browsers keep voice unavailable without attempting recognition',()=>{
  const voice=create({onText:()=>assert.fail('Unexpected transcript'),onState:()=>{}});assert.equal(voice.supported,false);voice.start();voice.stop();voice.cancel();
});
