'use strict';

async function selectedTask(page) {
  return (await page.locator('#execution-fields dd').first().textContent())?.trim();
}

async function selectSubmittedTask(page, taskId) {
  await page.locator(`[data-task-id="${taskId}"] .history-open`).click();
  await page.waitForFunction(id => document.querySelector('#execution-fields dd')?.textContent.trim() === id, taskId, {timeout:10000});
}

async function checkResultIdentity(page, taskId) {
  if (await selectedTask(page) !== taskId) {
    throw Object.assign(new Error('Displayed task does not match submitted task: '+taskId), {phase:'task-identity'});
  }
  const expected = new URL('/api/tasks/'+taskId+'/image',page.url()).href;
  for (const [selector, attribute] of [['#result-image','src'],['#download-image','href']]) {
    const value = await page.locator(selector).getAttribute(attribute);
    if (!value || new URL(value,page.url()).href !== expected) {
      throw Object.assign(new Error('Image/download URL does not match submitted task: '+taskId), {phase:'task-identity'});
    }
  }
  return expected;
}

async function waitForResult(page, taskId, deadline) {
  try {
    const remaining = deadline - Date.now();
    if (remaining <= 0) throw Object.assign(new Error('Wait expired'), {name:'TimeoutError'});
    await page.waitForFunction(id => document.querySelector('#execution-fields dd')?.textContent.trim() !== id || ['已完成','失败'].includes(document.getElementById('status-badge')?.textContent), taskId, {timeout:remaining});
  } catch (error) {
    if (error.name !== 'TimeoutError') throw error;
    throw Object.assign(new Error('Acceptance wait expired; task may still be active: '+taskId), {phase:'acceptance-timeout'});
  }
  if (await selectedTask(page) !== taskId) {
    throw Object.assign(new Error('Displayed task does not match submitted task: '+taskId), {phase:'task-identity'});
  }
  if (await page.locator('#status-badge').textContent() === '失败') {
    throw Object.assign(new Error('Task failed: '+taskId), {phase:'task-failed'});
  }
  await page.locator('#download-image').waitFor({state:'visible',timeout:10000});
  await checkResultIdentity(page, taskId);
}

module.exports = {waitForResult, selectSubmittedTask, checkResultIdentity};
