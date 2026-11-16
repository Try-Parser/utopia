/* Small text-only reply formatter. No HTML parsing, links, or remote resources. */
(function(root,factory){const api=factory();if(typeof module==='object'&&module.exports)module.exports=api;else root.ReplyView=api;})(globalThis,()=>{
  'use strict';
  function blocks(text){
    const lines=String(text).replace(/\r\n?/g,'\n').split('\n'),result=[];
    let paragraph=[];
    const flush=()=>{if(paragraph.length){result.push({type:'paragraph',text:paragraph.join('\n')});paragraph=[];}};
    for(let i=0;i<lines.length;i++){
      const line=lines[i],fence=line.match(/^\s*(`{3,}|~{3,})(.*)$/),heading=line.match(/^#{1,6}\s+(.+)$/),item=line.match(/^\s*(?:([-*+]) |(\d{1,4})[.)] )(.*)$/);
      if(fence){
        flush();const content=[];
        while(++i<lines.length){const close=lines[i].match(/^\s*(`{3,}|~{3,})\s*$/);if(close&&close[1][0]===fence[1][0]&&close[1].length>=fence[1].length)break;content.push(lines[i]);}
        result.push({type:'code',language:fence[2].trim(),text:content.join('\n')});
      }else if(heading){flush();result.push({type:'heading',text:heading[1]});}
      else if(item){
        flush();const ordered=!!item[2],last=result[result.length-1];
        const list=last?.type==='list'&&last.ordered===ordered?last:{type:'list',ordered,items:[]};
        if(list!==last)result.push(list);list.items.push({text:item[3],number:ordered?Number(item[2]):null});
      }else if(!line.trim())flush();else paragraph.push(line);
    }
    flush();return result;
  }
  function render(target,text){
    const doc=target.ownerDocument,fragment=doc.createDocumentFragment();
    const node=(tag,value)=>{const el=doc.createElement(tag);if(value!==undefined)el.textContent=value;return el;};
    function inline(el,value){
      const pattern=/\*\*([^*\n]+)\*\*|`([^`\n]+)`/g;let offset=0;
      for(const match of value.matchAll(pattern)){el.append(doc.createTextNode(value.slice(offset,match.index)),node(match[1]?'strong':'code',match[1]||match[2]));offset=match.index+match[0].length;}
      el.append(doc.createTextNode(value.slice(offset)));return el;
    }
    for(const block of blocks(text)){
      if(block.type==='code'){
        const details=node('details'),summary=node('summary',block.language?`Code (${block.language})`:'Code'),pre=node('pre');
        details.className='command-code';pre.append(node('code',block.text));details.append(summary,pre);fragment.append(details);
      }else if(block.type==='list'){
        const list=node(block.ordered?'ol':'ul');for(const item of block.items){const li=inline(node('li'),item.text);if(block.ordered)li.value=item.number;list.append(li);}fragment.append(list);
      }else fragment.append(inline(node(block.type==='heading'?'h4':'p'),block.text));
    }
    target.replaceChildren(fragment);
  }
  return {blocks,render};
});

/* Office + chat: private project notes, saved conversation, and reported diffs. */
if(typeof window!=='undefined')window.ProjectWorkspace=(()=>{
  'use strict';
  const $=id=>document.getElementById(id),live=window.LiveAgents,memory=$('project-context-dialog'),diff=$('project-diff-dialog');
  let identity='',loaded='',loading=false,failed=false,project=null,restore=()=>{},saving=false,diffGeneration=0;
  const node=(tag,text)=>{const el=document.createElement(tag);el.textContent=text;return el;};
  const validId=value=>typeof value==='string'&&/^[a-f0-9]{32}$/.test(value);
  function valid(data){
    return data&&data.version===1&&validId(data.conversationId)&&Number.isSafeInteger(data.revision)&&data.revision>=0&&typeof data.notes==='string'&&Array.from(data.notes).length<=2000&&Array.isArray(data.turns)&&data.turns.length<=20&&new Set(data.turns.map(t=>t?.id)).size===data.turns.length&&data.turns.every(t=>t&&validId(t.id)&&typeof t.brief==='string'&&t.brief.length<=600&&typeof t.provider==='string'&&/^[a-z][a-z0-9-]{0,39}$/.test(t.provider)&&(t.attachmentSummary==null||Array.isArray(t.attachmentSummary)&&t.attachmentSummary.length<=4&&t.attachmentSummary.every(f=>f&&typeof f.name==='string'&&f.name.length<=120)));
  }
  const key=data=>data.sharedContext===true&&validId(data.conversationId)&&data.token?`${data.conversationId}:${data.token}`:'';
  function paint(){
    const data=live.get(),supported=!!key(data),ready=supported&&loaded===key(data);
    $('project-context-button').disabled=!ready;
    $('project-context-badge').textContent=!supported?'Unavailable':failed?'Reconnect':loading?'Loading':data.hasProjectNotes?'Notes saved':'Add notes';
    $('project-context-status').textContent=!supported?'Shared memory needs an updated local server.':failed?'Saved chat could not be loaded.':loading?'Loading saved chat...':ready?'Recent chat stays with this project.':'';
    $('project-context-retry').hidden=!failed||!supported;
    $('workspace-project-name').textContent=data.workspace?(data.localReadRoots?.length?'Local files / ':'')+data.workspace:'Connecting to project...';
    const readyProviders=data.providers.filter(p=>p.available);
    $('workspace-provider-status').textContent=readyProviders.length?`${readyProviders.map(p=>p.label).join(' + ')} / configured models`:'No assistant ready';
  }
  async function load(resetDraft=false){
    const data=live.get(),current=key(data);if(!current||loading||saving)return;
    loading=true;failed=false;paint();
    try{
      const response=await fetch('/api/live/project',{headers:{'X-Agent-World-Token':data.token},cache:'no-store',signal:AbortSignal.timeout(7000)});
      if(!response.ok)throw Error('Project memory is unavailable. Reconnect and try again.');
      const value=await response.json();if(!valid(value)||value.conversationId!==data.conversationId)throw Error('Saved project memory could not be read.');
      if(key(live.get())!==current)return;
      project=value;restore(value.turns,value.conversationId);loaded=current;
      if(resetDraft){$('project-memory-notes').value=value.notes;$('project-memory-status').textContent='Saved notes loaded. Your earlier unsaved notes were replaced.';}
    }catch(error){if(key(live.get())===current){failed=true;$('project-memory-status').textContent=error.message;}}
    finally{loading=false;paint();window.CommandConsole?.update();}
  }
  function update(data,onRestore){
    restore=onRestore;const current=key(data);
    if(current&&identity!==current){identity=current;loaded='';project=null;failed=false;}
    if(current&&loaded!==current&&!loading&&!failed&&!saving)void load();
    paint();
  }
  $('project-context-retry').addEventListener('click',()=>{void load();});
  $('project-context-button').addEventListener('click',()=>{
    if(!project||loaded!==key(live.get()))return;
    $('project-memory-notes').value=project.notes;$('project-memory-summary').textContent=`${live.get().workspace} / ${project.turns.length} saved recent messages. Assistants use their configured models.`;
    $('project-memory-status').textContent='Notes are sent with future messages. Previous attachments must be reattached.';
    memory.showModal();
  });
  $('project-context-close').addEventListener('click',()=>memory.close());
  $('project-memory-reload').addEventListener('click',()=>{void load(true);});
  $('project-memory-save').addEventListener('click',async()=>{
    if(saving||loading||!project||loaded!==key(live.get()))return;
    const data=live.get(),current=key(data),notes=$('project-memory-notes').value;
    if(Array.from(notes).length>2000){$('project-memory-status').textContent='Use up to 2,000 characters for project notes. Your draft is kept.';return;}
    saving=true;$('project-memory-save').disabled=true;$('project-memory-reload').disabled=true;$('project-memory-notes').readOnly=true;
    try{
      const response=await fetch('/api/live/project',{method:'POST',headers:{'Content-Type':'application/json','X-Agent-World-Token':data.token},body:JSON.stringify({conversationId:project.conversationId,revision:project.revision,notes}),signal:AbortSignal.timeout(7000)});
      const value=await response.json();
      if(!response.ok)throw Error(typeof value.error==='string'?value.error:'Project notes could not be saved. Reload saved notes before trying again.');
      if(!valid(value)||value.conversationId!==data.conversationId)throw Error('Save could not be confirmed. Reload saved notes to check.');
      if(key(live.get())!==current)throw Error('Project connection changed. Reopen memory after reconnecting.');
      project=value;$('project-memory-status').textContent='Saved. Your next message will include these project notes.';await live.poll();
    }catch(error){$('project-memory-status').textContent=error.message||'Save could not be confirmed. Reload saved notes to check; your draft is kept.';}
    finally{saving=false;$('project-memory-save').disabled=false;$('project-memory-reload').disabled=false;$('project-memory-notes').readOnly=false;paint();}
  });
  async function showDiff(job,index){
    const generation=++diffGeneration,data=live.get();
    $('project-diff-title').textContent=job.changes[index].path;$('project-diff-note').textContent='Reading the current workspace diff...';$('project-diff-content').textContent='';diff.showModal();
    try{
      const response=await fetch(`/api/live/missions/${job.id}/changes/${index}`,{headers:{'X-Agent-World-Token':data.token},cache:'no-store',signal:AbortSignal.timeout(7000)}),value=await response.json();
      if(!response.ok)throw Error(typeof value.error==='string'?value.error:'File diff unavailable.');
      if(!value||typeof value.patch!=='string'||value.patch.length>24000||typeof value.note!=='string'||value.note.length>1000)throw Error('File diff could not be read.');
      if(generation!==diffGeneration||!diff.open)return;
      $('project-diff-note').textContent=value.note+(value.truncated?' Diff truncated.':'');$('project-diff-content').textContent=value.patch||'No text diff is available for this reported file.';
    }catch(error){if(generation===diffGeneration&&diff.open)$('project-diff-note').textContent=error.message;}
  }
  $('project-diff-close').addEventListener('click',()=>diff.close());diff.addEventListener('close',()=>diffGeneration++);
  function renderChanges(job,target){
    const signature=JSON.stringify(job.changes||[]);if(target.dataset.signature===signature)return;target.dataset.signature=signature;target.replaceChildren();target.hidden=!job.changes?.length;
    if(target.hidden)return;
    const heading=node('strong',`${job.changes.length} reported file ${job.changes.length===1?'change':'changes'}`),hint=node('p','Inspect the current diff. Review and test approval are separate.');target.append(heading,hint);
    job.changes.forEach((change,index)=>{const button=node('button',`${change.kind==='add'?'+':change.kind==='delete'?'-':'~'} ${change.path}`);button.type='button';button.setAttribute('aria-label',`View diff for ${change.path}`);button.addEventListener('click',()=>{void showDiff(job,index);});target.append(button);});
  }
  return {update,ready:data=>!key(data)||loaded===key(data),renderChanges};
})();

/* Local command conversation. Existing runner owns permissions and idempotency. */
if(typeof window!=='undefined')window.CommandConsole=(()=>{
  'use strict';
  const $=id=>document.getElementById(id),dialog=$('commands-dialog'),draft=$('command-draft');
  const provider=$('command-provider'),role=$('command-role'),access=$('command-access'),live=window.LiveAgents;
  const entries=new Map();let busy=false,listening=false,uncertain=null,readingFiles=false,restoredConversation='';
  let attachments=[];
  const textExtensions=new Set('txt md csv json log py js ts jsx tsx css html xml yaml yml toml sql sh ps1 java go rs c h cpp cs rb php ini cfg conf env rst tex vue svelte kt swift bat r ipynb svg'.split(' '));
  const documentTypes={pdf:'application/pdf',docx:'application/vnd.openxmlformats-officedocument.wordprocessingml.document',xlsx:'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',pptx:'application/vnd.openxmlformats-officedocument.presentationml.presentation'};
  const filesLocked=()=>busy||listening||readingFiles||!!uncertain||!!live.pending();
  function renderAttachments(){
    const list=$('command-attachments');list.replaceChildren();list.hidden=!attachments.length;
    for(const [index,file] of attachments.entries()){
      const item=node('li',''),label=node('span',`${file.name} (${Math.ceil(file.size/1024)} KiB)`),remove=node('button','×');
      remove.type='button';remove.setAttribute('aria-label',`Remove ${file.name}`);remove.disabled=filesLocked();
      remove.addEventListener('click',()=>{if(filesLocked())return;attachments.splice(index,1);renderAttachments();controls();$('command-attach').focus({preventScroll:true});});
      item.append(label,remove);list.append(item);
    }
  }
  async function addFiles(files){
    if(filesLocked()||live.get().attachmentSupport!==true)return;
    const incoming=Array.from(files);if(!incoming.length)return;
    readingFiles=true;$('command-error').textContent='';controls();
    try{
      if(attachments.length+incoming.length>4)throw Error('Attach up to 4 files. Remove one before adding another.');
      let total=attachments.reduce((n,file)=>n+file.size,0);const added=[];
      for(const file of incoming){
        const extension=file.name.split('.').pop().toLowerCase();
        const type=['png','jpg','jpeg'].includes(extension)?extension==='png'?'image/png':'image/jpeg':documentTypes[extension]|| (textExtensions.has(extension)?'text/plain':'');
        if(!type)throw Error('Use PNG/JPEG images, PDF/DOCX/XLSX/PPTX documents, or UTF-8 text/code files. This file format is not supported.');
        if(documentTypes[extension]&&!live.get().documentAttachments?.includes(extension))throw Error(extension==='pdf'?'PDF reading is not ready. Ask the person who set up Utopia to enable the document reader.':'Document attachments need the updated local Utopia server.');
        if(!file.size||file.size>(type==='text/plain'?65536:1048576))throw Error('Images/documents must be at most 1 MiB; text/code files at most 64 KiB. Empty files cannot be attached.');
        if(!file.name.trim()||file.name.length>120||/[\\/:\x00-\x1f\x7f]/.test(file.name))throw Error('Rename this file using a shorter, plain file name.');
        total+=file.size;if(total>2097152)throw Error('Attachments must total at most 2 MiB. Remove or reduce a file.');
        const bytes=new Uint8Array(await file.arrayBuffer());
        if(type==='text/plain'){
          let text;try{text=new TextDecoder('utf-8',{fatal:true}).decode(bytes);}catch(_){throw Error('Save text/code files as UTF-8 before attaching.');}
          if(/[\x00-\x08\x0b\x0c\x0e-\x1f]/.test(text))throw Error('This looks like a binary file. Use a text/code file instead.');
        }
        let binary='';for(let offset=0;offset<bytes.length;offset+=8192)binary+=String.fromCharCode(...bytes.subarray(offset,offset+8192));
        added.push({name:file.name,type,data:btoa(binary),size:file.size});
      }
      attachments.push(...added);
    }catch(error){$('command-error').textContent=error.message||'The file could not be read. Try attaching it again.';}
    finally{readingFiles=false;$('command-file-input').value='';renderAttachments();controls();}
  }
  const statusLabels={queued:'Queued',starting:'Connecting',running:'Working',completed:'Done',failed:'Could not finish',cancelled:'Cancelled','timed-out':'Timed out',interrupted:'Interrupted'};
  const providerStorage='agent-world.mission-provider.v2';let savedProvider='auto';
  try{savedProvider=localStorage.getItem(providerStorage)||'auto';}catch(_){/* Routing works without browser storage. */}
  const compactDock=matchMedia('(max-width:999px)');
  function syncDock(){document.querySelector('main').inert=dialog.open&&compactDock.matches;}
  compactDock.addEventListener('change',syncDock);
  const node=(tag,text)=>{const el=document.createElement(tag);el.textContent=text;return el;};
  const voice=window.VoiceInput.create({Recognition:window.SpeechRecognition||window.webkitSpeechRecognition,language:navigator.language,
    onText:text=>{if(!dialog.open||document.hidden)return false;const combined=[draft.value.trimEnd(),text.trim()].filter(Boolean).join(' ');draft.value=combined.slice(0,600);if(combined.length>600){$('command-error').textContent='Command exceeded 600 characters. It was not sent. Edit the draft before sending.';return false;}},
    onState:(active,message)=>{listening=active;const label=active?'Finish & send':'Speak';$('command-voice-label').textContent=label;$('command-voice').setAttribute('aria-label',label);$('command-voice').title=label;$('command-voice').setAttribute('aria-pressed',String(active));$('command-voice-status').textContent=message;controls();},
    onComplete:()=>{if(!dialog.open)return;if(document.querySelector('dialog:modal')){$('command-error').textContent='Your words are saved in the message box. Return here and send when ready.';return;}if(!$('command-send').disabled)$('command-form').requestSubmit();else $('command-error').textContent='Speech captured. Your words are saved. Send when an AI assistant is ready.';}
  });
  $('command-voice').disabled=!voice.supported;
  $('command-voice-status').textContent=voice.supported?'Ready. Speech sends automatically after 5 seconds of silence.':'Voice input is unavailable in this browser. Type your command below.';
  function routing(){
    const data=live.get(),retained=new Set(data.jobs.map(job=>job.id)),pinned=uncertain||live.pending();
    if(pinned)return {...pinned,label:data.providers.find(p=>p.id===pinned.provider)?.label||pinned.provider,mode:'Pending message',automatic:provider.value==='auto',model:'Provider default'};
    const prior=[...entries].reverse().find(([id])=>retained.has(id));
    return window.MissionProviders.route(data.providers,{message:draft.value,provider:provider.value||'auto',role:role.value,access:access.value,allowEdits:data.allowEdits,previousProvider:data.conversationContext===true&&data.sharedContext!==true?prior?.[1].provider:''});
  }
  function controls(){
    const data=live.get(),pending=live.pending(),locked=filesLocked();
    provider.disabled=locked;role.disabled=locked;access.disabled=locked;
    draft.readOnly=locked;
    $('command-voice').disabled=!voice.supported||readingFiles||busy||!!pending||!!uncertain;
    $('command-attach').disabled=locked||data.attachmentSupport!==true||attachments.length>=4;
    $('command-file-input').disabled=locked||data.attachmentSupport!==true;
    for(const button of $('command-attachments').querySelectorAll('button'))button.disabled=locked;
    $('command-attachment-hint').textContent=readingFiles?'Reading files...':data.attachmentSupport===true?`Attach ${data.documentAttachments?.length?`images, ${data.documentAttachments.includes('pdf')?'PDF/':''}Office documents`:'PNG/JPEG'} or text/code. 4 files, 2 MiB total. Files send with your message.`:'Attachments need an updated local Utopia server. Ask the person who set up Utopia to restart it.';
    for(const option of access.options)option.disabled=!data.providers.some(p=>p.available&&(provider.value==='auto'||p.id===provider.value)&&p.accessModes.includes(option.value))||option.value==='workspace-write'&&(!data.allowEdits||!['planner','builder'].includes(role.value));
    if(!locked&&access.selectedOptions[0]?.disabled)access.value='read-only';
    const route=routing(),selected=data.providers.find(p=>p.id===route.provider&&p.available);
    const sendLabel=busy?'Sending...':uncertain?'Retry message':'Send';
    $('command-send-label').textContent=sendLabel;$('command-send').setAttribute('aria-label',sendLabel);$('command-send').title=sendLabel;$('command-send').dataset.retry=String(!!uncertain);
    $('command-send').disabled=busy||listening||readingFiles||!(uncertain?data.token:!pending&&window.ProjectWorkspace.ready(data)&&data.enabled&&selected&&!access.selectedOptions[0]?.disabled&&draft.value.trim()&&(!attachments.length||data.attachmentSupport===true));
    const state=busy?'sending':listening?'listening':uncertain?'pending':selected&&data.enabled?'ready':'offline';
    dialog.dataset.state=state;$('command-state').textContent={sending:'Sending',listening:'Listening',pending:'Retry needed',ready:'Ready',offline:'Offline'}[state];
    $('command-composer-hint').textContent=listening?'Listening · 5s silence to send':busy?'Sending your message...':'Ctrl/⌘ + Enter to send';
    $('command-route-summary').textContent=[route.automatic?'Automatic routing':null,selected?.label||'No assistant ready',route.mode,route.access==='workspace-write'?'Make changes':'Advice only',route.model].filter(Boolean).join(' · ');
    const effectiveAccess=uncertain?.access||pending?.access||route.access;
    const permissionText=effectiveAccess==='workspace-write'?'Make changes: Utopia can edit project files on this computer. It will not publish them.':`Advice only: Utopia can read ${data.localReadRoots?.length?'local folders':'project files'} and give suggestions, but cannot change them.${data.workspace&&!data.allowEdits?' Changes have not been enabled. Ask the person who set up Utopia if you need them.':!['planner','builder'].includes(role.value)?' Choose Automatic or Builder to allow changes.':''}`;
    if($('command-permission').textContent!==permissionText)$('command-permission').textContent=permissionText;
    for(const entry of entries.values())for(const button of entry.actions.querySelectorAll('button'))button.disabled=locked||!!draft.value.trim();
  }
  function update(){
    const data=live.get();window.ProjectWorkspace.update(data,restoreTurns);
    if(!dialog.open)return;
    const signature=JSON.stringify(data.providers.map(p=>[p.id,p.label,p.available]));
    if(live.ready()&&data.providers.length>0&&provider.dataset.signature!==signature&&!busy&&!listening&&!uncertain&&!live.pending()){
      const candidate=provider.dataset.signature?provider.value:savedProvider,chosen=candidate==='auto'||!data.providers.some(p=>p.id===candidate&&p.available)?'auto':candidate;
      provider.replaceChildren(new Option('Automatic (choose for me)','auto'),...data.providers.map(p=>new Option(p.label+(p.available?'':' (needs setup)'),p.id)));
      for(const option of provider.options)if(option.value!=='auto')option.disabled=!data.providers.find(p=>p.id===option.value)?.available;
      provider.value=chosen;provider.dataset.signature=signature;
    }
    const unavailable=data.providers.filter(p=>p.installed&&!p.available).map(p=>`${p.label}: ${p.reason}`);
    const workspaceText=[data.workspace?`Starting project: ${data.workspace}.${data.localReadRoots?.length?' Local folder read access is enabled.':''}`:data.warning?'Utopia cannot connect right now. Check that the app is running, then try again.':'Connecting to your project...',data.workspace?(data.sharedContext===true?'Recent chat and project notes follow you across ready assistants.':data.conversationContext===true?'You can ask follow-up questions about recent replies from this assistant.':'Restart the local Utopia server to enable follow-up questions. Ask the person who set up Utopia if you need help.'):null,!data.enabled?'No AI assistant is ready. Ask the person who set up Utopia to connect one.':data.enabled?'Utopia chooses a ready assistant and task mode automatically. The assistant uses its configured model.':null].filter(Boolean).join(' ');
    if($('command-workspace').textContent!==workspaceText)$('command-workspace').textContent=workspaceText;
    const setupText=[data.providers.find(p=>p.id===routing().provider)?.reason,...unavailable,data.warning].filter(Boolean).join(' ');
    if($('command-setup-details').textContent!==setupText)$('command-setup-details').textContent=setupText;
    const jobs=new Map(data.jobs.map(job=>[job.id,job]));
    const latest=[...entries].reverse().find(([,entry])=>(data.sharedContext===true||entry.provider===routing().provider))?.[0];
    for(const [id,entry] of entries){
      const job=jobs.get(id);if(!job){entry.actions.hidden=true;continue;}
      entry.actions.hidden=data.conversationContext!==true||id!==latest||job.status!=='completed';
      window.ProjectWorkspace.renderChanges(job,entry.changes);
      const text=job.result||job.activity||job.status,revision=JSON.stringify([job.status,text]);
      if(entry.revision===revision)continue;
      entry.revision=revision;entry.status.textContent=`${job.providerLabel||job.provider||'Agent'} / ${statusLabels[job.status]||job.status}`;window.ReplyView.render(entry.answer,text);
    }
    controls();
  }
  function trimEntries(){while(entries.size>20){const id=entries.keys().next().value;entries.get(id).item.remove();entries.delete(id);}}
  function addEntry(id,message,providerId,files=[],scroll=false,at=Date.now()){
    if(!entries.has(id)){
        const item=node('li',''),question=node('p',message),status=node('strong','Thinking...'),answer=node('div','Waiting for the agent...'),heading=node('div',''),mark=node('span','u'),actions=node('div','');
        answer.className='command-answer';actions.className='command-followups';actions.hidden=true;
        for(const [label,prompt] of [['Explain simply','Explain your latest reply in simpler words, with an everyday example.'],['What next?','Based on your latest reply, what is the most useful next step? Explain it in plain language.']]){
          const button=node('button',label);button.type='button';button.addEventListener('click',()=>{if(draft.readOnly||draft.value.trim()||button.disabled)return;draft.value=prompt;controls();draft.focus({preventScroll:true});});actions.append(button);
        }
        heading.className='command-answer-heading';mark.className='command-answer-mark';mark.setAttribute('aria-hidden','true');heading.append(mark,status);
        question.className='command-message';item.append(question);
        if(files?.length){const names=node('p',`Attached: ${files.map(file=>file.name).join(', ')}`);names.className='command-sent-files';item.append(names);}
        const changes=node('section','');changes.className='command-changes';changes.hidden=true;item.append(heading,answer,changes,actions);$('command-history').append(item);entries.set(id,{item,status,answer,actions,changes,provider:providerId,at});
        $('command-history-empty').hidden=true;if(scroll)item.scrollIntoView({block:'nearest'});
      }
  }
  function restoreTurns(turns,conversationId){
    if(restoredConversation&&restoredConversation!==conversationId){for(const entry of entries.values())entry.item.remove();entries.clear();}
    restoredConversation=conversationId;
    const jobs=new Map(live.get().jobs.map(job=>[job.id,job]));
    const stamp=(id,entry)=>Date.parse(jobs.get(id)?.createdAt)||entry.at;
    for(const turn of turns)addEntry(turn.id,turn.brief,turn.provider,turn.attachmentSummary,false,Date.parse(turn.createdAt)||Date.now());
    const ordered=[...entries].sort(([a,av],[b,bv])=>stamp(a,av)-stamp(b,bv));
    entries.clear();for(const [id,entry] of ordered){entries.set(id,entry);$('command-history').append(entry.item);}trimEntries();
  }
  function show(focus=true){if(dialog.open)return;dialog.show();document.body.classList.add('commands-docked');syncDock();$('commands-toggle').setAttribute('aria-expanded','true');update();if(focus){if(!routing().provider)$('command-routing').open=true;else draft.focus({preventScroll:true});}}
  function open(){if(dialog.open)dialog.close();else show();}
  $('commands-toggle').addEventListener('click',open);
  $('command-guide').addEventListener('toggle',()=>{if($('command-guide').open)$('command-guide').scrollIntoView({block:'start'});});
  $('commands-close').addEventListener('click',()=>dialog.close());
  dialog.addEventListener('keydown',event=>{if(event.key==='Escape'){event.preventDefault();event.stopPropagation();voice.cancel();dialog.close();}});
  document.addEventListener('focusin',()=>{if(listening&&document.querySelector('dialog:modal')){voice.cancel();$('command-voice-status').textContent='Microphone paused while another window is open. Draft kept.';}});
  dialog.addEventListener('cancel',()=>voice.cancel());
  dialog.addEventListener('close',()=>{voice.cancel();document.body.classList.remove('commands-docked');syncDock();$('commands-toggle').setAttribute('aria-expanded','false');$('commands-toggle').focus({preventScroll:true});});
  window.addEventListener('pagehide',()=>voice.cancel());
  document.addEventListener('visibilitychange',()=>{if(document.hidden)voice.cancel();});
  $('command-voice').addEventListener('click',()=>listening?voice.stop():voice.start());
  for(const element of [provider,role,access])element.addEventListener('change',update);
  provider.addEventListener('change',()=>{savedProvider=provider.value;try{if(savedProvider)localStorage.setItem(providerStorage,savedProvider);else localStorage.removeItem(providerStorage);}catch(_){/* Keep the current tab's selection. */}});
  draft.addEventListener('input',controls);
  $('command-attach').addEventListener('click',()=>$('command-file-input').click());
  $('command-file-input').addEventListener('change',event=>addFiles(event.target.files));
  const dropTarget=dialog.querySelector('.command-input-shell');
  dropTarget.addEventListener('dragover',event=>{if(Array.from(event.dataTransfer.types).includes('Files')){event.preventDefault();dropTarget.classList.toggle('command-file-drop',!filesLocked()&&live.get().attachmentSupport===true);}});
  dropTarget.addEventListener('dragleave',event=>{if(!dropTarget.contains(event.relatedTarget))dropTarget.classList.remove('command-file-drop');});
  dropTarget.addEventListener('drop',event=>{event.preventDefault();dropTarget.classList.remove('command-file-drop');addFiles(event.dataTransfer.files);});
  draft.addEventListener('paste',event=>{if(event.clipboardData.files.length){event.preventDefault();addFiles(event.clipboardData.files);}});
  for(const button of dialog.querySelectorAll('[data-command-suggestion]'))button.addEventListener('click',()=>{if(draft.readOnly)return;draft.value=button.dataset.commandSuggestion;controls();draft.focus({preventScroll:true});});
  draft.addEventListener('keydown',event=>{if(event.key==='Enter'&&(event.ctrlKey||event.metaKey)&&!event.isComposing){event.preventDefault();if(!$('command-send').disabled)$('command-form').requestSubmit();}});
  $('command-form').addEventListener('submit',async event=>{
    event.preventDefault();if(busy||listening||readingFiles)return;
    const message=draft.value.trim();if(!message)return;
    const current=live.get(),route=routing(),retained=new Set(current.jobs.map(job=>job.id));
    const prior=current.conversationContext===true&&[...entries].reverse().find(([id,entry])=>(current.sharedContext===true||entry.provider===route.provider)&&retained.has(id));
    if(!uncertain&&!window.ProjectWorkspace.ready(current)){$('command-error').textContent='Reconnect project memory before sending so your earlier chat is included.';return;}
    if(!uncertain&&attachments.length&&current.attachmentSupport!==true){$('command-error').textContent='Reconnect the updated Utopia server before sending files.';return;}
    const payload=uncertain||{title:message.slice(0,100),brief:message,role:route.role,access:route.access,provider:route.provider,...(prior?{replyTo:prior[0]}:{}),...(attachments.length?{attachments:attachments.map(({name,type,data})=>({name,type,data}))}:{}),...(current.sharedContext===true?{conversationId:current.conversationId}:{})};
    busy=true;$('command-error').textContent='';controls();
    try{
      const result=await live.submit(payload.title,payload.brief,payload.role,payload.access,payload.provider,payload.replyTo,payload.attachments,payload.conversationId);
      uncertain=null;
      addEntry(result.id,message,payload.provider,payload.attachments,true);
      trimEntries();
      draft.value='';
      attachments=[];renderAttachments();
    }catch(error){const pending=live.pending();uncertain=pending&&JSON.stringify(pending)===JSON.stringify(payload)?payload:null;$('command-error').textContent=error.message||'The task could not be sent.';}
    finally{busy=false;update();if(dialog.open&&!uncertain&&dialog.contains(document.activeElement))draft.focus({preventScroll:true});}
  });
  if(!compactDock.matches)show(false);
  return {update};
})();
