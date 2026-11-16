/* Global completion inbox. Private output is read only for the selected source. */
window.OfficeResults=(()=>{
  'use strict';
  const L=window.LiveAgents,S=window.LocalSessions,ledger=window.OfficeCompletions.create(),$=id=>document.getElementById(id);
  const words={completed:'Mission finished',failed:'Mission failed',cancelled:'Mission cancelled','timed-out':'Mission timed out',interrupted:'Mission interrupted',closed:'Session closed','turn-ended':'Turn ended'};
  const node=(tag,text,cls)=>{const el=document.createElement(tag);if(text!==undefined)el.textContent=text;if(cls)el.className=cls;return el;};
  const button=(text,handler)=>{const el=node('button',text);el.type='button';el.addEventListener('click',handler);return el;};
  const toggle=button('Results',()=>open(null,toggle)),badge=node('span','0','results-badge'),dialog=node('dialog',undefined,'results-dialog');
  toggle.id='results-toggle';toggle.className='results-toggle';toggle.setAttribute('aria-haspopup','dialog');toggle.setAttribute('aria-controls','results-dialog');toggle.setAttribute('aria-expanded','false');badge.id='results-count';badge.hidden=true;toggle.append(badge);document.querySelector('.header-actions').append(toggle);
  dialog.id='results-dialog';dialog.setAttribute('aria-labelledby','results-title');
  const heading=node('header',undefined,'results-heading'),identity=node('div'),title=node('h2','Results'),close=button('Close',()=>dialog.close());title.id='results-title';close.id='results-close';close.setAttribute('aria-label','Close results');identity.append(title,node('p','Reported completions from every project floor.'));heading.append(identity,close);
  const controls=node('div',undefined,'results-controls'),alertsButton=button('Enable desktop alerts',enableAlerts),notice=node('p','','results-notice');alertsButton.id='results-desktop-alerts';notice.id='results-notice';notice.setAttribute('role','status');controls.append(alertsButton,notice);
  const grid=node('div',undefined,'results-grid'),list=node('nav',undefined,'results-list'),detail=node('section',undefined,'results-detail');list.id='results-list';list.setAttribute('aria-label','Completion history');detail.id='results-detail';grid.append(list,detail);dialog.append(heading,controls,grid);document.body.append(dialog);
  const toasts=node('section',undefined,'completion-toasts');toasts.id='completion-toasts';toasts.setAttribute('aria-label','New completions');toasts.setAttribute('aria-live','polite');document.body.append(toasts);
  const toastTimers=new Map();let selected=null,opener=null,generation=0,patchGeneration=0,signature='',sourceVersion='',desktopEnabled=false,patchController=null;
  function currentRecord(){return ledger.read().find(record=>record.key===selected);}
  function currentSource(record){return record?.kind==='mission'?L.get().jobs.find(job=>job.id===record.sourceId):S.get().entries.find(entry=>entry.kind==='session'&&entry.id===record?.sourceId);}
  function version(record){const source=currentSource(record);if(!source)return 'missing';return record.kind==='mission'?JSON.stringify([source.status,source.updatedAt,source.result,source.changes]):JSON.stringify([source.status,source.updatedAt,source.transcriptRevision,source.transcriptLive,!!S.get().token]);}
  function stopRequest(){generation++;patchGeneration++;patchController?.abort();patchController=null;}
  function dismissToast(key){clearTimeout(toastTimers.get(key));toastTimers.delete(key);for(const toast of toasts.children)if(toast.dataset.completionKey===key)toast.remove();}
  function toast(record){
    if(toastTimers.has(record.key))return;
    while(toastTimers.size>=3)dismissToast(toastTimers.keys().next().value);
    const box=node('article',undefined,'completion-toast');box.dataset.completionKey=record.key;box.append(node('strong',words[record.outcome]),node('span',record.label));
    const view=button('View result',()=>{dismissToast(record.key);open(record.key,toggle);}),dismiss=button('Dismiss',()=>dismissToast(record.key));view.dataset.completionView=record.key;dismiss.setAttribute('aria-label','Dismiss completion notice');box.append(view,dismiss);toasts.append(box);toastTimers.set(record.key,setTimeout(()=>dismissToast(record.key),15000));
    if(desktopEnabled&&'Notification' in window&&Notification.permission==='granted')try{const alert=new Notification('Utopia result ready',{body:'Local activity finished. Open Results to inspect its reported status.',tag:record.key});alert.onclick=()=>{window.focus();open(record.key,toggle);alert.close();};}catch(_){notice.textContent='Desktop alerts are unavailable. In-app results remain available.';}
  }
  async function enableAlerts(){
    if(desktopEnabled){desktopEnabled=false;alertsButton.textContent='Enable desktop alerts';notice.textContent='In-app completion notices stay on.';return;}
    if(!('Notification' in window)){notice.textContent='Desktop alerts are unavailable in this browser.';alertsButton.disabled=true;return;}
    try{const permission=Notification.permission==='default'?await Notification.requestPermission():Notification.permission;if(permission==='granted'){desktopEnabled=true;alertsButton.textContent='Desktop alerts on';notice.textContent='Desktop alerts use generic text. Detailed results stay in this page.';}else{notice.textContent='Desktop alerts are blocked. In-app results remain available.';alertsButton.disabled=true;}}
    catch(_){notice.textContent='Desktop alerts could not be enabled. In-app results remain available.';}
  }
  function renderList(){
    const records=ledger.read(),next=JSON.stringify(records);if(next===signature)return;signature=next;
    const focused=document.activeElement?.dataset?.completionKey;list.replaceChildren();
    if(!records.length)list.append(node('p','No completions reported yet.','empty'));
    for(const record of records){const choice=button('',()=>select(record.key,true));choice.className='result-choice';choice.dataset.completionKey=record.key;choice.setAttribute('aria-pressed',String(record.key===selected));const time=node('time',new Date(record.at).toLocaleString());time.dateTime=record.at;choice.append(node('strong',record.label),node('span',`${words[record.outcome]} \xb7 ${record.provider}`),time);list.append(choice);}
    if(focused)for(const choice of list.children)if(choice.dataset.completionKey===focused)choice.focus({preventScroll:true});
  }
  function unavailable(text){detail.append(node('p',text,'results-unavailable'));}
  function addPreview(){
    const section=node('section',undefined,'result-preview'),form=node('form'),label=node('label','Local app address'),input=node('input'),connect=node('button','Connect preview'),error=node('p','','operation-error'),holder=node('div',undefined,'result-preview-display');
    input.id='result-preview-url';label.htmlFor=input.id;input.type='url';input.maxLength=500;input.required=true;input.placeholder='http://localhost:3000';input.autocomplete='off';connect.type='submit';error.setAttribute('role','alert');const row=node('div',undefined,'result-preview-connect');row.append(input,connect);form.append(label,row);section.append(node('h4','App preview'),form,error,holder);detail.append(section);
    form.addEventListener('submit',event=>{event.preventDefault();try{const url=window.ComputerModel.previewURL(input.value,location.port),frame=node('iframe');frame.title='Selected result local app preview';frame.setAttribute('sandbox','allow-scripts allow-same-origin');frame.referrerPolicy='no-referrer';frame.src=url;holder.replaceChildren(frame);error.textContent='';}catch(_){error.textContent='Use a local HTTP app address on a different port.';}});
  }
  async function loadPatch(record,index,output,note){
    patchController?.abort();const controller=new AbortController();patchController=controller;const revision=generation,patchRevision=++patchGeneration,token=L.get().token,change=currentSource(record)?.changes?.[index],changeIdentity=JSON.stringify([change?.path,change?.kind]);
    const stillCurrent=()=>dialog.open&&generation===revision&&patchGeneration===patchRevision&&patchController===controller&&selected===record.key&&token===L.get().token&&!!currentSource(record)&&JSON.stringify([currentSource(record)?.changes?.[index]?.path,currentSource(record)?.changes?.[index]?.kind])===changeIdentity;
    output.textContent='Reading this task\u2019s reported file diff\u2026';note.textContent='Current workspace diffs may include changes made before this task.';
    const timeout=setTimeout(()=>controller.abort(),6000);
    try{
      const response=await fetch(`/api/live/missions/${record.sourceId}/changes/${index}`,{cache:'no-store',headers:{'X-Agent-World-Token':token},signal:controller.signal});if(!response.ok)throw Error();const value=await response.json();
      if(typeof value.patch!=='string'||value.patch.length>24000||typeof value.note!=='string'||value.note.length>500||typeof value.truncated!=='boolean')throw Error();
      if(stillCurrent()){output.textContent=value.patch||'No text difference is available.';note.textContent=value.note+(value.truncated?' Preview truncated.':'');}
    }catch(_){if(stillCurrent())output.textContent=controller.signal.aborted?'Diff reader timed out. Select the file to retry.':'Diff reader unavailable. Select the file again after reconnecting.';}
    finally{clearTimeout(timeout);if(patchController===controller)patchController=null;}
  }
  async function renderDetail(record,moveFocus=false){
    stopRequest();const revision=generation;detail.replaceChildren();detail.dataset.resultKind=record?.kind||'';detail.dataset.sourceId=record?.sourceId||'';
    if(!record){detail.append(node('p','Select a completion to inspect its reported result.','empty'));return;}
    const name=node('h3',record.label);name.id='results-source-title';name.tabIndex=-1;detail.append(node('p',`${words[record.outcome]} \xb7 ${record.provider}`,'eyebrow'),name,node('p',`${record.kind==='mission'?'Mission':'Session'} reference: ${record.sourceId}`,'result-reference'));
    const refresh=button('Refresh result',()=>renderDetail(currentRecord()));refresh.id='results-refresh';detail.append(refresh);
    if(moveFocus)name.focus({preventScroll:true});
    const source=currentSource(record);
    if(!source){unavailable(record.kind==='mission'?'This exact mission is no longer available in the runner history.':'This exact session is no longer available. Its original CLI or extension may retain the output.');return;}
    if(record.kind==='mission'){
      detail.append(node('p',`Reported status: ${source.status}`),node('h4','Agent result'));const output=node('pre',source.result||'No final answer was reported.');output.id='results-output';output.tabIndex=0;detail.append(output,node('p','Agent completion does not certify test or review approval.','results-note'));
      const changes=node('section',undefined,'result-changes'),files=node('div'),patch=node('pre'),note=node('p','','results-note');patch.id='results-patch';patch.tabIndex=0;patch.textContent='Select a reported file to inspect its current diff.';changes.append(node('h4','Reported changes'),files,note,patch);
      for(const [index,change]of (Array.isArray(source.changes)?source.changes:[]).slice(0,100).entries()){if(typeof change.path!=='string'||change.path.length>1000||typeof change.kind!=='string')continue;const file=button(`${change.kind.slice(0,30)} / ${change.path}`,()=>loadPatch(record,index,patch,note));file.dataset.resultChange=String(index);files.append(file);}
      if(!files.children.length)files.append(node('p','No previewable file changes were reported.','results-note'));detail.append(changes);addPreview();return;
    }
    const output=node('pre','Reading this session\u2019s authenticated transcript\u2026');output.id='results-output';output.tabIndex=0;detail.append(node('p','Current transcript for this exact session; it may include activity after this notice.','results-note'),output);
    const token=S.get().token;
    try{const value=await S.transcript(record.sourceId);if(!dialog.open||selected!==record.key||generation!==revision||token!==S.get().token||!currentSource(record))return;output.textContent=value.available&&Array.isArray(value.entries)?value.entries.map(entry=>`[${new Date(entry.at).toLocaleString()}] ${entry.speaker}\n${entry.text}`).join('\n\n')||'No text has been recorded for this session.':value.reason||'Session output is unavailable.';}
    catch(_){if(dialog.open&&selected===record.key&&generation===revision)output.textContent='Session output reader unavailable. Refresh this result to retry.';}
  }
  function select(key,moveFocus=false){selected=key;sourceVersion=version(currentRecord());ledger.markRead(key);signature='';renderList();renderDetail(currentRecord(),moveFocus);updateBadge();}
  function updateBadge(){const unread=ledger.read().filter(record=>record.unread).length;badge.textContent=String(unread);badge.hidden=!unread;toggle.setAttribute('aria-label',`Results, ${unread} unread completion${unread===1?'':'s'}`);}
  function open(key,from){
    if(!dialog.open){opener=from||document.activeElement;dialog.showModal();toggle.setAttribute('aria-expanded','true');}
    ledger.markRead();signature='';renderList();const chosen=key||(currentRecord()?selected:null)||ledger.read()[0]?.key;if(chosen)select(chosen);else renderDetail(null);updateBadge();close.focus({preventScroll:true});
  }
  function sync(){
    const result=ledger.update({live:L.get(),sessions:S.get(),nativeReady:L.ready(),sessionsReady:!!S.get().scannedAt});for(const record of result.alerts)toast(record);updateBadge();
    if(dialog.open){renderList();if(selected&&sourceVersion!==version(currentRecord())){sourceVersion=version(currentRecord());renderDetail(currentRecord());}}
  }
  dialog.addEventListener('close',()=>{stopRequest();detail.replaceChildren();sourceVersion='';toggle.setAttribute('aria-expanded','false');(opener?.isConnected?opener:toggle).focus({preventScroll:true});});
  return {sync,open};
})();
