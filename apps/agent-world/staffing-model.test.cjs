const {test}=require('node:test'),assert=require('node:assert/strict'),O=require('./office-model.js'),M=require('./game-model.js');
const sessions={entries:[],handoffs:[]},runner={workspace:'Runner',workspaceId:'a'.repeat(32),token:'fixture-token',jobs:[]};
const job=(id,status='running',role='builder')=>({id:String(id).padStart(32,'0'),status,role,provider:'fixture',providerLabel:'Fixture CLI',title:'Actual mission '+id,activity:'Actual activity',action:'coding',createdAt:'2026-10-20T00:00:00Z',events:[]});
const source=live=>O.project(sessions,live).actors;
function assign(pool,jobs,floor='all',extra={}){const live={...runner,...extra,jobs};return pool.project(source(live),live,floor);}
test('six uniquely authored standby humans and robots are visual only and have no computers',()=>{
 const pool=O.createStaffing();assert.equal(pool.project([],runner,'all',false).length,0);
 assert.equal(assign(O.createStaffing(),[],'all',{token:'',enabled:false,providers:[]}).length,6,'valid disabled runner still has standby employees');
 const people=assign(pool,[]);assert.equal(people.length,6);assert.ok(people.every(a=>a.npc&&a.provider==='Standby NPC'&&!a.working&&!a.role&&!a.taskLabel&&!a.recentEvents.length));
 assert.equal(new Set(people.map(a=>a.employeeId)).size,6);assert.equal(new Set(people.map(a=>a.employeeName)).size,6);
 function profile(id){let h=2166136261;for(const c of `cast:${id}`)h=Math.imul(h^c.charCodeAt(0),16777619)>>>0;return h%6;}
 assert.deepEqual(people.map(a=>profile(a.appearanceKey)),[0,1,2,3,4,5],'exact six cast profiles include all3humans and3robots');
 assert.deepEqual(O.project(sessions,runner).actors,[]);assert.equal(O.projectFloors(sessions,runner).reduce((n,f)=>n+f.count,0),0);
 const homes=O.assignWorkstations(people,[]),geometry=O.layout(people,homes);assert.equal(homes.length,O.layout().stations.length);assert.ok(homes.every(s=>!s.occupant));M.configure(geometry);
 const seated=O.sceneActors(people,homes,M.free,geometry);assert.equal(new Set(seated.map(a=>a.cafeSeat.key)).size,6);assert.deepEqual([0,1,2].map(group=>seated.filter(a=>a.cafeSeat.group===group).length),[2,2,2],'baseline NPCs spread in opposite pairs across all3tables');assert.ok(seated.every(a=>!a.station&&O.canRoam(a)&&M.free(a.cafeSeat.point.x,a.cafeSeat.point.y)));for(const actor of seated)assert.ok(M.path(geometry.entrance.point,actor.cafeSeat.point).length,'every preferred NPC chair is reachable through actual collision geometry');
 const rooms=O.roomOccupancy(seated.map(a=>({id:a.id,...a.cafeSeat.point})),geometry);assert.equal(rooms.find(r=>r.id==='cafe').count,6);assert.equal(rooms.filter(r=>r.lit).length,1);M.configure(null);
});
test('actual jobs consume one employee without changing provider/source, terminal releases same look',()=>{
 const pool=O.createStaffing(),npc=assign(pool,[])[0],work=job(1),people=assign(pool,[work]),actual=people.find(a=>a.id==='job-'+work.id);
 assert.equal(people.length,6);assert.equal(people.filter(a=>a.npc).length,5);assert.equal(actual.employeeId,npc.employeeId);assert.equal(actual.appearanceKey,npc.appearanceKey);assert.equal(actual.sourceId,work.id);assert.equal(actual.provider,'Fixture CLI');assert.equal(actual.role,'builder');assert.equal(actual.taskLabel,work.title);assert.equal(actual.npc,undefined);
 const repeated=assign(pool,[{...work,role:'qa',action:'testing'}]).find(a=>!a.npc);assert.equal(repeated.employeeId,npc.employeeId);assert.equal(repeated.role,'qa');assert.equal(repeated.appearanceKey,npc.appearanceKey);
 for(const status of ['completed','failed','cancelled','timed-out','interrupted']){const done=assign(pool,[{...work,status}]);assert.equal(done.length,6);assert.ok(done.every(a=>a.npc));assert.equal(done.find(a=>a.employeeId===npc.employeeId).appearanceKey,npc.appearanceKey);}
});
test('queued and starting jobs wait in conference and running jobs follow actual department',()=>{
 const pool=O.createStaffing();for(const status of ['queued','starting','running']){const people=assign(pool,[{...job(1,status,'qa'),action:'command',activity:'Using terminal'}]),homes=O.assignWorkstations(people,[]),g=O.layout(people,homes);M.configure(g);const actual=O.sceneActors(people,homes,M.free,g).find(a=>!a.npc);assert.equal(!!actual.conferenceSeat,status!=='running');assert.equal(actual.cafeSeat,null);assert.equal(actual.station.role,'qa');assert.deepEqual(O.destination(actual,0,g),status==='running'?actual.station.point:actual.conferenceSeat.point);}M.configure(null);
});
test('off-floor snapshots preserve bindings, release terminal work and never duplicate reserves',()=>{
 const pool=O.createStaffing(),work=job(1),first=assign(pool,[work]).find(a=>!a.npc),foreign='project:'+'b'.repeat(32),live={...runner,jobs:[work]};
 assert.deepEqual(pool.project([],live,foreign),[]);assert.equal(assign(pool,[work],'project:'+runner.workspaceId).find(a=>!a.npc).employeeId,first.employeeId);
 assert.deepEqual(pool.project([],{...runner,jobs:[{...work,status:'completed'}]},foreign),[]);assert.equal(assign(pool,[]).filter(a=>a.npc).length,6);
 const again=assign(pool,[job(2)]).find(a=>!a.npc);assert.equal(again.employeeId,first.employeeId);
 assert.equal(assign(pool,[],'all',{token:''}).length,5,'unavailable inventory cannot pretend reserved employee is free');const outage={jobs:[],workspace:'',token:''};assert.deepEqual(pool.project([],outage,'unassigned'),[],'failed reader cannot move reserves to Unassigned');assert.equal(pool.project([],outage,'project:'+runner.workspaceId).length,5,'original runner floor retains only genuinely free reserves during outage');assert.equal(assign(pool,[job(2)]).find(a=>!a.npc).employeeId,again.employeeId);
});
test('greater parallelism uses ordinary real actors without changing their identity mid-mission',()=>{
 const pool=O.createStaffing(),jobs=Array.from({length:8},(_,i)=>job(i+1)),people=assign(pool,jobs);assert.equal(people.length,8);assert.equal(people.filter(a=>a.employeeId).length,6);assert.equal(people.filter(a=>a.npc).length,0);
 const owners=Object.fromEntries(people.map(a=>[a.sourceId,a.employeeId||null]));assert.deepEqual(Object.fromEntries(assign(pool,[...jobs].reverse()).map(a=>[a.sourceId,a.employeeId||null])),owners);
 const updated=assign(pool,[{...jobs[0],status:'completed'},...jobs.slice(1)]);assert.equal(updated.filter(a=>a.npc).length,1);assert.equal(updated.find(a=>a.sourceId===jobs[6].id).employeeId,undefined,'overflow worker keeps its own established appearance');
 const next=assign(pool,[...jobs.slice(1),job(9)]);assert.equal(next.find(a=>a.sourceId===job(9).id).employeeId,owners[jobs[0].id]);assert.ok(next.filter(a=>a.employeeId).length<=6);
});

test('preferred NPC cafe seats never evict an existing real idle employee',()=>{
 const real={id:'session-real',sourceId:'real',role:'qa',provider:'Actual fixture',state:'adapter-idle',working:false},homes=O.assignWorkstations([real],[]),g=O.layout([real],homes);M.configure(g);const previous=O.sceneActors([real],homes,M.free,g);assert.equal(previous[0].cafeSeat.key,'cafe:0:0');
 const pool=O.createStaffing(),people=pool.project([real],runner),newHomes=O.assignWorkstations(people,[],homes),geometry=O.layout(people,newHomes);M.configure(geometry);const after=O.sceneActors(people,newHomes,M.free,geometry,previous);assert.equal(after.find(a=>!a.npc).cafeSeat.key,'cafe:0:0');assert.equal(new Set(after.map(a=>a.cafeSeat.key)).size,7);assert.ok(after.filter(a=>a.npc).every(a=>!a.station));M.configure(null);
});
