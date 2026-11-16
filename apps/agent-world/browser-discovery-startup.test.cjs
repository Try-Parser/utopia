/* Automatic local-record discovery and first displayed placement; no provider launches. */
const assert=require('node:assert/strict'),fs=require('node:fs'),os=require('node:os'),path=require('node:path'),{spawn}=require('node:child_process');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
  const root=fs.mkdtempSync(path.join(os.tmpdir(),'utopia-discovery-startup-')),server=spawn('python3',['tests/fixtures/agent_world_server.py',root],{stdio:'pipe'});
  let output='',browser;server.stdout.on('data',data=>output+=data);server.stderr.on('data',data=>output+=data);
  const errors=[],posts=[],evidence=process.env.EVIDENCE_DIR||'/tmp';fs.mkdirSync(evidence,{recursive:true});
  const codex='01234567-89ab-cdef-0123-456789abcdef',claude='abcdef01-2345-6789-abcd-ef0123456789';
  function writeCodex(file,id){const timestamp=new Date().toISOString();fs.writeFileSync(file,[{type:'session_meta',payload:{id,cwd:'/work/demo'}},{type:'event_msg',timestamp,payload:{type:'task_started'}},{type:'response_item',timestamp,payload:{type:'function_call',name:'apply_patch',call_id:'fixture-edit',arguments:'synthetic edit'}}].map(JSON.stringify).join('\n')+'\n');}
  try{
    const deadline=Date.now()+12000;while(!output.includes('fixture server ready')){if(Date.now()>deadline)throw Error(output||'Fixture startup failed');await new Promise(r=>setTimeout(r,30));}
    writeCodex(path.join(root,'codex-records/record.jsonl'),codex);
    fs.writeFileSync(path.join(root,'claude-records',claude+'.jsonl'),[{type:'user',sessionId:claude,cwd:'/work/demo',timestamp:new Date().toISOString(),message:{content:'synthetic task'}},{type:'assistant',sessionId:claude,timestamp:new Date().toISOString(),message:{content:[{type:'tool_use',id:'fixture-test',name:'Bash',input:{command:'pytest -q tests'}}]}}].map(JSON.stringify).join('\n')+'\n');
    browser=await chromium.launch({headless:true,args:['--disable-webgl']});const context=await browser.newContext({viewport:{width:1440,height:900}});
    const origin='http://127.0.0.1:8787';
    for(let end=Date.now()+12000;;){const data=await(await context.request.get(origin+'/api/sessions')).json();if(['builder','qa'].every(role=>data.entries.some(e=>e.status==='event-working'&&e.role===role)))break;if(Date.now()>end)throw Error('Automatic local-record detection did not report both working providers');await new Promise(r=>setTimeout(r,100));}
    await context.addInitScript(()=>{
      localStorage.setItem('agent-world.office-view.v1','top-down');window.firstPlacements={};let api;
      Object.defineProperty(window,'OfficeWorldView',{configurable:true,get:()=>api,set:value=>{api=value;const sync=value.sync;value.sync=function(...args){const result=sync.apply(this,args);for(const actor of value.getState())if(!actor.npc&&!window.firstPlacements[actor.id])window.firstPlacements[actor.id]={role:actor.role,working:actor.working,x:actor.x,y:actor.y,station:actor.station,atDesk:!!document.querySelector('[data-office="'+actor.id+'"]')?.classList.contains('at-desk')};return result;};}});
    });
    const page=await context.newPage();page.on('pageerror',error=>errors.push(error.message));page.on('request',request=>{if(request.method()==='POST')posts.push(new URL(request.url()).pathname);});await page.goto(origin);
    await page.waitForFunction(()=>['builder','qa'].every(role=>Object.values(firstPlacements).some(a=>a.working&&a.role===role)));
    const initial=await page.evaluate(()=>Object.values(firstPlacements).filter(a=>a.working));
    for(const role of ['builder','qa'])assert.equal(initial.find(a=>a.role===role)?.atDesk,true,`automatically detected ${role} must appear at its assigned desk in the first displayed snapshot`);
    assert.equal(await page.evaluate(()=>LiveAgents.get().jobs.length),0,'observing external sessions does not create native jobs');
    const third='fedcba98-7654-4321-abcd-0123456789ab';writeCodex(path.join(root,'codex-records/later.jsonl'),third);
    await page.waitForFunction(()=>Object.values(firstPlacements).filter(a=>a.working&&a.role==='builder').length===2);
    const later=await page.evaluate(()=>Object.values(firstPlacements).find(a=>a.working&&a.role==='builder'&&!a.atDesk));assert.ok(later,'a newly detected session after startup keeps its entrance animation');
    await page.waitForFunction(()=>OfficeWorldView.getState().filter(a=>a.working&&a.role==='builder').every(a=>document.querySelector('[data-office="'+a.id+'"]')?.classList.contains('at-desk')));
    await page.screenshot({path:path.join(evidence,'auto-departments.png')});assert.deepEqual(errors,[]);assert.deepEqual(posts,[]);
    // Explicit offline fixture control: an already-running native job must also hydrate,
    // independently of which of the two live channels arrives first.
    const native=await(await context.request.get(origin+'/api/live')).json(),headers={Origin:origin,'X-Agent-World-Token':native.token};
    const response=await context.request.post(origin+'/api/live/missions',{headers,data:{requestId:require('node:crypto').randomUUID().replaceAll('-',''),title:'HANG startup fixture',brief:'HANG startup fixture',role:'builder',access:'read-only',provider:'codex'}});assert.ok(response.ok(),await response.text());const job=await response.json();
    for(let end=Date.now()+12000;;){const data=await(await context.request.get(origin+'/api/live')).json();if(data.jobs.some(j=>j.id===job.id&&j.status==='running'))break;if(Date.now()>end)throw Error('Offline native fixture did not start');await new Promise(r=>setTimeout(r,50));}
    const restored=await context.newPage();restored.on('pageerror',error=>errors.push(error.message));await restored.goto(origin);
    await restored.waitForFunction(id=>!!firstPlacements['job-'+id],job.id);
    assert.equal(await restored.evaluate(id=>firstPlacements['job-'+id].atDesk,job.id),true,'already-running native job is seated in its first snapshot');
    assert.equal((await context.request.post(origin+'/api/live/missions/'+job.id+'/cancel',{headers,data:{}})).ok(),true);
    await restored.close();assert.deepEqual(errors,[]);assert.deepEqual(posts,[],'observation never submits work; fixture control is separate');
    console.log('PASS: automatic Codex/Claude discovery and existing native job seated in first snapshots; later detection still animates; no manual session assignment, spontaneous provider launch or JS errors.');
  }finally{await browser?.close();server.kill('SIGTERM');await new Promise(resolve=>{if(server.exitCode!==null)return resolve();server.once('exit',resolve);setTimeout(()=>{server.kill('SIGKILL');resolve();},5000).unref();});fs.rmSync(root,{recursive:true,force:true});}
})().catch(error=>{console.error(error);process.exitCode=1;});
