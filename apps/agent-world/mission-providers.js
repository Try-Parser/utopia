/* Portable provider selection: the server owns commands and capabilities. */
(function(root,factory){const api=factory();if(typeof module==='object'&&module.exports)module.exports=api;else root.MissionProviders=api;})(typeof window==='object'?window:globalThis,()=>{
  'use strict';
  const idPattern=/^[a-z][a-z0-9-]{0,39}$/;
  function validProviders(providers){
    return Array.isArray(providers)&&providers.length<=32&&new Set(providers.map(p=>p?.id)).size===providers.length&&providers.every(p=>p&&typeof p.id==='string'&&idPattern.test(p.id)&&typeof p.label==='string'&&p.label.length>0&&p.label.length<=80&&typeof p.installed==='boolean'&&typeof p.available==='boolean'&&typeof p.reason==='string'&&p.reason.length<=240&&Array.isArray(p.accessModes)&&p.accessModes.length<=2&&p.accessModes.every(m=>['read-only','workspace-write'].includes(m))&&(!p.available||p.installed&&p.accessModes.length>0));
  }
  function selectProvider(providers,saved,current=''){
    const available=providers.filter(p=>p.available);
    if(available.some(p=>p.id===current))return current;
    if(available.some(p=>p.id===saved))return saved;
    return available.length===1?available[0].id:'';
  }
  function jobProvider(job){
    // Saved jobs from the original runner predate provider fields and are Codex.
    if(job.provider===undefined)return 'Codex';
    return job.providerLabel||job.provider;
  }
  function taskIntent(message=''){
    const text=String(message).trim();
    const action=/(?:^|[.!?;]\s*|\b(?:and|then)\s+)(?:(?:please|can you|could you|would you|i want you to|i need you to)\s+)*(build|create|add|fix|enhance|optimize|implement|remove|update|change|write|refactor|make|install)\b/i.test(text);
    if(action)return {role:'builder',mode:'Task',changes:true};
    const question=/^(?:please\s+)?(why|how|what|when|where|who|is|are|does|do|explain|describe|summarize|tell|show)\b/i.test(text)||/^(can|could|would) you (?:please )?(explain|describe|tell|answer)\b/i.test(text);
    if(question)return {role:'planner',mode:'Question',changes:false};
    if(/\b(audit|security|vulnerabilit(?:y|ies))\b/i.test(text))return {role:'security',mode:'Security review',changes:false};
    if(/\b(test|tests|testing|qa)\b/i.test(text))return {role:'qa',mode:'Testing',changes:false};
    if(/\b(review|inspect|check)\b/i.test(text))return {role:'reviewer',mode:'Review',changes:false};
    if(/\b(design|layout|visual|mockup)\b/i.test(text))return {role:'designer',mode:'Design',changes:false};
    return {role:'planner',mode:'Automatic',changes:true};
  }
  function route(providers,{message='',provider='auto',role='planner',access='read-only',allowEdits=false,previousProvider=''}={}){
    const intent=taskIntent(message),assigned=role==='planner'?intent.role:role;
    const effectiveAccess=access==='workspace-write'&&allowEdits&&intent.changes&&['planner','builder'].includes(assigned)?'workspace-write':'read-only';
    const available=providers.filter(p=>p.available&&p.accessModes.includes(effectiveAccess));
    const preferred=['builder','reviewer','qa','security'].includes(assigned)?['codex','claude']:['claude','codex'];
    const selected=provider!=='auto'?available.find(p=>p.id===provider):available.find(p=>p.id===previousProvider)||preferred.map(id=>available.find(p=>p.id===id)).find(Boolean)||available[0];
    return {provider:selected?.id||'',label:selected?.label||'',role:assigned,access:effectiveAccess,mode:role==='planner'?intent.mode:'Assigned specialist',automatic:provider==='auto',model:'Provider default'};
  }
  return {validProviders,selectProvider,jobProvider,taskIntent,route};
});
