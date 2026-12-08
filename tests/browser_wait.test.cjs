const test = require('node:test');
const assert = require('node:assert/strict');
const {waitForResult} = require('../scripts/browser_wait.cjs');

function pageFor(id, status='已完成', imageId=id) {
  const page = {
    url: ()=>'https://studio.test',
    waitForFunction: async (_fn, arg, options) => {page.waitedFor=arg;page.budget=options.timeout;},
    locator: selector => ({
      first() {return this;},
      textContent:async()=>selector==='#execution-fields dd'?id:status,
      waitFor:async()=>{},
      getAttribute:async()=>'/api/tasks/'+imageId+'/image',
    }),
  };
  return page;
}

test('browser waits for submitted identity with a budget beyond ten minutes', async () => {
  const page=pageFor('task-id');
  await waitForResult(page,'task-id',Date.now()+3965000);
  assert.equal(page.waitedFor,'task-id');
  assert.ok(page.budget>3900000 && page.budget<=3965000);
});

test('other successful tasks or image URLs cannot pass acceptance', async () => {
  await assert.rejects(waitForResult(pageFor('other'),'submitted',Date.now()+1000),e=>e.phase==='task-identity');
  await assert.rejects(waitForResult(pageFor('submitted','已完成','other'),'submitted',Date.now()+1000),e=>e.phase==='task-identity');
});

test('browser distinguishes task failure from acceptance deadline', async () => {
  await assert.rejects(waitForResult(pageFor('failed-id','失败'),'failed-id',Date.now()+1000),e=>e.phase==='task-failed' && e.message.includes('failed-id'));
  const pending={waitForFunction:async()=>{throw Object.assign(new Error('timeout'),{name:'TimeoutError'});}};
  await assert.rejects(waitForResult(pending,'pending-id',Date.now()+1000),e=>e.phase==='acceptance-timeout' && e.message.includes('pending-id'));
});
