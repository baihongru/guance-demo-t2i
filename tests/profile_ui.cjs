// Local browser regressions. The trace receiver is a handshake fixture.
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const http = require('node:http');
const {gzipSync} = require('node:zlib');
const {chromium} = require('playwright');

async function checkSelection(browser) {
  const page = await browser.newPage();
  const task = {task_id: 'a'.repeat(32), prompt:'local fixture', status:'running', group_id:'group-a'};
  const selections = [];
  try {
    await page.route('**/rum-config.json', route => route.fulfill({json:{enabled:false}}));
    await page.route('**/api/me', route => route.fulfill({json:{username:'fixture'}}));
    await page.route('**/api/tasks', async route => {
      if (route.request().method() === 'GET') return route.fulfill({json:[]});
      selections.push(route.request().postDataJSON().profile === true);
      if (selections.length === 2) return route.fulfill({status:503, json:{error:'fixture'}});
      return route.fulfill({status:202, json:task});
    });
    await page.route('**/api/tasks/' + task.task_id, route => route.fulfill({json:task}));
    await page.goto(process.env.BASE_URL);
    const option = page.locator('#capture-profile');
    await option.waitFor();
    assert.equal(await option.isChecked(), false);
    await option.check();
    await page.locator('[data-prompt]').first().click();
    for (let i = 0; i < 3; i++) {
      if (i === 2) await option.uncheck();
      await page.locator('#generate-button').click();
      await page.waitForFunction(() => !document.querySelector('#generate-button').disabled);
      if (i === 0) await page.locator('#working-state').waitFor();
      if (i === 1) await page.waitForFunction(() => document.querySelector('#generate-error').textContent.length > 0);
      assert.equal(await option.isChecked(), i !== 2);
    }
    assert.deepEqual(selections, [true, true, false]);
  } finally {
    await page.close();
  }
}

