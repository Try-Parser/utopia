/* Local fixture preview. Decorative SVG anchors use the active scene projection. */
const fs=require('node:fs'),os=require('node:os'),path=require('node:path'),assert=require('node:assert/strict'),{spawn}=require('node:child_process');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
  const root=fs.mkdtempSync(path.join(os.tmpdir(),'utopia-halloween-')),server=spawn('python3',['tests/fixtures/provider_world_server.py',root],{stdio:'pipe'});
  let output='',browser;server.stdout.on('data',data=>output+=data);server.stderr.on('data',data=>output+=data);
  const evidence=process.env.EVIDENCE_DIR||'/tmp',errors=[];fs.mkdirSync(evidence,{recursive:true});
  try{
    const end=Date.now()+12000;while(!output.includes('fixture ready')){if(Date.now()>end)throw Error(output||'Fixture startup failed');await new Promise(r=>setTimeout(r,30));}
    browser=await chromium.launch({headless:true,args:['--use-angle=swiftshader','--enable-unsafe-swiftshader']});
    const page=await browser.newPage({viewport:{width:1280,height:900},reducedMotion:'reduce'});page.on('pageerror',e=>errors.push(e.message));
    await page.addInitScript(()=>{if(!localStorage.getItem('agent-world.office-view.v1'))localStorage.setItem('agent-world.office-view.v1','top-down');localStorage.setItem('agent-world.office-angle.v1','170');});
    await page.goto('http://127.0.0.1:8799');await page.waitForFunction(()=>LocalSessions.get().scannedAt&&OfficeWorldView.getSceneLayout().stations.length>0);
    assert.equal(await page.locator('[data-halloween-kind=pumpkin]').count(),18,'room, welcome and cafe pumpkins are independent of banner selection');assert.ok(await page.locator('[data-halloween-kind=web]').count()>=6);
    assert.ok(await page.locator('[data-halloween-kind=bat]').count()>=6);assert.equal(await page.locator('[data-halloween-kind=banner]').count(),1);
    assert.equal(await page.locator('[data-halloween-decor]').evaluate(el=>getComputedStyle(el).pointerEvents),'none');
    assert.equal(await page.locator('[data-halloween-kind=web]').first().getAttribute('data-wall-anchored'),'north');
    assert.match(await page.locator('[data-halloween-kind=web]').first().getAttribute('transform'),/^matrix\(/,'SVG fallback projects the wall plane, not only its origin');
    for(const kind of ['web','bat','banner'])assert.equal(await page.locator(`[data-halloween-kind=${kind}]`).first().evaluate(el=>{const m=el.transform.baseVal.consolidate().matrix;return Math.abs(m.a*m.d-m.b*m.c)>0.01;}),true,'flat-view holiday artwork must not collapse to a line');
    assert.ok(await page.locator('.office-character[data-costume] .halloween-costume').count()>0);
    const fallbackCostumes=await page.locator('.office-character').evaluateAll(elements=>elements.map(el=>({id:el.dataset.office,costume:el.dataset.costume})));
    const layout=await page.evaluate(()=>JSON.stringify({stations:OfficeWorldView.getLayout().stations,doors:OfficeWorldView.getLayout().doorways}));
    await page.screenshot({path:path.join(evidence,'halloween-top-down.png')});
    await page.locator('#halloween-toggle').click();assert.equal(await page.locator('[data-halloween-decor]').count(),0);
    assert.equal(await page.evaluate(()=>JSON.stringify({stations:OfficeWorldView.getLayout().stations,doors:OfficeWorldView.getLayout().doorways})),layout,'decoration never changes routing geometry');
    await page.reload();await page.waitForFunction(()=>LocalSessions.get().scannedAt);assert.equal(await page.locator('#halloween-toggle').getAttribute('aria-pressed'),'false');
    await page.locator('#halloween-toggle').focus();await page.keyboard.press('Space');assert.equal(await page.locator('#halloween-toggle').getAttribute('aria-pressed'),'true');
    await page.locator('#camera-view').selectOption('isometric');
    await page.waitForFunction(()=>OfficeWorldView.getSceneLayout().backend==='webgl');
    assert.equal(await page.evaluate(()=>Office3D.diagnostics().active),true,'preview uses real WebGL office');
    await page.waitForFunction(()=>Office3D.diagnostics().actors.length>0&&Office3D.diagnostics().halloween.anchors.length>0);
    assert.equal(await page.locator('[data-halloween-decor]').count(),0,'3D has no duplicate screen overlay');
    const first=await page.evaluate(()=>Office3D.diagnostics());
    const visibleDecor=data=>{
      for(const kind of ['web','bat','banner','lights','ghost','pumpkin'])assert.ok(data.halloween.anchors.some(a=>a.kind===kind&&a.visible),`${kind} must remain visible around the office at every angle`);
    };
    visibleDecor(first);
    await page.screenshot({path:path.join(evidence,'halloween-restored-default.png'),timeout:90000});
    const stable=anchors=>anchors.map(({kind,roomId,side,x,y,height,rotation})=>({kind,roomId,side,x,y,height,rotation}));
    assert.ok(first.halloween.anchors.filter(a=>a.kind==='web').length>=6);
    assert.ok(first.actors.every(a=>a.costume.visible&&a.costume.parented));
    const identities=first.actors.map(a=>({id:a.id,appearance:a.appearance,costume:a.costume.kind}));
    for(let turn=0;turn<12;turn++){
      const before=await page.evaluate(()=>Office3D.diagnostics().camera);
      await page.locator('#camera-left').click();await page.waitForFunction(before=>{const camera=Office3D.diagnostics().camera;return camera.x!==before.x||camera.z!==before.z;},before);
      const rotated=await page.evaluate(()=>Office3D.diagnostics());
      visibleDecor(rotated);
      assert.deepEqual(stable(rotated.halloween.anchors),stable(first.halloween.anchors),'decorations keep world positions and wall orientation at every camera angle');
      assert.deepEqual(rotated.actors.map(a=>({id:a.id,appearance:a.appearance,costume:a.costume.kind})),identities,'rotation preserves worker identity and outfit');
      for(const anchor of rotated.halloween.anchors.filter(a=>a.side!=='floor'&&a.visible)){
        const wall=rotated.circulation.walls.find(w=>w.roomId===anchor.roomId&&w.side===anchor.side);
        if(wall)assert.ok(wall.height>=anchor.height,'wall-cut decoration cannot float above its wall');
      }
    }
    await page.locator('#halloween-toggle').click();
    await page.waitForFunction(()=>!Office3D.diagnostics().halloween.enabled&&Office3D.diagnostics().actors.every(a=>!a.costume.visible));
    assert.equal(await page.evaluate(()=>Office3D.diagnostics().halloween.anchors.some(a=>a.visible)),false);
    await page.locator('#halloween-toggle').click();
    await page.waitForFunction(()=>Office3D.diagnostics().actors.every(a=>a.costume.visible));
    assert.deepEqual(await page.locator('.office-character').evaluateAll(elements=>elements.map(el=>({id:el.dataset.office,costume:el.dataset.costume}))),fallbackCostumes,'renderer switch keeps assigned outfits');
    await page.screenshot({path:path.join(evidence,'halloween-office.png'),timeout:90000});
    if(!await page.locator('#commands-dialog').evaluate(el=>el.open))await page.locator('#commands-toggle').click();await page.setViewportSize({width:390,height:844});assert.equal(await page.locator('#commands-dialog').isVisible(),true);
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
    assert.deepEqual(errors,[]);console.log('PASS: visible webs/bats/banner/lights at default170 and twelve30degree steps/full360, stable wall/floor mounts and cutaways, non-collapsed topdown SVG artwork, costumes/toggle/routing unchanged.');
  }finally{await browser?.close();server.kill('SIGTERM');await new Promise(resolve=>{if(server.exitCode!==null)return resolve();server.once('exit',resolve);setTimeout(()=>{server.kill('SIGKILL');resolve();},5000).unref();});fs.rmSync(root,{recursive:true,force:true});}
})().catch(error=>{console.error(error);process.exitCode=1;});
