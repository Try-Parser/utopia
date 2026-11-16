/* Browser + real local HTTP queue + offline native subprocess fixtures. */
const assert=require('node:assert/strict'),fs=require('node:fs'),os=require('node:os'),path=require('node:path');
const {spawn}=require('node:child_process'),{chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
const contract=require('./attachments.contract.json');
assert.equal(require('node:crypto').createHash('sha256').update(fs.readFileSync(path.join(__dirname,'attachments.contract.json'),'utf8').replace(/\r\n/g,'\n')).digest('hex'),'eef4b4972a12e6d053c06705636ace7d894cc65540c0268c2c252e3385bfea03');
const png='iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l1sAAAAASUVORK5CYII=';
const files=[{name:'screen.png',mimeType:'image/png',buffer:Buffer.from(png,'base64')},{name:'notes.txt',mimeType:'text/plain',buffer:Buffer.from('PRIVATE_ATTACHMENT_MARKER')}];
(async()=>{
  const directory=fs.mkdtempSync(path.join(os.tmpdir(),'utopia-attachments-'));
  const server=spawn('python3',['tests/fixtures/provider_world_server.py',directory],{stdio:'pipe'});
  let output='',stderr='',browser;server.stdout.on('data',data=>output+=data);server.stderr.on('data',data=>stderr+=data);
  const errors=[],requests=[];
  try{
    const deadline=Date.now()+12000;while(!output.includes('fixture ready')){if(Date.now()>deadline)throw Error(stderr||'Fixture startup failed');await new Promise(resolve=>setTimeout(resolve,30));}
    browser=await chromium.launch({headless:true,args:['--disable-webgl']});
    const context=await browser.newContext({viewport:{width:1440,height:1000},reducedMotion:'reduce'});
    await context.addInitScript(()=>{
      localStorage.setItem('agent-world.office-view.v1','top-down');
      window.SpeechRecognition=class{constructor(){window.capture=this;}start(){}stop(){this.onend();}abort(){}result(text){const row=[{transcript:text}];row.isFinal=true;this.onresult({results:[row],resultIndex:0});}};
    });
    const page=await context.newPage();page.on('pageerror',error=>errors.push(error.message));
    page.on('request',request=>{if(request.url().endsWith('/api/live/missions')&&request.method()==='POST')requests.push(request.postDataJSON());});
    await page.goto('http://127.0.0.1:8799');await page.waitForFunction(()=>LiveAgents.get().attachmentSupport===true);
    if(!await page.locator('#commands-dialog').evaluate(el=>el.open))await page.locator('#commands-toggle').click();await page.locator('#command-routing>summary').click();await page.locator('#command-provider').selectOption('codex');
    await page.locator('#command-routing').evaluate(el=>el.open=false);
    async function attach(selected){await page.locator('#command-file-input').setInputFiles(selected);await page.waitForFunction(()=>!document.getElementById('command-attachment-hint').textContent.includes('Reading'));}
    async function completed(count){await page.waitForFunction(count=>document.querySelectorAll('#command-history>li').length===count&&/\/ (Done|Could not finish|Timed out|Interrupted)$/.test(document.querySelector('#command-history>li:last-child strong').textContent),count);assert.match(await page.locator('#command-history>li:last-child strong').textContent(),/\/ Done$/,await page.locator('#command-history>li:last-child .command-answer').textContent());}
    // Shared vectors that have usable browser file content.
    const pdfReady=await page.evaluate(()=>LiveAgents.get().documentAttachments?.includes('pdf'));
    for(const vector of contract.vectors.filter(v=>v.accepted&&(v.type!=='application/pdf'||pdfReady))){
      await attach({name:vector.name,mimeType:vector.type,buffer:Buffer.from(vector.data,'base64')});
      assert.equal(await page.locator('#command-attachments li').count(),1);
      await page.getByRole('button',{name:`Remove ${vector.name}`,exact:true}).click();
    }
    await attach(files);assert.equal(await page.locator('#command-attachments li').count(),2);
    assert.equal(requests.length,0,'selecting attachments does not send');
    assert.equal(await page.locator('#command-send').isDisabled(),true,'files require a message');
    await page.screenshot({path:path.join(process.env.EVIDENCE_DIR||'/tmp','attachments-desktop.png')});
    await attach({name:'program.exe',mimeType:'application/octet-stream',buffer:Buffer.from('EXE')});
    assert.match(await page.locator('#command-error').textContent(),/not supported/);assert.equal(await page.locator('#command-attachments li').count(),2,'invalid batch preserves prior files');
    await attach({name:'large.txt',mimeType:'text/plain',buffer:Buffer.alloc(65537,120)});
    assert.match(await page.locator('#command-error').textContent(),/64 KiB/);
    await page.getByRole('button',{name:'Remove notes.txt',exact:true}).click();
    await attach(files[1]);
    await page.locator('#command-draft').fill('ATTACHMENT_CHECK');await page.locator('#command-send').click();await completed(1);
    assert.equal(await page.locator('#command-attachments li').count(),0);
    assert.match(await page.locator('.command-sent-files').textContent(),/screen.png.*notes.txt/);
    assert.equal(requests[0].attachments.length,2);
    assert.equal(await page.evaluate(()=>JSON.stringify(LiveAgents.get()).includes('PRIVATE_ATTACHMENT_MARKER')),false,'snapshots contain no original text');
    assert.equal(await page.evaluate(()=>LiveAgents.get().jobs[0].attachmentSummary.length),2);
    // Second native provider receives actual image blocks, not a pretend path reference.
    await page.locator('#command-routing').evaluate(el=>el.open=true);await page.locator('#command-provider').selectOption('claude');await page.locator('#command-routing').evaluate(el=>el.open=false);
    await attach(files);await page.locator('#command-draft').fill('ATTACHMENT_CHECK');
    await page.route('**/api/live/missions',async route=>{await route.fetch();await route.abort('failed');});
    await page.locator('#command-send').click();await page.waitForFunction(()=>document.getElementById('command-send').dataset.retry==='true');
    assert.equal(await page.locator('#command-attach').isDisabled(),true);
    assert.equal(await page.getByRole('button',{name:'Remove notes.txt',exact:true}).isDisabled(),true);
    assert.equal(await page.locator('#command-provider').isDisabled(),true);
    await page.unroute('**/api/live/missions');await page.locator('#command-send').click();await completed(2);
    assert.deepEqual(requests[1],requests[2],'uncertain retry preserves original provider, files and ID');
    assert.equal(await page.evaluate(()=>LiveAgents.get().jobs.length),2,'retry created no duplicate');
    // Server rejection keeps files/draft recoverable and renders the name as text.
    await attach({name:'<img onerror=alert(1)>.png',mimeType:'image/png',buffer:Buffer.from('not an image')});
    await page.locator('#command-draft').fill('Check this picture');await page.locator('#command-send').click();
    await page.waitForFunction(()=>document.getElementById('command-error').textContent.includes('Invalid PNG'));
    assert.equal(await page.locator('#command-attachments li').count(),1);
    assert.equal(await page.locator('#command-attachments img').count(),0);
    assert.equal(await page.locator('#command-draft').isEditable(),true);
    await page.locator('#command-attachments button').click();await page.locator('#command-draft').fill('');
    // Drop and paste attach files without sending; voice sends those selected bytes.
    await page.evaluate(()=>{const dt=new DataTransfer();dt.items.add(new File(['drop content'],'drop.txt',{type:'text/plain'}));document.querySelector('.command-input-shell').dispatchEvent(new DragEvent('drop',{dataTransfer:dt,bubbles:true,cancelable:true}));});
    await page.waitForFunction(()=>document.querySelectorAll('#command-attachments li').length===1);
    await page.evaluate(bytes=>{const dt=new DataTransfer();dt.items.add(new File([new Uint8Array(bytes)],'pasted.png',{type:'image/png'}));document.getElementById('command-draft').dispatchEvent(new ClipboardEvent('paste',{clipboardData:dt,bubbles:true,cancelable:true}));},Array.from(Buffer.from(png,'base64')));
    await page.waitForFunction(()=>document.querySelectorAll('#command-attachments li').length===2);
    const beforeVoice=requests.length;
    await page.locator('#command-voice').click();await page.evaluate(()=>{capture.result('Explain these attached files');capture.onspeechend();});
    assert.equal(await page.locator('#command-draft').inputValue(),'Explain these attached files');
    assert.equal(await page.locator('#command-attach').isDisabled(),true);
    await completed(3);assert.equal(requests.length,beforeVoice+1);assert.equal(requests.at(-1).attachments.length,2);
    // Real document bytes pass through the queue reader, then both native fixtures.
    const documents=contract.vectors.filter(v=>v.accepted&&['docx','xlsx','pptx',...(pdfReady?['pdf']:[])].includes(v.name.split('.').pop()));
    const documentFiles=documents.map(file=>({name:file.name,mimeType:file.type,buffer:Buffer.from(file.data,'base64')}));
    let count=3;
    for(const selected of ['codex','claude']){
      await page.locator('#command-routing').evaluate(el=>el.open=true);await page.locator('#command-provider').selectOption(selected);await page.locator('#command-routing').evaluate(el=>el.open=false);
      await attach(documentFiles);await page.locator('#command-draft').fill('DOCUMENT_CHECK');await page.locator('#command-send').click();await completed(++count);
      assert.equal(await page.evaluate(()=>JSON.stringify(LiveAgents.get()).includes('PRIVATE_DOCUMENT_MARKER')),false);
    }
    await attach({name:'broken.docx',mimeType:contract.documentTypes.docx,buffer:Buffer.from('PK\x03\x04broken')});
    await page.locator('#command-draft').fill('Read this document');await page.locator('#command-send').click();
    await page.waitForFunction(()=>document.querySelector('#command-history>li:last-child .command-answer')?.textContent.includes('document could not be read'));
    assert.match(await page.locator('#command-history>li:last-child strong').textContent(),/Could not finish/);
    assert.equal(await page.locator('#command-draft').isEditable(),true);
    const noPdf=await page.evaluate(()=>{const original=LiveAgents.get;try{LiveAgents.get=()=>({...original(),documentAttachments:['docx','xlsx','pptx']});CommandConsole.update();document.getElementById('command-file-input').dispatchEvent(new Event('change'));return document.getElementById('command-attachment-hint').textContent;}finally{LiveAgents.get=original;CommandConsole.update();}});
    assert.doesNotMatch(noPdf,/PDF\//,'unavailable PDF reader is not advertised');
    // All four chips and composer actions remain reachable at phone widths.
    await attach([...files,{name:'extra.txt',mimeType:'text/plain',buffer:Buffer.from('more')},{name:'last.txt',mimeType:'text/plain',buffer:Buffer.from('last')}]);
    assert.equal(await page.locator('#command-attach').isDisabled(),true);
    for(const viewport of [{width:320,height:740},{width:390,height:844},{width:740,height:360}]){
      await page.setViewportSize(viewport);await page.locator('#command-send').scrollIntoViewIfNeeded();
      assert.equal(await page.evaluate(()=>{const panel=document.getElementById('commands-dialog').getBoundingClientRect();return ['command-attach','command-voice','command-send','command-attachments'].every(id=>{const rect=document.getElementById(id).getBoundingClientRect();return rect.left>=panel.left&&rect.right<=panel.right&&rect.width>0;});}),true,'file controls fit the dock');
    }
    await page.setViewportSize({width:390,height:844});await page.screenshot({path:path.join(process.env.EVIDENCE_DIR||'/tmp','attachments-mobile.png')});
    while(await page.locator('#command-attachments button').count())await page.locator('#command-attachments button').first().click();
    const older=await page.evaluate(()=>{const original=LiveAgents.get;try{LiveAgents.get=()=>({...original(),attachmentSupport:undefined});CommandConsole.update();return {disabled:document.getElementById('command-attach').disabled,hint:document.getElementById('command-attachment-hint').textContent};}finally{LiveAgents.get=original;CommandConsole.update();}});
    assert.equal(older.disabled,true);assert.match(older.hint,/updated local Utopia server/);
    assert.deepEqual(errors,[]);
    if(process.env.REQUIRE_PDF==='1')assert.equal(pdfReady,true,'required PDF integration lane must not skip');
    console.log(`PASS: files/documents (${pdfReady?'PDF enabled':'Office only'}), shared vectors, both offline native transports, corruption errors, private snapshots, exact retry, drop/paste, voice auto-send, mobile/short layout and older backend guidance.`);
  }finally{await browser?.close();server.kill('SIGTERM');await new Promise(resolve=>{if(server.exitCode!==null)return resolve();server.once('exit',resolve);setTimeout(()=>{server.kill('SIGKILL');resolve();},5000).unref();});fs.rmSync(directory,{recursive:true,force:true});}
})().catch(error=>{console.error(error);process.exitCode=1;});
