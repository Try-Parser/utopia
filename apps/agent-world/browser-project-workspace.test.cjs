/* B office + chat, persisted private notes, real offline adapters and current diff. */
const assert=require('node:assert/strict'),fs=require('node:fs'),os=require('node:os'),path=require('node:path'),{spawn}=require('node:child_process');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
  const fixtures=fs.mkdtempSync(path.join(os.tmpdir(),'utopia-project-workspace-')),server=spawn('python3',['tests/fixtures/provider_world_server.py',fixtures],{stdio:'pipe'});
  let output='',browser;server.stdout.on('data',data=>output+=data);server.stderr.on('data',data=>output+=data);
  const errors=[],posts=[],evidence=process.env.EVIDENCE_DIR||'/tmp';fs.mkdirSync(evidence,{recursive:true});
  try{
    const deadline=Date.now()+12000;while(!output.includes('fixture ready')){if(Date.now()>deadline)throw Error(output||'Fixture startup failed');await new Promise(r=>setTimeout(r,30));}
    browser=await chromium.launch({headless:true,args:['--disable-webgl']});
    const context=await browser.newContext({viewport:{width:1440,height:1000},reducedMotion:'reduce'});
    await context.addInitScript(()=>localStorage.setItem('agent-world.office-view.v1','top-down'));
    const page=await context.newPage();page.on('pageerror',e=>errors.push(e.message));page.on('request',r=>{if(r.url().endsWith('/api/live/missions')&&r.method()==='POST')posts.push(r.postDataJSON());});
    await page.goto('http://127.0.0.1:8799');await page.waitForFunction(()=>!document.getElementById('project-context-button').disabled);
    assert.equal(await page.locator('#commands-dialog').evaluate(e=>e.open),true);
    assert.equal(await page.evaluate(()=>document.querySelector('main').getBoundingClientRect().right<=document.getElementById('commands-dialog').getBoundingClientRect().left),true);
    await page.locator('#project-context-button').click();
    const unicodeNotes='\u{1f383}'.repeat(2000);await page.locator('#project-memory-notes').fill(unicodeNotes);await page.locator('#project-memory-save').click();await page.waitForFunction(()=>document.getElementById('project-memory-status').textContent.startsWith('Saved.'));
    await page.reload();await page.waitForFunction(()=>!document.getElementById('project-context-button').disabled);await page.locator('#project-context-button').click();assert.equal(await page.locator('#project-memory-notes').inputValue(),unicodeNotes,'all 2000 supplementary Unicode characters restore');
    await page.locator('#project-memory-notes').fill('PROJECT_MEMORY_FIXTURE <img src=x onerror=alert(1)>');await page.locator('#project-memory-save').click();
    await page.waitForFunction(()=>document.getElementById('project-memory-status').textContent.startsWith('Saved.'));
    await page.locator('#project-context-close').click();
    await page.locator('#command-routing').evaluate(e=>e.open=true);await page.locator('#command-provider').selectOption('codex');
    async function send(message){await page.locator('#command-draft').fill(message);await page.locator('#command-send').click();await page.waitForFunction(message=>LiveAgents.get().jobs.some(j=>j.title===message&&j.status==='completed'),message);}
    await send('SHARED_CONTEXT_CODEX');
    await page.locator('#command-provider').selectOption('claude');await send('SHARED_CONTEXT_CLAUDE');
    assert.equal(posts[1].replyTo,posts[0].requestId);assert.equal(posts[0].conversationId,posts[1].conversationId);
    await page.reload();await page.waitForFunction(()=>document.querySelectorAll('#command-history>li').length===2&&!document.getElementById('project-context-button').disabled);
    assert.match(await page.locator('#command-history').textContent(),/SHARED_CONTEXT_CODEX/);
    await page.locator('#project-context-button').click();assert.match(await page.locator('#project-memory-notes').inputValue(),/PROJECT_MEMORY_FIXTURE/);
    // Another tab updates the revision; the stale draft must survive a conflict.
    const other=await context.newPage();await other.goto('http://127.0.0.1:8799');await other.waitForFunction(()=>!document.getElementById('project-context-button').disabled);await other.locator('#project-context-button').click();
    await other.locator('#project-memory-notes').fill('Another tab saved');await other.locator('#project-memory-save').click();await other.waitForFunction(()=>document.getElementById('project-memory-status').textContent.startsWith('Saved.'));
    await page.locator('#project-memory-notes').fill('Keep my unsaved draft');await page.locator('#project-memory-save').click();await page.waitForFunction(()=>document.getElementById('project-memory-status').textContent.includes('another tab'));
    assert.equal(await page.locator('#project-memory-notes').inputValue(),'Keep my unsaved draft');await page.locator('#project-memory-reload').click();await page.waitForFunction(()=>document.getElementById('project-memory-notes').value==='Another tab saved');await page.locator('#project-context-close').click();await other.close();
    await page.locator('#command-routing').evaluate(e=>e.open=true);await page.locator('#command-provider').selectOption('codex');await page.locator('#command-role').selectOption('builder');await page.locator('#command-access').selectOption('workspace-write');
    await send('BROWSER_CHANGE');await page.getByRole('button',{name:'View diff for app.js'}).click();await page.waitForFunction(()=>document.getElementById('project-diff-content').textContent.includes('Browser fixture code change'));
    assert.match(await page.locator('#project-diff-note').textContent(),/may include changes made before this task/);assert.equal(await page.locator('#project-diff-content img').count(),0);await page.locator('#project-diff-close').click();
    // Automatic routing may now change provider without throwing away context.
    await page.locator('#command-provider').selectOption('auto');await page.locator('#command-role').selectOption('planner');await send('Please explain the project');assert.equal(posts.at(-1).provider,'claude');assert.equal(posts.at(-1).replyTo,posts.at(-2).requestId);assert.equal(posts.at(-1).access,'read-only');
    await page.locator('#command-routing').evaluate(e=>e.open=false);await page.screenshot({path:path.join(evidence,'office-chat-desktop.png'),fullPage:true});
    // A failed private restore prevents dropping context and provides a retry.
    await page.route('**/api/live/project',route=>route.abort());await page.reload();await page.waitForSelector('#project-context-retry:not([hidden])');await page.locator('#command-draft').fill('Preserve the conversation');assert.equal(await page.locator('#command-send').isDisabled(),true);
    await page.unroute('**/api/live/project');await page.locator('#project-context-retry').click();await page.waitForFunction(()=>!document.getElementById('project-context-button').disabled);assert.equal(await page.locator('#command-draft').inputValue(),'Preserve the conversation');assert.equal(await page.locator('#command-send').isEnabled(),true);
    for(const size of [{width:1000,height:768},{width:390,height:844},{width:844,height:390}]){
      await page.setViewportSize(size);assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true,`page overflow ${size.width}`);
      await page.locator('#project-context-button').click();assert.equal(await page.locator('#project-memory-save').isVisible(),true);await page.locator('#project-context-close').click();
      assert.equal(await page.locator('#commands-dialog').evaluate(e=>e.scrollWidth<=e.clientWidth),true);await page.locator('#commands-close').click();assert.equal(await page.locator('main').evaluate(e=>e.inert),false);await page.locator('#commands-toggle').click();
    }
    await page.screenshot({path:path.join(evidence,'office-chat-mobile-landscape.png'),fullPage:true});
    assert.equal(await page.locator('#command-history img').count(),0);assert.deepEqual(errors,[]);
    console.log('PASS: B dock and mobile; private notes persist; two offline providers receive shared context; chat restores refresh; note conflict preserves draft; real reported diff renders safely; automatic cross-provider follow-up; failed restore reconnect keeps draft.');
  }finally{await browser?.close();server.kill('SIGTERM');await new Promise(resolve=>{if(server.exitCode!==null)return resolve();server.once('exit',resolve);setTimeout(()=>{server.kill('SIGKILL');resolve();},5000).unref();});fs.rmSync(fixtures,{recursive:true,force:true});}
})().catch(error=>{console.error(error);process.exitCode=1;});
