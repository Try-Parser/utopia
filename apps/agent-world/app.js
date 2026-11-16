/* Utopia Cyberworld UI. Untrusted text is rendered only through textContent. */
'use strict';
const E = window.AgentWorld;
const L = window.LiveAgents;
const S = window.LocalSessions;
const $ = id => document.getElementById(id);
const VIEW_STORAGE='agent-world.office-view.v1';
const ANGLE_STORAGE='agent-world.office-angle.v1';
const ELEVATION_STORAGE='agent-world.office-elevation.v1';
const GRAPHICS_STORAGE='agent-world.graphics.v1',GRAPHICS_STYLES=['illustrated','polished','pixel','low-poly'];
// Always start with every discovered project. Filters last only for this visit.
let projectFloor='all',rememberedFloor=null,floorOptions=[];
const REFERENCE_CAMERA={yaw:290,elevation:35};
let officeGraphics='polished';
try{const saved=localStorage.getItem(GRAPHICS_STORAGE);if(GRAPHICS_STYLES.includes(saved))officeGraphics=saved;}catch(_){/* Preferences remain usable in memory when storage is blocked. */}
const state={missions:[],events:[],paused:false};
let storageAvailable=true;
let officeView='isometric';
let officeAngle=REFERENCE_CAMERA.yaw;
let officeElevation=REFERENCE_CAMERA.elevation;
try{const saved=localStorage.getItem(VIEW_STORAGE),storedAngle=localStorage.getItem(ANGLE_STORAGE),angle=Number(storedAngle),storedElevation=localStorage.getItem(ELEVATION_STORAGE),elevation=Number(storedElevation);if(['isometric','top-down'].includes(saved))officeView=saved;if(storedAngle!==null&&Number.isFinite(angle)&&angle>=0&&angle<360)officeAngle=angle;if(storedElevation!==null&&Number.isFinite(elevation)&&elevation>=15&&elevation<=70)officeElevation=elevation;}catch(_){storageAvailable=false;}
// An explicit reference link opens the rebuilt native scene without replacing saved preferences.
if(new URLSearchParams(window.location.search).get('office')==='reference'){
  officeView='isometric';officeGraphics='polished';officeAngle=REFERENCE_CAMERA.yaw;officeElevation=REFERENCE_CAMERA.elevation;
}
let officeCameraPending=false,officeCameraManual=false,cameraRevision=0,cameraScale=1,cameraX=0,cameraY=0;
let mode = 'office', selected = 'planner', observed = [], observedMessage = 'Connecting to the local checkpoint reader…', pollGeneration = 0;
function node(tag, className, text) { const n = document.createElement(tag); if (className) n.className = className; if (text !== undefined) n.textContent = text; return n; }
const codexHelp=node('p','connection-help');codexHelp.id='codex-activity-help';codexHelp.hidden=true;$('office-sidebar').querySelector('.sidebar-body').prepend(codexHelp);
function announce(text) { $('announcement').textContent = text; }
function renderCrew(){document.body.dataset.mode='office';$('office-characters').hidden=false;$('office-roster').hidden=false;$('office-hud').hidden=false;$('crew-title').textContent='Employee profile';$('team-close').textContent='Close profile';}
function renderMissions(sessions=S.get(),live=L.get()) {
  const target = $('missions');
  $('local-section').hidden=mode!=='office'; $('checkpoint-section').hidden=mode!=='office'||projectFloor!=='all';
  if(mode==='office') {
    L.renderMissions(target,live); S.renderMissions($('local-missions'),sessions);
    $('board-label').textContent=projectFloor==='all'?'ALL PROJECTS':rememberedFloor?.label||'PROJECT FLOOR'; $('mission-count').textContent=String(live.jobs.length); $('local-count').textContent=String(S.count(sessions));
    const checkpoints=$('checkpoint-list'); checkpoints.replaceChildren();
    if(!observed.length)checkpoints.append(node('div','empty',observedMessage));
    for(const run of observed){const card=node('article','checkpoint-card'); card.append(node('strong','',run.name),node('span','mission-meta',`${run.phase} / ${run.tier} / ${new Date(run.updatedAt).toLocaleString()}`),node('span','status',run.stale?'Stale checkpoint':run.status));checkpoints.append(card);}
    return;
  }
}
function renderActivity(sessions=S.get(),live=L.get()) {
  const list = $('activity'); list.replaceChildren();
  if(mode==='office') {
    L.renderActivity(list,live);
    const entries=sessions.entries.filter(e=>['event-working','event-waiting','adapter-working','adapter-waiting'].includes(e.status)).slice(0,24);
    const events=entries.flatMap(e=>(e.recentEvents||[]).map(event=>({...event,provider:e.provider,session:e.label}))).sort((a,b)=>Date.parse(b.at)-Date.parse(a.at)).slice(0,24);
    for(const event of events.reverse())list.prepend(node('li','activity-event',`${new Date(event.at).toLocaleTimeString()} · ${event.session} · ${event.label}`));
    for(const e of entries.filter(e=>!e.recentEvents?.length).reverse())list.prepend(node('li','activity-event',`${e.provider} · ${e.workspace} · ${e.taskLabel||e.action||e.status} · ${new Date(e.updatedAt).toLocaleTimeString()}`));
    for(const e of (sessions.handoffs||[]).slice(-8).reverse())list.prepend(node('li','activity-event',`Reported handoff / ${e.fromRole} → ${e.toRole} / ${e.taskRef.slice(0,8)}`));
    for(const warning of S.get().warnings)list.prepend(node('li','empty',warning));
    if(!entries.length&&!(sessions.handoffs||[]).length)list.prepend(node('li','empty','No current local session task or tool events are visible on this floor. Open processes may be idle; workers appear when a linked session reports activity.'));
    return;
  }
}
function renderFloors(sessions,live){
  floorOptions=window.OfficeWorld.projectFloors(sessions,live);
  const current=floorOptions.find(f=>f.key===projectFloor);if(current)rememberedFloor=current;
  if(projectFloor!=='all'&&!current)floorOptions.push({...rememberedFloor,key:projectFloor,label:rememberedFloor?.label||'Selected project',count:0});
  const choices=[{key:'all',label:'All projects',count:floorOptions.reduce((sum,f)=>sum+f.count,0)},...floorOptions],select=$('project-floor');
  if([...select.options].map(o=>o.value).join('|')!==choices.map(f=>f.key).join('|'))select.replaceChildren(...choices.map(f=>{const option=node('option','');option.value=f.key;return option;}));
  choices.forEach((f,index)=>{const text=`${f.label} · ${f.count}`;if(select.options[index].textContent!==text)select.options[index].textContent=text;});select.value=projectFloor;
  select.disabled=choices.length===1;
  $('project-show-all').hidden=projectFloor==='all';
  const status=projectFloor==='all'?`${choices[0].count} workers across ${floorOptions.length} project floors.`:`${rememberedFloor?.label||'Saved project'}: ${current?.count||0} workers. Questions from all floors remain in the conference inbox.`;
  if($('project-floor-status').textContent!==status)$('project-floor-status').textContent=status;
}
function selectProjectFloor(key){
  if(key!=='all'&&!floorOptions.some(f=>f.key===key))return;
  projectFloor=key;rememberedFloor=floorOptions.find(f=>f.key===key)||null;
  render();announce(key==='all'?'Showing all project floors.':`Showing ${rememberedFloor.label} project floor.`);
}
$('project-floor').addEventListener('change',event=>selectProjectFloor(event.target.value));
$('project-show-all').addEventListener('click',()=>{selectProjectFloor('all');$('project-floor').focus({preventScroll:true});});
function render() {
  window.CommandConsole?.update();
  renderFloors(S.get(),L.get());
  const scoped=window.OfficeWorld.scopeFloor(projectFloor,S.get(),L.get());
  renderCrew(); renderMissions(scoped.sessions,scoped.live); renderActivity(scoped.sessions,scoped.live);
  window.OfficeWorldView.setGraphicsStyle(officeGraphics);
  window.OfficeWorldView.sync(mode,scoped.sessions,scoped.live,state,projectFloor,{live:L.get(),ready:L.ready()});
  document.body.dataset.graphicsStyle=officeGraphics;
  $('graphics-style').value=officeGraphics;
  const graphicsFallback=!window.Office3D?.available||window.Office3D.diagnostics().contextLost||officeView==='top-down';
  $('graphics-fallback').hidden=!graphicsFallback||!['polished','low-poly'].includes(officeGraphics);
  window.ConferenceInbox.sync();
  window.OfficeResults.sync();
  if(mode==='office'&&officeCameraPending&&!officeCameraManual&&$('world').classList.contains('zoomed')&&window.OfficeWorldView.getState().length)focusOfficeCamera();
  window.ComputerScreens.sync(mode,scoped.live,scoped.sessions,state,projectFloor,{sessions:S.get(),live:L.get()});

  $('camera-view').value=officeView;
  $('camera-angle').value=`${Math.round(officeAngle)}°`;
  $('camera-elevation').value=`${officeView==='top-down'?90:Math.round(officeElevation)}°`;
  if(!storageAvailable)$('storage-note').textContent='Browser storage unavailable. View choices last only for this visit.';
  $('connection-health').textContent=S.get().scannedAt?S.get().partial?'Live / partial':'Live':S.get().warnings.length?'Reader offline':'Connecting';
  const connected=scoped.sessions.entries.filter(e=>['running','event-working','event-waiting','adapter-working','adapter-waiting'].includes(e.status));
  const reporting=connected.filter(e=>e.action||e.taskLabel);
  const codexProcess=S.get().entries.some(e=>e.provider==='Codex'&&e.kind==='process'&&e.status==='running');
  const codexEvents=S.get().entries.some(e=>e.provider==='Codex'&&e.kind==='session'&&['event-working','event-waiting','adapter-working','adapter-waiting','adapter-idle'].includes(e.status));
  codexHelp.hidden=!codexProcess||codexEvents;
  if(!codexHelp.hidden)codexHelp.textContent='Codex is running, but no session activity has reached the office. In Codex, open /hooks and review or trust the Utopia Cyberworld hooks, then start or resume a session. Until events arrive, the office cannot show that worker’s task.';
  $('activity-connection').textContent=`${connected.length} local sessions/processes · ${reporting.length} reporting activity${S.get().partial?' · partial inventory':''}`;
  $('mobile-flow-count').textContent=`${reporting.length} active reports`;
  $('world-title').textContent=projectFloor==='all'?'The living office':rememberedFloor?.label||'Project floor';$('world-count').textContent='AUTOMATIC';
  $('source-note').textContent=`${S.note()} ${L.get().enabled?'Native runner connected. '+L.get().workspace:L.get().warning} Claude live session events are read when available. Codex activity requires a trusted local hook or a fresh readable turn log. Recorded runs are read-only journal entries.`;
  $('world-status').textContent='Observing local agents';$('game-prompt').textContent='Automatic office / Select a coworker or computer to inspect their work';

}
async function pollObserved() {
  const generation = ++pollGeneration;
  try {
    const response = await fetch('/api/runs', { signal: AbortSignal.timeout(4000), cache: 'no-store' });
    if (!response.ok) throw new Error('Reader unavailable');
    const data = await response.json();
    if (!Array.isArray(data.runs) || data.runs.length > 100 || data.runs.some(r => !r || ['name', 'phase', 'tier', 'status', 'updatedAt'].some(k => typeof r[k] !== 'string') || !Number.isFinite(Date.parse(r.updatedAt)) || typeof r.stale !== 'boolean')) throw new Error('Invalid checkpoint response');
    if (generation !== pollGeneration || mode !== 'office') return;
    observed = data.runs; observedMessage = `${observed.length} recorded runs. ${data.unreadable || 0} unreadable checkpoint(s). Per-agent actions and completion percentages are unknown.`;
  } catch (_) {
    if (generation !== pollGeneration || mode !== 'office') return;
    observed = []; observedMessage = 'Checkpoint reader unavailable. Start scripts/agent_world.py locally, then return to Live workspace. No live activity is inferred.';
  }
  render();
}
function startOffice(){
  $('camera-view').querySelector('[value=isometric]').textContent=window.Office3D?.available?'3D office':'Isometric';
  if(!window.Office3D?.available)document.querySelector('.camera-hint').textContent='3D unavailable · Isometric view';
  window.addEventListener('office3dfallback',()=>{$('camera-view').querySelector('[value=isometric]').textContent='Isometric';render();announce('3D graphics unavailable. The office is using the isometric view. Refresh to retry 3D.');});
  window.OfficeWorldView.setView(officeView);
  window.OfficeWorldView.setAngle(officeAngle);
  window.OfficeWorldView.setElevation(officeElevation);
  L.activate(true,render);S.activate(true,render);pollObserved();render();setOfficeZoom(officePhone.matches,true);
}
$('graphics-style').addEventListener('change',event=>{
  officeGraphics=GRAPHICS_STYLES.includes(event.target.value)?event.target.value:'illustrated';
  render();
  const label=$('graphics-style').selectedOptions[0].textContent;
  $('graphics-state').textContent=`Graphics changed to ${label}.`;
  try{localStorage.setItem(GRAPHICS_STORAGE,officeGraphics);}catch(_){storageAvailable=false;}
});
$('camera-view').addEventListener('change',event=>{
  if(event.target.value==='reference'){
    officeView='isometric';officeAngle=REFERENCE_CAMERA.yaw;officeElevation=REFERENCE_CAMERA.elevation;
    window.OfficeWorldView.setView(officeView);window.OfficeWorldView.setAngle(officeAngle);window.OfficeWorldView.setElevation(officeElevation);
    render();setOfficeZoom(false);
    try{localStorage.setItem(VIEW_STORAGE,officeView);localStorage.setItem(ANGLE_STORAGE,String(officeAngle));localStorage.setItem(ELEVATION_STORAGE,String(officeElevation));}catch(_){storageAvailable=false;render();}
    announce('Reference office view.');return;
  }
  officeView=event.target.value;window.OfficeWorldView.setView(officeView);render();cameraRevision++;officeCameraManual=true;officeCameraPending=false;
  if($('world').classList.contains('zoomed'))focusOfficeCamera();
  try{localStorage.setItem(VIEW_STORAGE,officeView);}catch(_){storageAvailable=false;render();}
  announce(officeView==='top-down'?'Top-down office view.':window.Office3D?.available&&!window.Office3D.diagnostics().contextLost?'3D office view.':'Isometric office view.');
});
function rotateOffice(next,save=true){
  officeAngle=((Math.round(next)%360)+360)%360;window.OfficeWorldView.setAngle(officeAngle);render();cameraRevision++;officeCameraManual=true;officeCameraPending=false;
  if($('world').classList.contains('zoomed'))focusOfficeCamera();
  if(save)try{localStorage.setItem(ANGLE_STORAGE,String(officeAngle));}catch(_){storageAvailable=false;render();}
}
$('camera-left').addEventListener('click',()=>rotateOffice(officeAngle-30));
$('camera-right').addEventListener('click',()=>rotateOffice(officeAngle+30));
const feedButton=$('office-feed-toggle'),feed=$('office-sidebar');
$('team-toggle').before(feedButton);
feed.querySelector('.sidebar-body').append($('work-tray'),document.querySelector('.source-details'));
function setFeedOpen(open,moveFocus=true){if(open&&!$('team-panel').hidden)closeInspector(false);feed.classList.toggle('open',open);feedButton.setAttribute('aria-expanded',String(open));if(moveFocus)(open?$('office-sidebar-close'):feedButton).focus({preventScroll:true});}
feedButton.addEventListener('click',()=>setFeedOpen(true));
$('office-sidebar-close').addEventListener('click',()=>setFeedOpen(false));
document.addEventListener('keydown',event=>{if(event.key==='Escape'&&feed.classList.contains('open')&&!document.querySelector('dialog:modal')){event.preventDefault();setFeedOpen(false);}});
$('conference-focus').addEventListener('click',()=>{
  if(cameraScale===1)setOfficeZoom(true);
  const revision=++cameraRevision;officeCameraManual=true;officeCameraPending=false;
  requestAnimationFrame(()=>{const scene=window.OfficeWorldView.getSceneLayout(),room=window.OfficeWorldView.getLayout().conference;
    if(revision!==cameraRevision)return;
    const point=scene.project(room.x+room.width/2,room.y+room.height/2);
    centerOfficePoint(point,scene);
    announce('Conference room centered.');
  });
});
const cameraFloor=document.querySelector('svg.office');let cameraDrag=null;
cameraFloor.addEventListener('pointerdown',event=>{if(event.button!==0||mode!=='office')return;event.preventDefault();cameraDrag={id:event.pointerId,x:event.clientX,y:event.clientY,cameraX,cameraY,angle:officeAngle,elevation:officeElevation,mode:officeView==='top-down'||event.shiftKey?'pan':'orbit',moved:false};cameraFloor.setPointerCapture(event.pointerId);});
cameraFloor.addEventListener('pointermove',event=>{if(!cameraDrag||event.pointerId!==cameraDrag.id)return;const dx=event.clientX-cameraDrag.x,dy=event.clientY-cameraDrag.y;if(Math.hypot(dx,dy)<3&&!cameraDrag.moved)return;cameraDrag.moved=true;officeCameraManual=true;officeCameraPending=false;cameraRevision++;
  if(cameraDrag.mode==='pan'){cameraX=cameraDrag.cameraX+dx;cameraY=cameraDrag.cameraY+dy;applyOfficeCamera();return;}
  officeAngle=((Math.round((cameraDrag.angle+dx*.45)*10)/10%360)+360)%360;
  officeElevation=Math.max(15,Math.min(70,Math.round((cameraDrag.elevation-dy*.25)*10)/10));
  window.OfficeWorldView.setAngle(officeAngle);window.OfficeWorldView.setElevation(officeElevation);render();applyOfficeCamera();
});
for(const type of ['pointerup','pointercancel','lostpointercapture'])cameraFloor.addEventListener(type,event=>{if(!cameraDrag||event.pointerId!==cameraDrag.id)return;const dragged=cameraDrag;cameraDrag=null;if(dragged.mode==='orbit'&&dragged.moved)try{localStorage.setItem(ANGLE_STORAGE,String(officeAngle));localStorage.setItem(ELEVATION_STORAGE,String(officeElevation));}catch(_){storageAvailable=false;render();}});
let inspectedSession=null;
$('local-missions').addEventListener('click',event=>{
  const button=event.target.closest('[data-inspect]'); if(!button)return;
  const actor=Array.from(document.querySelectorAll('.office-character')).find(el=>el.dataset.office===`session-${button.dataset.inspect}`);
  if(actor){actor.click(); return;}
  const entry=S.get().entries.find(e=>e.id===button.dataset.inspect); if(!entry)return;
  inspectedSession=entry.id;
  $('session-record-title').textContent=entry.label;
  $('session-record-detail').textContent=`${entry.provider} / ${entry.status} / ${entry.workspace} / ${entry.evidence}`;
  $('session-record-dialog').showModal(); $('session-record-close').focus();
});
$('session-record-close').addEventListener('click',()=>$('session-record-dialog').close());
$('session-record-dialog').addEventListener('close',()=>{const button=Array.from($('local-missions').querySelectorAll('[data-inspect]')).find(el=>el.dataset.inspect===inspectedSession);(button||$('team-toggle')).focus(); inspectedSession=null;});
let inspectorReturn=null;
function showInspector(returnTo) {const taskTrigger=document.activeElement?.dataset?.flowAgent?document.activeElement:null,fromFeed=feed.classList.contains('open');if(fromFeed)setFeedOpen(false,false);inspectorReturn=fromFeed?feedButton:taskTrigger||returnTo||$('team-toggle');$('team-panel').hidden=false;document.querySelector('.workspace-grid').classList.add('inspector-open');$('team-toggle').setAttribute('aria-expanded','true');$('team-close').focus({preventScroll:true});}
function closeInspector(moveFocus=true) {$('team-panel').hidden=true;document.querySelector('.workspace-grid').classList.remove('inspector-open');$('team-toggle').setAttribute('aria-expanded','false');if(moveFocus){const currentSession=inspectorReturn?.dataset?.inspect?Array.from($('local-missions').querySelectorAll('[data-inspect]')).find(button=>button.dataset.inspect===inspectorReturn.dataset.inspect):null;const currentFlow=inspectorReturn?.dataset?.flowAgent?Array.from($('task-flow-list').querySelectorAll('[data-flow-agent]')).find(button=>button.dataset.flowAgent===inspectorReturn.dataset.flowAgent):null;(currentSession||currentFlow||inspectorReturn?.isConnected&&inspectorReturn||$('team-toggle')).focus({preventScroll:true});}}
$('team-toggle').addEventListener('click',()=>{$('team-panel').hidden?showInspector($('team-toggle')):closeInspector();});
$('team-close').addEventListener('click',closeInspector);
$('world').addEventListener('click',event=>{const actor=event.target.closest('.character');if(actor&&mode==='office')showInspector(actor);});
document.addEventListener('keydown',event=>{if(event.key==='Escape'&&!$('team-panel').hidden&&!document.querySelector('dialog:modal')){event.preventDefault();closeInspector();}});
function focusOfficeCamera() {
  const v=window.OfficeWorldView.getSceneLayout(),g=window.OfficeWorldView.getLayout(),crew=window.OfficeWorldView.getState(),actor=crew.find(a=>a.working)||crew[0],point=actor||g.breakout?.point||g.lobby(0),revision=cameraRevision;
  if(actor)officeCameraPending=false;
  requestAnimationFrame(()=>{if(revision!==cameraRevision||mode!=='office'||cameraScale===1||!v.project)return;centerOfficePoint(v.project(point.x,point.y),v);});
}
function applyOfficeCamera(){
  const floor=$('world'),viewport=floor.parentElement;
  cameraX=Math.max(-Math.max(0,(floor.clientWidth*cameraScale-viewport.clientWidth)/2),Math.min(Math.max(0,(floor.clientWidth*cameraScale-viewport.clientWidth)/2),cameraX));
  cameraY=Math.max(-Math.max(0,(floor.clientHeight*cameraScale-viewport.clientHeight)/2),Math.min(Math.max(0,(floor.clientHeight*cameraScale-viewport.clientHeight)/2),cameraY));
  floor.style.setProperty('--camera-scale',String(cameraScale));floor.style.setProperty('--camera-x',`${cameraX}px`);floor.style.setProperty('--camera-y',`${cameraY}px`);
  floor.classList.toggle('zoomed',cameraScale>1);$('zoom-level').textContent=`${Math.round(cameraScale*100)}%`;
  $('zoom-out').disabled=cameraScale<=1;$('zoom-in').disabled=cameraScale>=3.5;
  $('map-zoom').setAttribute('aria-pressed',String(cameraScale>1));$('map-zoom').textContent=cameraScale>1?'Whole office':'Closer view';
}
function centerOfficePoint(point,scene){
  const floor=$('world');cameraX=(.5-point.x/scene.width)*floor.clientWidth*cameraScale;cameraY=(.5-point.y/scene.height)*floor.clientHeight*cameraScale;applyOfficeCamera();
}
function zoomOffice(next,clientX,clientY){
  const scale=Math.max(1,Math.min(3.5,Math.round(next*100)/100));if(scale===cameraScale)return;
  const rect=$('world').parentElement.getBoundingClientRect(),x=(clientX??rect.left+rect.width/2)-rect.left-rect.width/2,y=(clientY??rect.top+rect.height/2)-rect.top-rect.height/2;
  cameraX=x-(x-cameraX)*scale/cameraScale;cameraY=y-(y-cameraY)*scale/cameraScale;cameraScale=scale;
  cameraRevision++;officeCameraManual=true;officeCameraPending=false;applyOfficeCamera();
}
function preferredCloseScale(){
  if(!officePhone.matches)return 2.2;
  const floor=$('world'),viewport=floor.parentElement;
  return Math.min(3.25,Math.max(2.2,Math.round(viewport.clientHeight*.73/Math.max(1,floor.clientHeight)*100)/100));
}
function setOfficeZoom(zoomed,automatic=false) {
  cameraRevision++;if(!automatic){officeCameraManual=true;officeCameraPending=false;}
  cameraScale=zoomed?preferredCloseScale():1;cameraX=0;cameraY=0;applyOfficeCamera();
  if(zoomed&&mode==='office'){officeCameraPending=automatic&&window.OfficeWorldView.getState().length===0;focusOfficeCamera();}
}
$('map-zoom').addEventListener('click',()=>setOfficeZoom(!$('world').classList.contains('zoomed')));
$('zoom-in').addEventListener('click',()=>zoomOffice(cameraScale*1.25));
$('zoom-out').addEventListener('click',()=>zoomOffice(cameraScale/1.25));
const officeViewport=$('world').parentElement;
officeViewport.addEventListener('wheel',event=>{if(mode!=='office')return;event.preventDefault();zoomOffice(cameraScale*(event.deltaY<0?1.12:1/1.12),event.clientX,event.clientY);},{passive:false});
$('world').addEventListener('keydown',event=>{if(event.key==='+'||event.key==='='){event.preventDefault();zoomOffice(cameraScale*1.25);}else if(event.key==='-'){event.preventDefault();zoomOffice(cameraScale/1.25);}else if(event.key==='0'){event.preventDefault();setOfficeZoom(false);}});
const officePhone=matchMedia('(max-width:560px)');officePhone.addEventListener('change',()=>{if(mode==='office'){officeCameraManual=false;setOfficeZoom(officePhone.matches,true);}});
let officeResizeFrame=0;
const officeResizeObserver=new ResizeObserver(()=>{if(officePhone.matches&&!officeCameraManual&&cameraScale>1){const scale=preferredCloseScale();if(scale!==cameraScale){cameraScale=scale;focusOfficeCamera();}}applyOfficeCamera();$('world').style.setProperty('--actor-scale',String(document.body.dataset.mode==='office'?Math.max(.44,Math.min(.64,$('world').clientWidth/(window.OfficeWorldView?.getSceneLayout().width||1280)*.98)):Math.max(.42,Math.min(1.2,$('world').clientWidth/1280))));});
officeResizeObserver.observe($('world'));officeResizeObserver.observe(officeViewport);
new ResizeObserver(()=>{if(!officeResizeFrame&&window.Office3D?.diagnostics?.().active)officeResizeFrame=requestAnimationFrame(()=>{officeResizeFrame=0;render();});}).observe(officeViewport);
let lastCameraFollow=0;
function followActiveWorker(now){
  requestAnimationFrame(followActiveWorker);
  if(now-lastCameraFollow<80||!officePhone.matches||officeCameraManual||cameraScale<=1||document.hidden)return;
  lastCameraFollow=now;
  const crew=window.OfficeWorldView.getState(),actor=crew.find(a=>a.awaitingHuman)||crew.find(a=>a.working),scene=window.OfficeWorldView.getSceneLayout();
  if(!actor||!scene.project)return;
  const point=scene.project(actor.x,actor.y),floor=$('world'),viewport=floor.parentElement;
  const onScreenX=viewport.clientWidth/2+cameraX+(point.x/scene.width-.5)*floor.clientWidth*cameraScale;
  const onScreenY=viewport.clientHeight/2+cameraY+(point.y/scene.height-.5)*floor.clientHeight*cameraScale;
  let moved=false;
  if(onScreenX<viewport.clientWidth*.35||onScreenX>viewport.clientWidth*.65){
    const target=(.5-point.x/scene.width)*floor.clientWidth*cameraScale;
    cameraX+=(target-cameraX)*.28;moved=true;
  }
  if(onScreenY<viewport.clientHeight*.35||onScreenY>viewport.clientHeight*.65){
    const target=(.5-point.y/scene.height)*floor.clientHeight*cameraScale;
    cameraY+=(target-cameraY)*.28;moved=true;
  }
  if(moved)applyOfficeCamera();
}
requestAnimationFrame(followActiveWorker);

