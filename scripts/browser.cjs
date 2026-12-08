'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {spawnSync} = require('node:child_process');
const { waitForResult, selectSubmittedTask, checkResultIdentity } = require('./browser_wait.cjs');
(async () => {
  const timeoutSeconds = Number(process.env.T2I_TASK_TIMEOUT_SECONDS);
  if (!Number.isSafeInteger(timeoutSeconds) || timeoutSeconds <= 0) throw new Error('Explicit positive T2I_TASK_TIMEOUT_SECONDS required');
  const report = {passed:false, phase:'login', task_timeout_seconds:timeoutSeconds};
  const save = () => {if (process.env.T2I_EVIDENCE_PATH) fs.writeFileSync(process.env.T2I_EVIDENCE_PATH,JSON.stringify(report,null,2)+'\n');};
  save();
  const username = process.env.APP_USERNAME;
  const password = process.env.APP_PASSWORD;
  delete process.env.APP_PASSWORD;
  if (!username || !password) throw new Error('APP_USERNAME and APP_PASSWORD must be non-empty environment variables');
  const {chromium} = require('playwright');
  const browser = await chromium.launch({headless: true, ...(process.env.CHROME_PATH ? {executablePath: process.env.CHROME_PATH} : {})});
  const context = await browser.newContext({acceptDownloads: true});
  const base = process.env.BASE_URL || 'http://localhost:18088';
  const page = await context.newPage({viewport:{width:1440,height:1000}});
  const rum = process.env.T2I_RUM_MODE ? await require('./rum_browser.cjs').setupRum(context, page, base, process.env.T2I_RUM_MODE, password, report) : null;
  if (!rum) await context.route('**/*', route => new URL(route.request().url()).origin === new URL(base).origin ? route.continue() : route.abort());
  const fixture=process.env.T2I_TEST_FIXTURE==='1';
  let taskToCleanup=null, bindingVerified=false;
  const cleanupTask=async()=>{
    if (!taskToCleanup) return;
    if (!fixture && !bindingVerified) {report.remaining_task_id=taskToCleanup;save();return;}
    const id=taskToCleanup;taskToCleanup=null;
    try {
      const response=await context.request.delete(base+'/api/tasks/'+id,{headers:{Origin:base},timeout:5000});
      if (![202,404].includes(response.status())) {console.error(JSON.stringify({remaining_test_task:id,status:response.status()}));process.exitCode=1;}
    } catch {console.error(JSON.stringify({remaining_test_task:id,cleanup:'failed'}));process.exitCode=1;}
  };
  const stop=()=>{void cleanupTask().finally(()=>browser.close()).finally(()=>process.exit(1));};
  process.once('SIGTERM',stop);process.once('SIGINT',stop);
  const errors=[];
  page.on('pageerror',e=>errors.push(e.message));
  page.on('dialog',d=>d.accept());
  try {
    await page.goto(base);
    if (rum) await rum.ready();
    await page.locator('#login-user').fill(username);
    await page.locator('#login-password').fill(password);
    await page.locator('#login-button').click();
    await page.locator('#studio-view').waitFor({state:'visible'});
    if (rum) await rum.identity('login', username);
    // Force an auxiliary history failure after a successful real submission.
    let failHistory=false;
    await page.route('**/api/tasks',async route=>{
      if(route.request().method()==='POST') {failHistory=true;await route.continue();}
      else if(failHistory) await route.fulfill({status:503,json:{error:'history temporarily unavailable'}});
      else await route.continue();
    });
    await page.locator('[data-prompt]').first().click();
    if (rum) await page.locator('#prompt').fill('private-rum-input-' + Date.now() + ' a red house in a green meadow');
    const captureOption = page.locator('#capture-profile');
    assert.equal(await captureOption.isChecked(), false);
    if (process.env.T2I_TEST_PROFILE) await captureOption.check();
    const submitted=page.waitForResponse(r=>r.url().endsWith('/api/tasks')&&r.request().method()==='POST');
    if (['live', 'init-failure'].includes(process.env.T2I_RUM_MODE)) await page.locator('#generate-button').press('Enter');
    else await page.locator('#generate-button').click();
    const task=await (await submitted).json();
    assert.ok(task.task_id);
    taskToCleanup=task.task_id;
    report.task_id=task.task_id;report.phase='task-wait';save();
    if (!fixture) {
      const capture=spawnSync(process.env.T2I_BINDING_PYTHON,['tests/otel_acceptance.py'],{input:JSON.stringify(task),encoding:'utf8',timeout:30000,env:process.env});
      assert.equal(capture.status,0,capture.stderr);
      report.published_context=JSON.parse(capture.stdout);save();
    }
    const taskDeadline=Date.now()+timeoutSeconds*1000;
    await page.waitForFunction(()=>document.getElementById('history-error').textContent.includes('历史刷新失败'));
    assert.equal(await page.locator('#generate-error').textContent(),'');
    assert.equal(await captureOption.isChecked(), Boolean(process.env.T2I_TEST_PROFILE));
    await page.unroute('**/api/tasks');
    // A newer task may become the default selection after reloading.
    let pollFailures=0;
    if(fixture) await page.route('**/api/tasks/'+task.task_id,async route=>{
      if(route.request().method()==='GET' && pollFailures++===0) return route.fulfill({status:503,json:{error:'任务服务暂不可用'}});
      return route.continue();
    });
    if(fixture) await page.route('**/api/tasks',async route=>{
      if(route.request().method()!=='GET') return route.continue();
      const response=await route.fetch();const tasks=await response.json();
      await route.fulfill({json:[{...task,task_id:'e'.repeat(32),status:'succeeded',stage:'succeeded',image_url:null,created_ms:task.created_ms+1},...tasks.map(item=>item.task_id===task.task_id?{...item,status:'running',stage:'inference',image_url:null}:item)]});
    });
    await page.reload();
    if (rum) await rum.ready();
    await page.locator('#studio-view').waitFor({state:'visible'});
    if (rum) await rum.identity('restore', username);
    assert.equal(await captureOption.isChecked(), false);
    await selectSubmittedTask(page, task.task_id);
    if(fixture) await page.unroute('**/api/tasks');
    if(fixture) {
      await page.waitForFunction(()=>document.getElementById('poll-error').textContent.includes('任务服务暂不可用'));
      assert.equal(await page.locator('#generate-error').textContent(),'');
    }
    await waitForResult(page, task.task_id, taskDeadline);
    assert.equal(await page.locator('#poll-error').textContent(),'');
    if(fixture) {await page.unroute('**/api/tasks/'+task.task_id);report.poll_recovery=true;}

    report.phase='results';save();
    assert.equal(await page.locator('#status-badge').textContent(),'已完成');
    await page.waitForFunction(()=>{const img=document.getElementById('result-image');return img?.complete&&img.naturalWidth===256&&img.naturalHeight===256;},null,{timeout:10000});
    const imageUrl=await checkResultIdentity(page,task.task_id);
    if (rum) await rum.rotate(); // Custom attribution must survive a genuine RUM session change.
    if (process.env.T2I_SCREENSHOT) await page.screenshot({path:process.env.T2I_SCREENSHOT,fullPage:true});
    const downloaded=page.waitForEvent('download');
    await page.locator('#download-image').click();
    const download=await downloaded;
    assert.equal(await download.failure(),null);
    assert.equal(download.url(),imageUrl);
    if (rum) {
      const repeated = page.waitForEvent('download');
      await page.locator('#download-image').click(); await repeated;
      await page.locator('#refresh').click(); // Re-observing the terminal state must not double count.
    }
    if (rum && fixture) {
      const historical = {...task, task_id:'f'.repeat(32), status:'succeeded', image_url: new URL(imageUrl).pathname};
      await page.route('**/api/tasks', async route => route.request().method() === 'GET' ? route.fulfill({json:[historical]}) : route.continue());
      await page.locator('#refresh').click();
      await page.locator(`[data-task-id="${historical.task_id}"] .history-open`).click();
      const historicDownload = page.waitForEvent('download');
      await page.locator('#download-image').click(); await historicDownload;
      await page.unroute('**/api/tasks'); await page.locator('#refresh').click();
      await selectSubmittedTask(page, task.task_id);
    }
    const detailResponse=await context.request.get(base+'/api/tasks/'+task.task_id);
    assert.equal(detailResponse.status(),200);
    const detail=await detailResponse.json();
    for(const key of ['task_id','prompt','created_ms','group_id']) assert.equal(detail[key],task[key]);
    assert.equal(detail.status,'succeeded');
    assert.equal(new URL(detail.image_url,base).href,imageUrl);
    report.task_identity_verified=true;
    report.image_url=imageUrl;report.download_url=download.url();
    if(!fixture) {
      report.phase='target-binding';save();
      const binding=spawnSync(process.env.T2I_BINDING_PYTHON,['scripts/task_binding.py'],{input:JSON.stringify(task),encoding:'utf8',timeout:60000,env:process.env});
      if(binding.error || binding.status!==0) throw Object.assign(new Error('Target task binding failed; task retained for investigation'),{phase:'target-binding'});
      bindingVerified=true;report.target_binding_verified=true;save();
    }
    if (process.env.T2I_TEST_PROFILE) {
      report.phase='profile';save();
      try {
        report.profile=await require('./profile_browser.cjs').checkProfile(browser,page,context,base,task, evidence => {
          report.profile=evidence;save();
        });
        save();
      } catch (error) { error.phase='profile'; throw error; }
    }
    if(fixture) {
      // A completed different task must not hide failure of the submitted task.
      const alternate=await context.newPage();
      await alternate.setContent('<dl id="execution-fields"><dd>other</dd></dl><span id="status-badge">已完成</span>');
      await assert.rejects(waitForResult(alternate,task.task_id,Date.now()+1000),e=>e.phase==='task-identity');
      await alternate.locator('#execution-fields dd').evaluate((el,id)=>el.textContent=id,task.task_id);
      await alternate.locator('#status-badge').evaluate(el=>el.textContent='失败');
      await assert.rejects(waitForResult(alternate,task.task_id,Date.now()+1000),e=>e.phase==='task-failed');
      await alternate.close();
      report.concurrent_task_guard=true;
    }
    const card=page.locator(`[data-task-id="${task.task_id}"]`);
    await card.getByRole('button',{name:'删除',exact:true}).click();
    await card.waitFor({state:'detached'});
    taskToCleanup=null;
    // A controlled API response tests the browser's handling of racing batch states.
    const a='a'.repeat(32),b='b'.repeat(32),c='c'.repeat(32),d='d'.repeat(32);
    const fake=id=>({task_id:id,prompt:'batch response check',status:'queued',stage:'queued',progress:0,created_ms:Date.now(),group_id:'group-a'});
    let batchRefreshFails=false;
    await page.route('**/api/tasks',route=>route.request().method()==='GET'?(batchRefreshFails?route.fulfill({status:503,json:{error:'history temporarily unavailable'}}):route.fulfill({json:[fake(a),fake(b),fake(c),fake(d)]})):route.continue());
    await page.route('**/api/tasks/delete',route=>{batchRefreshFails=true;return route.fulfill({json:{accepted:[d],failed:[{task_id:a,status:404},{task_id:b,status:409},{task_id:c,status:503}]}});});
    await page.locator('#refresh').click();
    await page.locator(`[data-task-id="${a}"]`).waitFor();
    await page.locator('#select-all').check();
    await page.locator('#delete-selected').click();
    await page.waitForFunction(()=>document.getElementById('delete-error').textContent.includes('服务暂不可用'));
    const error=await page.locator('#delete-error').textContent();
    for(const id of [a,b,c]) assert.ok(error.includes(id));
    for(const message of ['任务不存在或已删除','正在执行','服务暂不可用']) assert.ok(error.includes(message));
    await page.waitForFunction(()=>document.getElementById('history-error').textContent.includes('历史刷新失败'));
    assert.equal(await page.locator(`[data-task-id="${d}"]`).count(),0);
    batchRefreshFails=false;
    await page.locator('#refresh').click();
    await page.waitForFunction(()=>document.getElementById('history-error').textContent==='');
    assert.equal(await page.locator('#delete-error').textContent(),error);
    await page.setViewportSize({width:390,height:844});
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
    // An earlier session's delayed 401 must not log out a newly signed-in session.
    let held, resolveHeld;
    const captured=new Promise(resolve=>{resolveHeld=resolve;});
    await page.route('**/api/tasks', async route=>{
      if (!held && route.request().method()==='GET') {held=route;resolveHeld();}
      else await route.fallback();
    });
    await page.locator('#refresh').click();
    await captured;
    await page.locator('#logout').click();
    await page.locator('#login-form').waitFor({state:'visible'});
    await page.locator('#login-user').fill(username);
    await page.locator('#login-password').fill(password);
    await page.locator('#login-button').click();
    await page.locator('#studio-view').waitFor({state:'visible'});
    const oldResponse=page.waitForResponse(r=>r.status()===401 && r.url().endsWith('/api/tasks'));
    await held.fulfill({status:401,json:{error:'old session expired'}});
    await oldResponse;
    await page.locator('#refresh').click();
    await page.locator(`[data-task-id="${a}"]`).waitFor();
    assert.equal(await page.locator('#studio-view').isVisible(),true);
    await page.locator('#logout').click();
    await page.locator('#login-form').waitFor({state:'visible'});
    if (rum) { await rum.identity('logout', ''); await rum.finish(); }
    assert.deepEqual(errors,[]);
    Object.assign(report,{passed:true,phase:'complete'});save();
    console.log(JSON.stringify({poll_recovery:fixture,task_identity_verified:true,concurrent_task_guard:fixture,submission_history_failure_isolated:true,batch_history_failure_isolated:true,task_id:task.task_id,login:true,session_restore:true,png_256:true,inference:process.env.T2I_TEST_FIXTURE?"fixture":"deployed-worker",download:true,history_delete:true,batch_failure_feedback:true,mobile_layout:true,stale_session_response:true,logout:true}));
  } catch(error) {
    report.phase=error.phase||'error';report.error=error.message;save();
    if(error.phase==='acceptance-timeout') taskToCleanup=null; // identity retained; do not cancel a healthy task
    throw error;
  } finally { await cleanupTask(); await browser.close(); process.removeListener('SIGTERM',stop);process.removeListener('SIGINT',stop); }
})().catch(e=>{console.error(e);process.exitCode=1;});
