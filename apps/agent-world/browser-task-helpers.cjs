/* User-facing task entry shared by office regression journeys. */
async function openTask(page){
  if(!await page.locator('#commands-dialog').evaluate(el=>el.open)){
    if(await page.locator('#office-sidebar').evaluate(el=>el.classList.contains('open')))await page.locator('#office-sidebar-close').click();
    await page.locator('#commands-toggle').click();
  }
  await page.locator('#command-draft').focus();
  if(!await page.locator('#command-routing').evaluate(el=>el.open))await page.locator('#command-routing>summary').click();
}
async function showJournal(page){
  if(await page.locator('#commands-dialog').evaluate(el=>el.open))await page.locator('#commands-close').click();
  if(!await page.locator('#office-sidebar').evaluate(el=>el.classList.contains('open')))await page.locator('#office-feed-toggle').click();
  if(!await page.locator('#work-tray').evaluate(el=>el.open))await page.locator('#work-tray>summary').click();
}
async function submitTask(page,title,{role='planner',access='read-only',observeWorking=false}={}){
  await openTask(page);await page.locator('#command-draft').fill(title);await page.locator('#command-role').selectOption(role);await page.locator('#command-access').selectOption(access);
  if(observeWorking){
    // Observe the exact worker before journal gestures can outlast a short task.
    await Promise.all([
      page.waitForFunction(({title,role})=>{
        const job=LiveAgents.get().jobs.find(j=>j.title===title);
        return job?.role===role&&OfficeWorldView.getState().some(a=>a.id===`job-${job.id}`&&a.role===role&&a.working);
      },{title,role},{timeout:30000}),
      page.locator('#command-send').click()
    ]);
  }else await page.locator('#command-send').click();
  await page.waitForFunction(title=>LiveAgents.get().jobs.some(j=>j.title===title),title);
  const job=await page.evaluate(title=>LiveAgents.get().jobs.find(j=>j.title===title),title);await showJournal(page);return job;
}
async function minimizeChat(page){
  if(await page.locator('#commands-dialog').evaluate(el=>el.open)){
    await page.locator('#commands-close').click();
    await page.waitForFunction(()=>!document.getElementById('commands-dialog').open&&!document.querySelector('main').inert);
    await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
  }
}
module.exports={openTask,submitTask,showJournal,minimizeChat};
