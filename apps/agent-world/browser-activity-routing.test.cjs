/* Actual local transcript events choose every department without a manual activity heartbeat. */
const assert=require('node:assert/strict'),fs=require('node:fs'),os=require('node:os'),path=require('node:path'),{spawn}=require('node:child_process'),{chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
const origin='http://127.0.0.1:8787',out=process.env.EVIDENCE_DIR||'/tmp/automatic-departments';fs.mkdirSync(out,{recursive:true});
(async()=>{const fixtures=fs.mkdtempSync(path.join(os.tmpdir(),'automatic-departments-')),server=spawn('python3',['tests/fixtures/agent_world_server.py',fixtures],{stdio:'pipe'});let browser;const errors=[],writes=[],evidence=[];
try{
 await new Promise((resolve,reject)=>{const t=setTimeout(()=>reject(Error('Fixture startup timeout')),10000);server.stdout.once('data',()=>{clearTimeout(t);resolve();});server.once('error',reject);});
 browser=await chromium.launch({headless:true});const context=await browser.newContext({viewport:{width:1440,height:1050},reducedMotion:'reduce'}),page=await context.newPage();page.on('pageerror',e=>errors.push(e.message));page.on('request',r=>{if(r.method()==='POST')writes.push(new URL(r.url()).pathname);});
 await page.addInitScript(()=>localStorage.setItem('agent-world.office-view.v1','top-down'));await page.goto(origin);await page.waitForFunction(()=>LocalSessions.get().scannedAt&&LiveAgents.ready());
 const claude='abcdef01-2345-6789-abcd-ef0123456789',codex='01234567-89ab-cdef-0123-456789abcdef';
 const append=(provider,row)=>fs.appendFileSync(path.join(fixtures,provider==='Codex'?'codex-records/record.jsonl':'claude-records/'+claude+'.jsonl'),JSON.stringify({...row,timestamp:new Date().toISOString()})+'\n');
 append('Codex',{type:'event_msg',payload:{type:'task_started'}});
 const sources=await page.evaluate(()=>Object.fromEntries(['Codex','Claude Code'].map(provider=>[provider,LocalSessions.get().entries.find(e=>e.provider===provider&&e.kind==='session').id])));
 async function operation(provider,tool,inputs,intent){
  if(provider==='Codex'){
   if(intent)append(provider,{type:'response_item',payload:{type:'message',role:'assistant',channel:'commentary',content:[{type:'output_text',text:intent}]}});
   append(provider,{type:'response_item',payload:{type:'function_call',name:tool,namespace:'functions',call_id:'synthetic-'+Date.now(),arguments:JSON.stringify(inputs)}});
  }else append(provider,{type:'assistant',sessionId:claude,message:{role:'assistant',stop_reason:'tool_use',content:[...(intent?[{type:'text',text:intent}]:[]),{type:'tool_use',name:tool,input:inputs}]}});
 }
 async function settled(provider,role,action){const id='session-'+sources[provider];await page.waitForFunction(({id,role,action})=>{const a=OfficeWorldView.getState().find(a=>a.id===id),body=document.querySelector('[data-office="'+id+'"]');return a?.working&&a.role===role&&a.action===action&&(role==='planner'?a.conferenceSeat&&body?.classList.contains('at-conference-seat'):a.station?.startsWith(role+':')&&body?.classList.contains('at-desk'));},{id,role,action});const value=await page.evaluate(id=>OfficeWorldView.getState().find(a=>a.id===id),id);assert.equal(value.sourceId,sources[provider]);assert.equal(value.provider,provider);evidence.push({provider,role,action,station:value.station,conferenceSeat:value.conferenceSeat});}
 const cases=[
  {role:'qa',action:'testing',tool:'exec_command',claude:'Bash',input:{cmd:'docker compose run --rm tooling python -m unittest discover',command:'docker compose run --rm tooling python -m unittest discover'}},
  {role:'reviewer',action:'reviewing',tool:'Read',input:{file_path:'PRIVATE_REVIEW_PATH'},intent:'I am reviewing code changes.'},
  {role:'security',action:'auditing',tool:'exec_command',claude:'Bash',input:{cmd:'npm audit --json',command:'npm audit --json'}},
  {role:'designer',action:'designing',tool:'mcp__figma__get_design_context',input:{nodeId:'PRIVATE_DESIGN_NODE'}},
  {role:'planner',action:'planning',tool:'update_plan',claude:'TodoWrite',input:{plan:[{step:'PRIVATE_PLAN',status:'in_progress'}]}},
  {role:'builder',action:'coding',tool:'apply_patch',claude:'Edit',input:{file_path:'PRIVATE_EDIT_PATH',patch:'PRIVATE_CODE'}}
 ];
 for(const provider of ['Claude Code','Codex'])for(const step of cases){await operation(provider,provider==='Claude Code'?step.claude||step.tool:step.tool,step.input,step.intent);await settled(provider,step.role,step.action);}
 // Merely reading a test filename does not claim that tests are running.
 await operation('Codex','Read',{file_path:'PRIVATE_FILE.test.js'},'I am editing code.');await settled('Codex','builder','coding');
 const inventory=await(await context.request.get(origin+'/api/sessions')).json();assert.ok(!JSON.stringify(inventory).includes('PRIVATE_'),'public metadata never exports parsed command/intent/tool inputs');
 // Real question, real answer and real turn completion retain one identity.
 append('Codex',{type:'response_item',payload:{type:'function_call',name:'request_user_input',call_id:'actual-question',arguments:JSON.stringify({questions:[{question:'Continue with this fixture?',options:[{label:'Continue'}]}]})}});
 const id='session-'+sources.Codex;await page.waitForFunction(id=>{const a=OfficeWorldView.getState().find(a=>a.id===id);return a?.awaitingHuman&&a.conferenceSeat&&!a.cafeSeat;},id);
 append('Codex',{type:'response_item',payload:{type:'function_call_output',call_id:'actual-question',output:'Synthetic answer'}});await operation('Codex','exec_command',{cmd:'node --test apps/agent-world/department-routing.test.cjs'});await settled('Codex','qa','testing');
 append('Codex',{type:'event_msg',payload:{type:'task_complete'}});await page.waitForFunction(id=>{const a=OfficeWorldView.getState().find(a=>a.id===id);return a&&!a.working&&a.cafeSeat&&!a.conferenceSeat&&!a.departure;},id);
 // Only an explicit close starts departure. Pause movement retains the exit walk state.
 const movement=page.locator('#motion-toggle');if(await movement.getAttribute('aria-pressed')!=='true')await movement.click();assert.equal(await movement.getAttribute('aria-pressed'),'true');const token=(await(await context.request.get(origin+'/api/sessions')).json()).token;const closed=await context.request.post(origin+'/api/sessions/heartbeat',{headers:{Origin:origin,'X-Agent-World-Token':token},data:{provider:'Codex',sessionId:codex,state:'ended',workspace:'/work/demo',pid:null}});assert.ok(closed.ok());await page.waitForFunction(id=>OfficeWorldView.getState().find(a=>a.id===id)?.departure==='exit',id);
 await page.getByRole('button',{name:'Play movement',exact:true}).click();await page.waitForFunction(id=>!OfficeWorldView.getState().some(a=>a.id===id),id,{timeout:90000});
 await page.evaluate(()=>{window.cafeSpeechTrace={lines:{},timer:setInterval(()=>{for(const actor of OfficeWorldView.getState().filter(a=>a.npc&&a.socialTalking)){const el=document.querySelector('[data-office="'+actor.id+'"]'),text=el?.querySelector('.worker-task')?.textContent;if(el?.dataset.bubble==='social'&&text){const lines=cafeSpeechTrace.lines[actor.id]||=[];if(!lines.includes(text))lines.push(text);}}},250)};});
 await page.waitForFunction(()=>Object.values(cafeSpeechTrace.lines).filter(lines=>lines.length>=2).length>=4,null,{timeout:40000});const cafeDialogue=await page.evaluate(()=>{clearInterval(cafeSpeechTrace.timer);return cafeSpeechTrace.lines;});evidence.push({kind:'actual-npc-changing-preset-bubbles',employeesWithVariety:Object.values(cafeDialogue).filter(lines=>lines.length>=2).length});
 assert.deepEqual(errors,[]);assert.deepEqual(writes,[],'the browser never launches models or manually reports activity');fs.writeFileSync(path.join(out,'automatic-departments.json'),JSON.stringify({evidence,providerSources:2,departmentCases:12,source:'Actual local JSONL events; no tool commands executed',errors,writes},null,2));console.log('PASS: Claude/Codex current real-record events automatically route all6departments, same-source latest operation, fixed private-safe metadata, tests vs filenames, question/answer/turnCafe/actualclosedexit, no AI launches');
}finally{await browser?.close();server.kill();await new Promise(resolve=>{if(server.exitCode!==null)return resolve();server.once('exit',resolve);setTimeout(()=>{server.kill('SIGKILL');resolve();},5000).unref();});fs.rmSync(fixtures,{recursive:true,force:true});}
})().catch(e=>{console.error(e);process.exitCode=1;});
