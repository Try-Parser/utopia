/* Local completion receipts. Missing inventory is never a completion event. */
(function(root,factory){const value=factory();if(typeof module==='object'&&module.exports)module.exports=value;else root.OfficeCompletions=value;})(typeof window==='object'?window:globalThis,()=>{
  'use strict';
  const terminal=new Set(['completed','failed','cancelled','timed-out','interrupted']),hex=value=>typeof value==='string'&&/^[a-f0-9]{32}$/.test(value),date=value=>typeof value==='string'&&Number.isFinite(Date.parse(value));
  function create(options={}){
    const jobs=new Map(),sessions=new Map(),records=new Map(),seen=new Set(),clock=options.now||Date.now;
    let nativeStarted=null,sessionsStarted=null;
    function remember(map,key,value){map.delete(key);map.set(key,value);while(map.size>1024)map.delete(map.keys().next().value);}
    const ordered=()=>[...records.values()].sort((a,b)=>Date.parse(b.at)-Date.parse(a.at)||a.key.localeCompare(b.key));
    function update(input={}){
      const alerts=[];
      function add(kind,source,outcome,at,notify,cycle=0){
        if(!hex(source.id)||!date(at)||source.npc)return;
        const key=kind==='mission'?`mission:${source.id}`:`session:${source.id}:${outcome}:${outcome==='turn-ended'?at:cycle}`;
        if(seen.has(key))return;
        seen.add(key);while(seen.size>4096)seen.delete(seen.values().next().value);
        const record={key,kind,sourceId:source.id,outcome,at,label:String(kind==='mission'?source.title||'Native mission':source.label||source.provider||'Local session').slice(0,150),provider:String(source.providerLabel||source.provider||'Local provider').slice(0,80),unread:!!notify};
        records.set(key,record);if(notify)alerts.push({...record});
      }
      if(input.nativeReady&&input.live?.token&&Array.isArray(input.live.jobs)){
        const ready=nativeStarted!==null;if(!ready)nativeStarted=clock();
        for(const job of input.live.jobs.slice(0,100)){
          if(!job||!hex(job.id)||job.npc)continue;
          const old=jobs.get(job.id),newSinceStart=date(job.createdAt)&&Date.parse(job.createdAt)>=nativeStarted;
          if(terminal.has(job.status))add('mission',job,job.status,job.updatedAt,ready&&(old?!terminal.has(old.status):newSinceStart));
          remember(jobs,job.id,{status:job.status});
        }
      }
      if(input.sessionsReady&&input.sessions?.token&&date(input.sessions.scannedAt)&&Array.isArray(input.sessions.entries)){
        const ready=sessionsStarted!==null;if(!ready)sessionsStarted=clock();
        for(const entry of input.sessions.entries.slice(0,200)){
          if(!entry||entry.kind!=='session'||!hex(entry.id)||entry.npc)continue;
          const old=sessions.get(entry.id),event=entry.recentEvents?.at(-1),finished=['event-waiting','adapter-idle'].includes(entry.status)&&event?.label==='Turn finished'&&date(event.at),interrupted=event?.label==='Turn interrupted'&&date(event.at),ended=entry.status==='adapter-ended',open=['event-working','event-waiting','adapter-working','adapter-waiting','adapter-idle'].includes(entry.status),cycle=(old?.cycle||0)+(old?.closed&&open?1:0);
          if(ended)add('session',entry,'closed',entry.updatedAt,ready&&(old?!old.closed:date(entry.updatedAt)&&Date.parse(entry.updatedAt)>=sessionsStarted),cycle);
          else if(finished&&!entry.awaitingHuman)add('session',entry,'turn-ended',event.at,ready&&(old?old.turn!==event.at:Date.parse(event.at)>=sessionsStarted));
          else if(entry.status==='adapter-idle'&&old?.working&&!entry.awaitingHuman&&!interrupted)add('session',entry,'turn-ended',entry.updatedAt,ready);
          remember(sessions,entry.id,{status:entry.status,working:['event-working','adapter-working'].includes(entry.status),turn:finished?event.at:old?.turn||null,cycle,closed:ended?true:open?false:old?.closed||false});
        }
      }
      for(const record of ordered().slice(50))records.delete(record.key);
      return {alerts,records:ordered().map(record=>({...record}))};
    }
    return {update,read:()=>ordered().map(record=>({...record})),markRead:key=>{for(const record of records.values())if(key===undefined||record.key===key)record.unread=false;}};
  }
  return {create};
});