async function checkViewer(browser) {
  const id = 'b'.repeat(32);
  const trace = gzipSync('{"traceEvents":[]}');
  const receiver = `<script>onmessage = e => {
    if (e.data === "PING") e.source.postMessage("PONG", location.origin);
    else if (e.data.perfetto) document.title = "trace received";
  };</script>`;
  let details = 0, files = 0, frames = 0, detailStatus = 503, fileStatus = 503;
  const server = http.createServer((req, res) => {
    const url = new URL(req.url, 'http://localhost');
    res.setHeader('Cache-Control', 'no-store');
    if (url.pathname === '/profiles/view') {
      res.writeHead(200, {'Content-Type':'text/html'});
      return res.end(readFileSync('internal/profiles/view.html'));
    }
    if (url.pathname === '/profiles/view.js') {
      res.writeHead(200, {'Content-Type':'text/javascript'});
      return res.end(readFileSync('internal/profiles/view.js'));
    }
    if (url.pathname === '/profiles/perfetto/') {
      frames++;
      res.writeHead(200, {'Content-Type':'text/html'});
      return res.end(receiver);
    }
    if (url.pathname.endsWith('/detail')) {
      details++;
      assert.equal(req.headers.authorization, 'Bearer fixture');
      res.writeHead(detailStatus, {'Content-Type':'application/json'});
      return res.end(JSON.stringify({profile_status:'ready'}));
    }
    if (url.pathname.endsWith('/file')) {
      files++;
      assert.equal(req.headers.authorization, 'Bearer fixture');
      res.writeHead(fileStatus, {'Content-Type':'application/gzip'});
      return res.end(trace);
    }
    res.end();
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const context = await browser.newContext();
  const page = await context.newPage();
  try {
    const origin = 'http://127.0.0.1:' + server.address().port;
    await page.goto(origin + '/profiles/view?task_id=' + id + '&token=fixture');
    await page.locator('#notice').waitFor();
    assert.equal(new URL(page.url()).searchParams.has('token'), false);
    detailStatus = 200;
    await page.locator('#analyze').click();
    await page.locator('#notice').waitFor();
    assert.equal(files, 1);
    const tracks = page.locator('.loading-tracks');
    assert.equal(await tracks.isVisible(), false);
    fileStatus = 200;
    // Hold only the initial file response so the preparation phase is deterministic.
    let releaseFile;
    const gate = new Promise(resolve => { releaseFile = resolve; });
    await page.route('**/profiles/tasks/*/file', async route => {
      await gate;
      await route.continue();
    }, {times:1});
    try {
      await page.locator('#analyze').click();
      await page.locator('#empty[data-phase=prepare] .loading-tracks').waitFor();
      const width = (await page.locator('.analysis').boundingBox()).width;
      assert.ok((await tracks.boundingBox()).width >= width * .75);
      assert.ok(await tracks.evaluate(el => el.getAnimations({subtree:true}).length > 0));
    } finally { releaseFile(); }
    await page.waitForFunction(() => document.querySelector('iframe').contentDocument?.title === 'trace received');
    await page.getByText('正在解析 Profile…', {exact:true}).waitFor();
    await page.locator('#empty[data-phase=parse] .loading-tracks').waitFor();
    if (process.env.T2I_EVIDENCE_PATH) {
      await page.screenshot({path:process.env.T2I_EVIDENCE_PATH.replace(/\.json$/, '-loading-tracks.png')});
    }
    await page.setViewportSize({width:390,height:844});
    await page.emulateMedia({reducedMotion:'reduce'});
    await page.waitForFunction(() => document.querySelector('.loading-tracks').getAnimations({subtree:true}).length === 0);
    assert.equal(await tracks.isVisible(), true);
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    assert.ok(await page.locator('#empty').evaluate(overlay => {
      const {x,y,width,height} = overlay.getBoundingClientRect();
      return overlay.contains(document.elementFromPoint(x + width / 2, y + height / 2));
    }));
    fileStatus = 503;
    await page.locator('#download').click();
    await page.locator('#download-notice').waitFor();
    fileStatus = 200;
    const download = page.waitForEvent('download');
    await page.locator('#retry-download').click();
    assert.equal((await download).suggestedFilename(), id + '.json.gz');
    assert.equal(files, 4);
    const showTimeline = () => page.frameLocator('#perfetto').locator('body').evaluate(body => {
      const marker = body.ownerDocument.createElement('button');
      marker.className = 'pf-minimap__drag-handle';
      body.append(marker);
    });
    await showTimeline();
    await page.locator('#empty').waitFor({state:'hidden'});
    assert.equal(await tracks.isVisible(), false);
    // Deterministic cache-lifecycle events also cover browsers that opt out of BFCache.
    detailStatus = 503;
    await page.evaluate(() => {
      dispatchEvent(new PageTransitionEvent('pagehide', {persisted:true}));
      dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}));
    });
    await page.locator('#notice').waitFor();
    detailStatus = 200;
    await page.locator('#analyze').click();
    await page.waitForFunction(() => document.querySelector('#status').dataset.state === 'ready');
    assert.equal(details, 4);
    assert.equal(files, 4);
    assert.equal(frames, 1);
    await page.goto(origin + '/away');
    await page.goBack();
    await page.waitForFunction(() => document.querySelector('iframe')?.contentDocument?.title === 'trace received');
    const clean = page.url();
    assert.equal(new URL(clean).searchParams.has('token'), false);
    assert.equal((await page.reload()).status(), 200);
    await page.getByText('正在解析 Profile…', {exact:true}).waitFor();
    await page.getByRole('button', {name:'重新加载'}).waitFor({timeout:22000});
    const beforeRetry = files;
    await page.getByRole('button', {name:'重新加载'}).click();
    await page.getByText('正在解析 Profile…', {exact:true}).waitFor();
    assert.equal(files, beforeRetry + 1);
    await showTimeline();
    await page.locator('#empty').waitFor({state:'hidden'});
    const copied = await context.newPage();
    const beforeCopy = details;
    await copied.goto(clean);
    await copied.getByText('请从原始 Profile 联动链接打开', {exact:true}).waitFor();
    assert.equal(details, beforeCopy);
    await copied.close();
  } finally {
    await context.close();
    await new Promise(resolve => server.close(resolve));
  }
}

(async () => {
  const browser = await chromium.launch({executablePath:process.env.CHROME_PATH || undefined,
    ignoreDefaultArgs:['--disable-back-forward-cache']});
  try {
    await checkSelection(browser);
    await checkViewer(browser);
  } finally {
    await browser.close();
  }
})().catch(error => {console.error(error); process.exitCode = 1;});