startOffice();
setInterval(()=>{if(!document.hidden)pollObserved();},5000);

/* Wandering Skies: an original local fantasy-village score. No audio/model/network resources. */
(()=>{
  const menu=$('office-music'),button=$('music-toggle'),slider=$('music-volume');
  const Audio=window.AudioContext||window.webkitAudioContext,volumeKey='agent-world.music-volume.v1',choiceKey='agent-world.music-enabled.v1';
  const title='Wandering Skies',tempo=70,eighth=60/tempo/3,voiceLimit=96;
  const chords=[[62,66,69,73],[59,62,66,69],[55,59,62,69],[57,61,64,69],[64,67,71,74],[55,59,62,66],[62,66,69,76],[57,62,64,69]];
  const roots=[38,35,43,33,40,43,38,33],arp=[0,1,2,1,3,2];
  const flute=[[78,0,81,0,78,76],[74,0,78,0,76,74],[74,0,78,81,0,78],[76,0,73,0,71,69],[79,0,78,0,76,74],[74,0,78,0,81,78],[78,0,81,83,0,81],[76,0,74,0,73,0]];
  let context=null,master=null,tone=null,noise=null,timer=null,startTimer=null,suspendTimer=null,step=0,nextAt=0,scheduled=0;
  let wanted=true,starting=false,blocked=false,pageFrozen=false,generation=0,volume=25,message='',contextsCreated=0,gestureAttempted=false,unlockAttempts=0;
  const sources=new Map();
  try{wanted=localStorage.getItem(choiceKey)!=='off';const raw=localStorage.getItem(volumeKey),saved=Number(raw);if(raw!==null&&raw.trim()!==''&&Number.isFinite(saved)&&saved>=0&&saved<=100)volume=Math.round(saved);}catch(_){}
  const canPlay=()=>wanted&&!document.hidden&&!pageFrozen;
  const playing=()=>timer!==null&&context?.state==='running'&&canPlay();
  const storeChoice=()=>{try{localStorage.setItem(choiceKey,wanted?'on':'off');}catch(_){}};
  function renderMusic(){
    const active=playing();slider.value=String(volume);$('music-volume-label').value=`${volume}%`;
    $('music-state').textContent=!Audio?'Unavailable':active?volume?'On':'Muted':starting?'Starting':!wanted?'Off':blocked?'Ready':'Paused';
    button.textContent=active||starting?'Pause music':wanted&&!blocked?'Resume music':'Play music';
    button.setAttribute('aria-pressed',String(active||starting));button.disabled=!Audio;slider.disabled=!Audio;
    $('music-status').textContent=!Audio?'Background music is unavailable in this browser.':message||(!wanted?'Music is off.':active?volume?`${title} is playing. Original fantasy village music.`:'Music is muted.':starting?'Preparing the local soundtrack...':blocked?'Ready. Tap anywhere or press a key to begin.':'Music is paused while the office is in the background.');
  }
  function dispose(source){const nodes=sources.get(source);if(!nodes)return;sources.delete(source);for(const node of [source,...nodes]){try{node.disconnect();}catch(_){}}}
  function halt(cancelStart=true){
    if(timer!==null)clearInterval(timer);timer=null;
    if(cancelStart){if(startTimer!==null)clearTimeout(startTimer);startTimer=null;}
    if(master&&context?.state!=='closed'){const now=context.currentTime;master.gain.cancelScheduledValues(now);master.gain.setValueAtTime(0,now);}
    for(const source of [...sources.keys()]){try{source.stop();}catch(_){}dispose(source);}
  }
  function deferSuspend(){
    if(suspendTimer!==null)clearTimeout(suspendTimer);const request=generation,pausedContext=context;
    suspendTimer=setTimeout(()=>{suspendTimer=null;if(request!==generation||context!==pausedContext||!pausedContext||pausedContext.state==='closed')return;pausedContext.suspend().catch(()=>{});},20);
  }
  function graph(){
    if(context&&context.state!=='closed')return;
    context=new Audio();contextsCreated++;const created=context;
    master=context.createGain();master.gain.value=0;master.connect(context.destination);
    const compressor=context.createDynamicsCompressor();compressor.threshold.value=-12;compressor.knee.value=18;compressor.ratio.value=3;compressor.attack.value=.008;compressor.release.value=.25;compressor.connect(master);
    tone=context.createBiquadFilter();tone.type='lowpass';tone.frequency.value=3600;tone.Q.value=.35;tone.connect(compressor);
    // A quiet bounded room echo softens the local instruments; no sample fetch.
    const delay=context.createDelay(.5),echo=context.createBiquadFilter(),feedback=context.createGain(),wet=context.createGain();delay.delayTime.value=.19;echo.type='lowpass';echo.frequency.value=2200;feedback.gain.value=.16;wet.gain.value=.13;tone.connect(delay);delay.connect(echo);echo.connect(wet);wet.connect(compressor);echo.connect(feedback);feedback.connect(delay);
    noise=context.createBuffer(1,context.sampleRate,context.sampleRate);const samples=noise.getChannelData(0);let seed=0x71a5cafe;for(let i=0;i<samples.length;i++){seed=(Math.imul(seed,1664525)+1013904223)>>>0;samples[i]=seed/2147483648-1;}
    context.onstatechange=()=>{if(context!==created)return;if(context.state==='running'){if(canPlay())begin();else{halt();deferSuspend();}}else{halt(!starting);if(canPlay()&&!starting){blocked=true;message='Ready. Tap Play to resume the local soundtrack.';}}renderMusic();};
  }
  function finish(source,nodes){sources.set(source,nodes);source.onended=()=>dispose(source);}
  const frequency=midi=>440*2**((midi-69)/12);
  function voice(midi,at,length,level,wave='sine',attack=.01,sustain=false,detune=0,vibrato=false,ratio=1){
    if(sources.size>=voiceLimit)return;
    const source=context.createOscillator(),gain=context.createGain();source.type=wave;source.frequency.value=frequency(midi)*ratio;source.detune.value=detune;
    gain.gain.setValueAtTime(.0001,at);gain.gain.linearRampToValueAtTime(level,at+attack);
    if(sustain){gain.gain.setValueAtTime(level*.82,at+length*.66);gain.gain.exponentialRampToValueAtTime(.0001,at+length);}else gain.gain.exponentialRampToValueAtTime(.0001,at+length);
    source.connect(gain);gain.connect(tone);finish(source,[gain]);source.start(at);source.stop(at+length+.025);
    if(vibrato&&sources.size<voiceLimit){const wobble=context.createOscillator(),depth=context.createGain();wobble.frequency.value=5.1;depth.gain.value=2.1;wobble.connect(depth);depth.connect(source.frequency);finish(wobble,[depth]);wobble.start(at);wobble.stop(at+length+.025);}
  }
  function harp(midi,at){voice(midi,at,1.05,.052,'triangle',.004);voice(midi,at,.72,.012,'sine',.004,false,0,false,2);}
  function bell(midi,at){voice(midi,at,1.5,.033,'sine',.005);voice(midi,at,.65,.007,'sine',.004,false,0,false,2.756);}
  function brush(at,bright){
    if(sources.size>=voiceLimit)return;const source=context.createBufferSource(),filter=context.createBiquadFilter(),gain=context.createGain();source.buffer=noise;filter.type=bright?'highpass':'bandpass';filter.frequency.value=bright?4800:850;filter.Q.value=.65;const length=bright?.04:.12;gain.gain.setValueAtTime(.0001,at);gain.gain.linearRampToValueAtTime(bright?.004:.012,at+.004);gain.gain.exponentialRampToValueAtTime(.0001,at+length);source.connect(filter);filter.connect(gain);gain.connect(tone);finish(source,[filter,gain]);source.start(at,(step*113%700)/1000);source.stop(at+length+.015);
  }
  function schedule(){
    if(!canPlay()||context?.state!=='running')return;
    const now=context.currentTime;if(nextAt<now-.15)nextAt=now+.04;
    for(let count=0;nextAt<now+.18&&count<4;count++){
      const beat=step%6,bar=Math.floor(step/6)%8,phrase=Math.floor(step/48)%4,chord=chords[bar];
      harp(chord[arp[beat]]+(phrase===2&&beat===4?12:0),nextAt);
      if(beat===0){for(const pitch of chord.slice(0,3)){voice(pitch,nextAt,2.08,.012,'triangle',.3,true,-4);voice(pitch,nextAt,2.08,.008,'sine',.33,true,4);}voice(roots[bar],nextAt,1.2,.06,'sine',.04);}
      const melody=flute[bar][beat];if(melody&&phrase!==3){voice(melody,nextAt,eighth*(beat===0?1.7:1.4),.037,'sine',.07,true,0,true);voice(melody,nextAt,eighth*1.25,.008,'triangle',.08,true);}
      if((phrase===1||phrase===3)&&(beat===0||beat===3))bell(chord[beat===0?2:3]+12,nextAt+.025);
      if(beat===0||beat===3){voice(beat===0?43:50,nextAt,.1,.023,'triangle',.005);brush(nextAt,false);}else if(beat===2||beat===5)brush(nextAt,true);
      step=(step+1)%192;scheduled++;nextAt+=eighth;
    }
  }
  function begin(){
    if(!canPlay()||context?.state!=='running')return;
    if(startTimer!==null)clearTimeout(startTimer);startTimer=null;if(suspendTimer!==null)clearTimeout(suspendTimer);suspendTimer=null;
    starting=false;blocked=false;message='';if(timer!==null){renderMusic();return;}
    const now=context.currentTime;master.gain.cancelScheduledValues(now);master.gain.setValueAtTime(0,now);master.gain.setTargetAtTime(volume/100*.58,now,.025);
    step=0;nextAt=now+.05;schedule();timer=setInterval(schedule,75);renderMusic();
  }
  function play(remember=false){
    if(!Audio)return;if(remember){wanted=true;storeChoice();}if(!canPlay()){renderMusic();return;}
    if(suspendTimer!==null)clearTimeout(suspendTimer);suspendTimer=null;if(startTimer!==null)clearTimeout(startTimer);startTimer=null;
    const request=++generation;starting=true;blocked=false;message='';renderMusic();
    const failed=()=>{if(request!==generation)return;halt();starting=false;blocked=true;message='Ready. Tap Play to start the local soundtrack.';renderMusic();};
    try{
      graph();if(context.state==='running'){begin();return;}
      // Browsers may leave resume() pending until a gesture. Never await that
      // promise indefinitely or leave the interface stuck at Starting.
      const current=context;current.resume().then(()=>{if(request===generation&&current===context&&canPlay())begin();},failed);
      startTimer=setTimeout(()=>{if(request!==generation||!starting)return;startTimer=null;starting=false;blocked=context?.state!=='running';if(!blocked&&canPlay())begin();else renderMusic();},450);
    }catch(_){failed();}
  }
  function pause(keepChoice=false){
    if(!keepChoice){wanted=false;storeChoice();}starting=false;blocked=false;message='';generation++;halt();deferSuspend();renderMusic();
  }
  button.addEventListener('click',()=>{if(starting||playing())pause();else play(true);});
  slider.addEventListener('input',()=>{volume=Math.max(0,Math.min(100,Number(slider.value)||0));if(master&&playing())master.gain.setTargetAtTime(volume/100*.58,context.currentTime,.01);try{localStorage.setItem(volumeKey,String(volume));}catch(_){}renderMusic();});
  function unlock(event){
    // Mouse activates on press; touch/pen activate on release. Do not spend
    // the one-shot attempt on a trusted but non-activating contact-down.
    if(event.type==='pointerdown'&&event.pointerType!=='mouse')return;
    if(event.type==='pointerup'&&event.pointerType==='mouse')return;
    if(event.type==='keydown'&&(event.repeat||['Escape','Shift','Control','Alt','Meta'].includes(event.key)||event.ctrlKey||event.altKey||event.metaKey))return;
    if(!event.isTrusted||!wanted||!Audio||gestureAttempted||button.contains(event.target)||!canPlay()||playing())return;
    if(navigator.userActivation&&!navigator.userActivation.isActive)return;
    gestureAttempted=true;unlockAttempts++;play();
  }
  document.addEventListener('pointerdown',unlock,true);document.addEventListener('pointerup',unlock,true);document.addEventListener('touchend',unlock,true);document.addEventListener('keydown',unlock,true);
  document.addEventListener('visibilitychange',()=>{if(document.hidden)pause(true);else if(wanted&&!pageFrozen&&!blocked)play();else renderMusic();});
  window.addEventListener('pagehide',event=>{pageFrozen=true;pause(true);if(!event.persisted&&context){const old=context;context=null;master=null;tone=null;noise=null;old.onstatechange=null;old.close().catch(()=>{});}});
  window.addEventListener('pageshow',event=>{if(!event.persisted)return;pageFrozen=false;if(wanted&&!document.hidden)play();else renderMusic();});
  document.addEventListener('pointerdown',event=>{if(menu.open&&!menu.contains(event.target))menu.open=false;});
  document.addEventListener('keydown',event=>{if(event.key==='Escape'&&menu.open&&menu.contains(event.target)){event.preventDefault();event.stopPropagation();menu.open=false;menu.querySelector('summary').focus();}},true);
  menu.addEventListener('focusout',event=>{if(menu.contains(event.relatedTarget))return;setTimeout(()=>{if(menu.open&&!menu.contains(document.activeElement))menu.open=false;},0);});
  window.OfficeMusic={diagnostics:()=>({available:!!Audio,title,tempo,meter:'6/8',playing:playing(),wanted,starting,blocked,volume,contextState:context?.state||'not-created',schedulerActive:timer!==null,voices:sources.size,voiceLimit,scheduledSteps:scheduled,contextsCreated,unlockAttempts})};
  renderMusic();if(wanted)play();
})();
