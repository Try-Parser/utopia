/* Real responsive geometry against offline fixtures; never launches model tools. */
const fs=require('node:fs'),os=require('node:os'),path=require('node:path'),assert=require('node:assert/strict'),{spawn}=require('node:child_process');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
  const root=fs.mkdtempSync(path.join(os.tmpdir(),'utopia-layout-')),server=spawn('python3',['tests/fixtures/provider_world_server.py',root],{stdio:'pipe'});
  let output='',browser;server.stdout.on('data',data=>output+=data);server.stderr.on('data',data=>output+=data);
  const evidence=process.env.EVIDENCE_DIR||'/tmp',rows=[],errors=[];fs.mkdirSync(evidence,{recursive:true});
  try{
    const deadline=Date.now()+12000;while(!output.includes('fixture ready')){if(Date.now()>deadline)throw Error(output||'Fixture startup failed');await new Promise(r=>setTimeout(r,30));}
    browser=await chromium.launch({headless:true,args:['--disable-webgl']});
    const page=await browser.newPage({viewport:{width:1440,height:900},reducedMotion:'reduce'});page.on('pageerror',e=>errors.push(e.message));
    await page.addInitScript(()=>localStorage.setItem('agent-world.office-view.v1','top-down'));
    await page.goto('http://127.0.0.1:8799');await page.waitForFunction(()=>LiveAgents.get().providers.some(p=>p.available));
    assert.equal(await page.locator('#commands-dialog').evaluate(el=>el.open),true,'desktop starts with the chat dock open');
    assert.equal(await page.locator('#command-draft').evaluate(el=>el===document.activeElement),false,'startup does not focus typing or trigger a keyboard');
    assert.equal(await page.locator('#command-voice').getAttribute('aria-pressed'),'false');
    await page.locator('#commands-close').click();
    const phone=await browser.newPage({viewport:{width:390,height:844},reducedMotion:'reduce'});
    await phone.goto('http://127.0.0.1:8799');await phone.waitForFunction(()=>!!window.CommandConsole);
    assert.equal(await phone.locator('#commands-dialog').evaluate(el=>el.open),false,'compact startup leaves the office available');
    assert.equal(await phone.locator('main').evaluate(el=>el.inert),false);await phone.close();
    for(const docked of [false,true]){
      if(docked){await page.setViewportSize({width:1440,height:900});await page.locator('#commands-toggle').click();}
      for(const height of [900,640,360])for(const width of [320,390,740,999,1000,1024,1100,1280,1440,1920]){
        if(height===640&&width>=740)continue;
        await page.setViewportSize({width,height});
        await page.waitForFunction(()=>document.querySelector('main').inert===(document.getElementById('commands-dialog').open&&innerWidth<1000));
        const result=await page.evaluate(()=>{
          const main=document.querySelector('main');
          const rect=e=>{const r=e.getBoundingClientRect(),box={left:r.left,right:r.right,top:r.top,bottom:r.bottom},header=e.closest('.heading');if(header&&getComputedStyle(header).overflowY==='auto'){const clip=header.getBoundingClientRect();box.left=Math.max(box.left,clip.left);box.right=Math.min(box.right,clip.right);box.top=Math.max(box.top,clip.top);box.bottom=Math.min(box.bottom,clip.bottom);}return box;};
          const visible=e=>{const s=getComputedStyle(e),r=rect(e);return s.visibility!=='hidden'&&s.display!=='none'&&r.right>r.left&&r.bottom>r.top;};
          const controls=[...document.querySelectorAll('.heading>*,.toolbar,.scene-control-panel,.world-footer,.page-footer,#commands-toggle,#halloween-toggle,#commands-dialog')].filter(visible).filter(e=>!main.inert||!main.contains(e));
          const problems=[];
          for(let i=0;i<controls.length;i++)for(let j=i+1;j<controls.length;j++){
            const a=rect(controls[i]),b=rect(controls[j]);if(Math.min(a.right,b.right)-Math.max(a.left,b.left)>1&&Math.min(a.bottom,b.bottom)-Math.max(a.top,b.top)>1)problems.push(`Overlap: ${controls[i].id||controls[i].className} / ${controls[j].id||controls[j].className}`);
          }
          for(const group of controls){const r=rect(group);if(r.left<-.5||r.right>innerWidth+.5||r.top<-.5||r.bottom>innerHeight+.5)problems.push(`Outside viewport: ${group.id||group.className}`);}
          if(!main.inert){
            const floor=rect(main);for(const button of document.querySelectorAll('.office-controls button,.office-controls select,.header-actions button'))if(visible(button)){
              const r=rect(button);if(r.left<floor.left-.5||r.right>floor.right+.5||r.top<-.5||r.bottom>innerHeight+.5)problems.push(`Office control outside office: ${button.id}`);
            }
          }
          return {problems,groups:controls.map(e=>({name:e.id||e.className,...rect(e)}))};
        });
        rows.push({docked,width,height,...result});
        if(result.problems.length)await page.screenshot({path:path.join(evidence,`layout-failure-${docked}-${width}-${height}.png`)});
        assert.deepEqual(result.problems,[],JSON.stringify({docked,width,height,problems:result.problems}));
        if(height===900&&[390,1000,1280].includes(width))await page.screenshot({path:path.join(evidence,`layout-${docked?'docked':'closed'}-${width}.png`)});
      }
    }
    await page.setViewportSize({width:320,height:360});await page.locator('#commands-close').click();
    await page.locator('#computers-toggle').click();assert.equal(await page.locator('#computer-dialog').evaluate(el=>el.open),true,'short-window header scroll keeps every action reachable');await page.keyboard.press('Escape');
    await page.setViewportSize({width:1024,height:900});await page.locator('#commands-toggle').click();
    const angle=await page.locator('#camera-angle').textContent();await page.locator('#camera-left').click();assert.notEqual(await page.locator('#camera-angle').textContent(),angle);
    const paused=await page.locator('#motion-toggle').getAttribute('aria-pressed');await page.locator('#motion-toggle').click();assert.notEqual(await page.locator('#motion-toggle').getAttribute('aria-pressed'),paused);
    assert.deepEqual(errors,[]);fs.writeFileSync(path.join(evidence,'layout-geometry.json'),JSON.stringify(rows,null,2));
    console.log(`PASS: ${rows.length} docked/closed width-height combinations without overlapping/out-of-bounds controls; camera/movement interaction retained.`);
  }finally{await browser?.close();server.kill('SIGTERM');await new Promise(r=>{if(server.exitCode!==null)return r();server.once('exit',r);setTimeout(()=>{server.kill('SIGKILL');r();},5000).unref();});fs.rmSync(root,{recursive:true,force:true});}
})().catch(e=>{console.error(e);process.exitCode=1;});
