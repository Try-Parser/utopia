/* Local-project reads and legacy-history upgrades use offline native adapters. */
const assert=require('node:assert/strict'),fs=require('node:fs'),os=require('node:os'),path=require('node:path'),{spawn}=require('node:child_process');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
  const fixtures=fs.mkdtempSync(path.join(os.tmpdir(),'utopia-local-files-'));
  const server=spawn('python3',['tests/fixtures/provider_world_server.py',fixtures,'--local-files','--legacy-history'],{stdio:'pipe'});
  let output='',browser;server.stdout.on('data',data=>output+=data);server.stderr.on('data',data=>output+=data);
  const errors=[],posts=[];
  try{
    const deadline=Date.now()+12000;while(!output.includes('fixture ready')){if(Date.now()>deadline)throw Error(output||'Fixture startup failed');await new Promise(r=>setTimeout(r,30));}
    browser=await chromium.launch({headless:true,args:['--disable-webgl']});
    const page=await browser.newPage({viewport:{width:1440,height:1000},reducedMotion:'reduce'});
    page.on('pageerror',e=>errors.push(e.message));page.on('request',r=>{if(r.url().endsWith('/api/live/missions')&&r.method()==='POST')posts.push(r.postDataJSON());});
    // Reproduce an already-open old server that hid its unscoped saved turns.
    await page.route('**/api/live/project',async route=>{const response=await route.fetch(),data=await response.json();data.turns=data.turns.filter(t=>t.id!=='f'.repeat(32));await route.fulfill({response,json:data});});
    await page.goto('http://127.0.0.1:8799');await page.waitForFunction(()=>!document.getElementById('project-context-button').disabled);
    assert.match(await page.locator('#command-workspace').textContent(),/Local folder read access is enabled/);
    assert.equal(await page.locator('#command-history>li').count(),0);
    async function send(message){await page.locator('#command-draft').fill(message);await page.locator('#command-send').click();await page.waitForFunction(message=>LiveAgents.get().jobs.some(j=>j.title===message&&j.status==='completed'),message);}
    const question='Can you access my acmecorp project on my desktop?';
    await send(question);assert.equal(posts[0].provider,'claude');assert.equal(posts[0].access,'read-only');
    // The offline CLI asserts that a real read outside its cwd succeeded.
    await page.unroute('**/api/live/project');await page.locator('#project-context-button').click();await page.locator('#project-memory-reload').click();
    await page.waitForFunction(()=>document.querySelectorAll('#command-history>li').length===2);
    assert.deepEqual(await page.locator('#command-history .command-message').allTextContents(),['OLDER_CHAT_MARKER',question]);
    assert.equal(posts.length,1,'restoring history never submits or replays work');
    await page.locator('#project-context-close').click();await send('Please explain your latest reply');
    assert.equal(posts[1].replyTo,posts[0].requestId,'newer restored chat remains the follow-up parent');
    await page.reload();await page.waitForFunction(()=>document.querySelectorAll('#command-history>li').length===3&&!document.getElementById('project-context-button').disabled);
    const legacy=await page.evaluate(()=>LiveAgents.get().jobs.find(j=>j.id==='f'.repeat(32)));
    assert.equal(legacy.conversationId,undefined,'restoration preserves legacy request identity');assert.deepEqual(errors,[]);
    console.log('PASS: local project outside workspace read by offline Claude adapter; local-read UI; legacy chat restored chronologically; no replay; newest follow-up parent; refresh preserves all turns and original request identity.');
  }finally{await browser?.close();server.kill('SIGTERM');await new Promise(resolve=>{if(server.exitCode!==null)return resolve();server.once('exit',resolve);setTimeout(()=>{server.kill('SIGKILL');resolve();},5000).unref();});fs.rmSync(fixtures,{recursive:true,force:true});}
})().catch(error=>{console.error(error);process.exitCode=1;});
