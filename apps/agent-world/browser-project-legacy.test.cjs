/* Refreshed B assets against an already-running pre-memory server contract. */
const assert=require('node:assert/strict'),fs=require('node:fs'),os=require('node:os'),path=require('node:path'),{spawn}=require('node:child_process');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
  const fixtures=fs.mkdtempSync(path.join(os.tmpdir(),'utopia-project-legacy-')),server=spawn('python3',['tests/fixtures/provider_world_server.py',fixtures,'--legacy'],{stdio:'pipe'});
  let output='',browser;server.stdout.on('data',d=>output+=d);server.stderr.on('data',d=>output+=d);
  const errors=[],posts=[],privateReads=[];
  try{
    const deadline=Date.now()+12000;while(!output.includes('fixture ready')){if(Date.now()>deadline)throw Error(output||'Fixture startup failed');await new Promise(r=>setTimeout(r,30));}
    browser=await chromium.launch({headless:true,args:['--disable-webgl']});const page=await browser.newPage({viewport:{width:1280,height:900},reducedMotion:'reduce'});
    await page.addInitScript(()=>localStorage.setItem('agent-world.office-view.v1','top-down'));
    page.on('pageerror',e=>errors.push(e.message));page.on('request',r=>{if(r.url().endsWith('/api/live/missions')&&r.method()==='POST')posts.push(r.postDataJSON());if(r.url().endsWith('/api/live/project'))privateReads.push(r.url());});
    await page.goto('http://127.0.0.1:8799');await page.waitForFunction(()=>LiveAgents.get().providers.some(p=>p.available));
    assert.equal(await page.locator('#commands-dialog').evaluate(e=>e.open),true);assert.equal(await page.locator('#project-context-button').isDisabled(),true);assert.match(await page.locator('#project-context-status').textContent(),/updated local server/);
    await page.locator('#command-draft').fill('Please explain this project');await page.locator('#command-send').click();await page.waitForFunction(()=>LiveAgents.get().jobs.some(j=>j.status==='completed'));
    assert.equal(posts.length,1);assert.equal(posts[0].provider,'claude');assert.equal(posts[0].conversationId,undefined);
    await page.locator('#command-draft').fill('Can you fix that?');assert.match(await page.locator('#command-route-summary').textContent(),/Claude Code.*Task/,'legacy follow-ups keep their existing provider');await page.locator('#command-send').click();
    await page.waitForFunction(()=>LiveAgents.get().jobs.filter(j=>j.status==='completed').length===2);assert.equal(posts[1].replyTo,posts[0].requestId);assert.equal(posts[1].conversationId,undefined);assert.deepEqual(privateReads,[]);assert.deepEqual(errors,[]);
    console.log('PASS: refreshed B chat operates against legacy asset/capability boundaries; no new JS asset dependency, no private memory requests, typed same-provider follow-up preserved.');
  }finally{await browser?.close();server.kill('SIGTERM');await new Promise(resolve=>{if(server.exitCode!==null)return resolve();server.once('exit',resolve);setTimeout(()=>{server.kill('SIGKILL');resolve();},5000).unref();});fs.rmSync(fixtures,{recursive:true,force:true});}
})().catch(e=>{console.error(e);process.exitCode=1;});
