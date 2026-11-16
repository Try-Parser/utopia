const fs=require('node:fs'),vm=require('node:vm'),test=require('node:test'),assert=require('node:assert/strict'),crypto=require('node:crypto');
const source=fs.readFileSync(require('node:path').join(__dirname,'live.js'),'utf8'),end=source.indexOf('/* Real native tasks.');assert.ok(end>0);const production=source.slice(0,end);
function harness(){
 const clock={wall:100000,mono:0},sources=[],intervals=[],events=new Map();let errors=0,received=0;
 class WallClock{static now(){return clock.wall;}}
 class Source{constructor(url){this.url=url;this.handlers=new Map();this.closed=false;sources.push(this);}addEventListener(kind,fn){this.handlers.set(kind,fn);}close(){this.closed=true;}emit(kind,data){this.handlers.get(kind)?.({data:JSON.stringify(data)});}}
 const window={addEventListener:(kind,fn)=>events.set(kind,fn)},context=vm.createContext({window,Date:WallClock,performance:{now:()=>clock.mono},EventSource:Source,Map,JSON,setInterval:(fn,ms)=>intervals.push({fn,ms})});vm.runInContext(production,context);
 const unsubscribe=window.LiveFeed.subscribe('sessions',()=>{received++;return true;},()=>errors++);sources[0].emit('sessions',{fixture:true});
 return {clock,sources,intervals,events,feed:window.LiveFeed,unsubscribe,get errors(){return errors;},get received(){return received;},tick:()=>intervals[0].fn(),productionHash:crypto.createHash('sha256').update(production).digest('hex')};
}

test('a wall adjustment cannot reconnect a fresh healthy stream',()=>{const h=harness();h.clock.wall+=20000;h.clock.mono+=1;h.tick();assert.equal(h.sources.length,1);assert.equal(h.errors,0);assert.equal(h.feed.healthy(),true);});
test('genuine staleness reconnects despite a backward wall adjustment',()=>{const h=harness();h.clock.wall-=20000;h.clock.mono=12001;h.tick();assert.equal(h.sources.length,2);assert.equal(h.sources[0].closed,true);assert.equal(h.errors,1);assert.equal(h.feed.healthy(),false);});
test('a heartbeat renews the unchanged twelve-second stale deadline',()=>{const h=harness();assert.equal(h.intervals[0].ms,1000);h.clock.mono=11000;h.sources[0].emit('heartbeat',{});h.clock.mono=22999;h.tick();assert.equal(h.sources.length,1);h.clock.mono=23001;h.tick();assert.equal(h.sources.length,2);});
test('native connection errors still clear cached data and notify immediately',()=>{const h=harness();h.sources[0].onerror();assert.equal(h.errors,1);assert.equal(h.feed.healthy(),false);let cached=0;h.feed.subscribe('sessions',()=>{cached++;return true;},()=>{});assert.equal(cached,0);assert.equal(h.sources.length,1,'native EventSource retains responsibility for its normal automatic retry');});
test('page hide closes and clears, and page show opens a fresh source',()=>{const h=harness();h.events.get('pagehide')();assert.equal(h.sources[0].closed,true);assert.equal(h.feed.healthy(),false);assert.equal(h.errors,1);h.events.get('pageshow')();assert.equal(h.sources.length,2);h.sources[1].emit('sessions',{fixture:true});assert.equal(h.received,2);assert.equal(h.feed.healthy(),true);h.unsubscribe();assert.equal(h.sources[1].closed,true);assert.equal(h.feed.healthy(),false);});
