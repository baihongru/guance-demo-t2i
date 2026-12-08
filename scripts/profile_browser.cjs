'use strict';
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs/promises');
const {gunzipSync} = require('node:zlib');

async function checkProfile(browser, studio, context, base, task, progress) {
  const id = task.task_id;
  await studio.locator('#profile-status').filter({hasText:'可分析'}).waitFor({timeout:45000});
  assert.equal(await studio.locator('a[href*="/profile"], a[href*="/profiles"]').count(), 0);
  const path = '/api/tasks/' + id;
  const detail = await (await context.request.get(base + path)).json();
  const summary = (await (await context.request.get(base + '/api/tasks')).json()).find(item => item.task_id === id);
  assert.equal(summary.profile_status, 'ready');
  assert.equal(summary.profile_metadata, undefined);
  assert.equal(summary.profile_error, undefined);
  for (const suffix of ['/profile/view', '/profile/file']) {
    assert.equal((await context.request.get(base + path + suffix)).status(), 404);
  }
  assert.equal((await context.request.get(base + '/profiles/view')).status(), 404);

  const origin = process.env.PROFILE_BASE_URL;
  const token = process.env.PROFILE_READ_TOKEN;
  assert.ok(origin && token, 'independent Profile origin and read credential required');
  assert.notEqual(new URL(origin).origin, new URL(base).origin);
  assert.ok((await context.cookies(base + '/api/me')).some(cookie => cookie.name === 't2i_session'));
  assert.ok(!(await context.cookies(origin + '/profiles/view')).some(cookie => cookie.name === 't2i_session'));
  const guest = await browser.newContext({acceptDownloads:true});
  try {
    await guest.route('**/*', route => new URL(route.request().url()).origin === new URL(origin).origin ? route.continue() : route.abort());
    const filePath = origin + '/profiles/tasks/' + id + '/file';
    for(const headers of [{}, {Authorization:'Bearer invalid-token'}]) {
      assert.equal((await guest.request.get(filePath, {headers})).status(),401);
    }
    assert.equal((await guest.request.get(origin + '/profiles/perfetto/')).status(),401);
    const viewer = await guest.newPage();
    const entry = origin + '/profiles/view?task_id=' + id + '&token=' + encodeURIComponent(token);
    try {
      const response = await viewer.goto(entry);
      assert.equal(response.status(), 200);
      await viewer.locator('#download:enabled').waitFor({timeout:15000});
    } catch {
      throw new Error('Independent Profile link did not load');
    }
    assert.equal(new URL(viewer.url()).searchParams.has('token'), false);
    const copied = await guest.newPage();
    await copied.goto(viewer.url());
    await copied.getByText('请从原始 Profile 联动链接打开', {exact:true}).waitFor();
    assert.equal(await copied.locator('#download').isDisabled(), true);
    await copied.close();
    assert.equal(await viewer.getByRole('heading', {level:1, name:'Profile', exact:true}).count(), 1);
    assert.equal(await viewer.locator('#task-info').isVisible(), false);
    await viewer.locator('#toggle-info').click();
    assert.equal(await viewer.locator('#task-info').isVisible(), true);
    await viewer.locator('#spans-tab').click();
    assert.equal(await viewer.locator('#correlation').isVisible(), true);
    await viewer.locator('#spans-tab').press('ArrowLeft');
    assert.equal(await viewer.locator('#overview-tab').getAttribute('aria-selected'), 'true');
    await viewer.locator('#metadata summary').click();
    assert.deepEqual(JSON.parse(await viewer.locator('#metadata pre').textContent()), detail.profile_metadata);
    await viewer.locator('#close-info').click();
    await viewer.locator('#focus').click();
    assert.equal(await viewer.locator('.summary').isVisible(), false);
    await viewer.locator('#focus').click();
    assert.equal(await viewer.locator('.summary').isVisible(), true);
    // The asset cookie cannot authorize data reads or Worker upload routes.
    assert.equal((await guest.request.get(filePath)).status(),401);
    assert.equal((await guest.request.put(origin + '/internal/profiles/' + id,
      {headers:{Authorization:'Bearer ' + token}, data:'invalid'})).status(),401);
    const downloaded = viewer.waitForEvent('download');
    await viewer.locator('#download').click();
    const file = await downloaded;
    assert.equal(file.suggestedFilename(), id + '.json.gz');
    const compressed = await fs.readFile(await file.path());
    const payload = JSON.parse(gunzipSync(compressed, {maxOutputLength:128<<20}));
    const metadata = payload.t2i;
    assert.deepEqual(metadata, detail.profile_metadata);
    assert.equal(metadata.task_id, id);
    assert.equal(metadata.group_id, task.group_id);
    assert.ok(metadata['service.instance.id']);
    assert.match(metadata.trace_id, /^[0-9a-f]{32}$/);
    assert.match(metadata.pipeline_span_id, /^[0-9a-f]{16}$/);
    const cpu = payload.traceEvents.filter(event => event.cat === 'cpu_op');
    assert.ok(cpu.length > 0);
    assert.ok(metadata.boundaries['model denoise step'].recorded.length > 0);
    let spanCount = 0;
    for(const [name, boundary] of Object.entries(metadata.boundaries)) {
      assert.ok(boundary.recorded.length <= metadata.max_calls_per_boundary);
      for (const record of boundary.recorded) {
        assert.match(record.span_id, /^[0-9a-f]{16}$/);
        assert.ok(payload.traceEvents.some(event => event.name === name + ' #' + record.call));
        assert.ok((await viewer.locator('#spans').textContent()).includes(record.span_id));
        spanCount++;
      }
    }
    const record = await guest.request.get(origin + '/profiles/tasks/' + id + '/detail', {headers:{Authorization:'Bearer ' + token}});
    assert.equal(record.status(),200);
    assert.deepEqual((await record.json()).profile_metadata, metadata);
    const evidence = {profile_origin:origin, compressed_bytes:compressed.length, sha256:crypto.createHash('sha256').update(compressed).digest('hex'),
      cpu_events:cpu.length, metadata, api_and_service_metadata_match:true, browser_file_download:true,
      guest_link_discarded_token:true, blocked_unauthenticated_reads:true, protected_perfetto:true,
      studio_has_no_analysis_entry:true, studio_proxy_removed:true, correlated_span_markers:spanCount};
    progress(evidence);
    // No analyze click: the service opens its built-in Perfetto automatically.
    const perfetto = viewer.frameLocator('#perfetto');
    await perfetto.locator('.pf-minimap__drag-handle').first().waitFor({state:'visible',timeout:45000});
    await viewer.locator('#empty').waitFor({state:'hidden'});
    // Restore from this history entry even if the asset session cookie has expired.
    await guest.clearCookies({name:'t2i_profile_assets'});
    assert.equal((await viewer.reload()).status(), 200);
    assert.equal(new URL(viewer.url()).searchParams.has('token'), false);
    await perfetto.locator('.pf-minimap__drag-handle').first().waitFor({state:'visible',timeout:45000});
    await viewer.locator('#empty').waitFor({state:'hidden'});
    await perfetto.locator('a[href="#!/query"]').click({timeout:30000});
    const editor = perfetto.locator('.cm-content');
    await editor.fill("select case when count(*) > 0 then 'T2I_CPU_EVENTS_PRESENT' else 'T2I_CPU_EVENTS_MISSING' end as result from slice where category = 'cpu_op'");
    await editor.press('ControlOrMeta+Enter');
    await perfetto.getByText('T2I_CPU_EVENTS_PRESENT', {exact:true}).first().waitFor({timeout:20000});
    const desktopSize = await viewer.locator('#perfetto').boundingBox();
    assert.ok(desktopSize.height > viewer.viewportSize().height * .75);
    if (process.env.T2I_EVIDENCE_PATH) await viewer.screenshot({path:process.env.T2I_EVIDENCE_PATH.replace(/\.json$/, '-profile-desktop.png')});
    await viewer.setViewportSize({width:390,height:844});
    await viewer.locator('#toggle-info').click();
    await viewer.locator('#spans-tab').click();
    assert.equal(await viewer.locator('#correlation').isVisible(), true);
    assert.ok(await viewer.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    if (process.env.T2I_EVIDENCE_PATH) await viewer.screenshot({path:process.env.T2I_EVIDENCE_PATH.replace(/\.json$/, '-profile-mobile.png')});
    await viewer.locator('#close-info').click();
    assert.equal(await viewer.locator('#task-info').isVisible(), false);
    return {...evidence,perfetto_cpu_sql:true,perfetto_auto_open:true,reload_restored_timeline:true,
      copied_clean_link_requires_original:true,drawer_and_keyboard:true,focus_mode:true,responsive_layout:true};
  } finally {
    await guest.close();
  }
}

module.exports = {checkProfile};
