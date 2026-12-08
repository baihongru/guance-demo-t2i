import test from 'node:test';
import assert from 'node:assert/strict';
import {createRenderer} from 'vue';
import {useStudio} from '../src/useStudio.js';
import {rumKey, noRum} from '../src/rum.js';

const settle=()=>new Promise(resolve=>setImmediate(resolve));
function harness(t, rum = noRum) {
  let studio, next=0;const timers=new Map();const replies=[];
  t.mock.method(globalThis,'setTimeout',fn=>{timers.set(++next,fn);return next;});
  t.mock.method(globalThis,'clearTimeout',id=>timers.delete(id));
  t.mock.method(globalThis,'setInterval',()=>0);
  t.mock.method(globalThis,'clearInterval',()=>{});
  t.mock.method(globalThis,'fetch',async path=>{
    if(path==='/api/me') return response(200,{username:'demo'});
    if(path==='/api/tasks' && !replies.length) return response(200,[]);
    const reply=replies.shift();
    if(!reply) throw new Error('Unexpected request: '+path);
    return await reply;
  });
  const renderer=createRenderer({createComment:()=>({}),insert(){},remove(){},parentNode(){},nextSibling(){}});
  const app=renderer.createApp({setup(){studio=useStudio();return()=>null;}});app.provide(rumKey, rum);app.mount({});
  t.after(()=>app.unmount());
  return {get studio(){return studio;},replies,async poll(){const [id,fn]=timers.entries().next().value;timers.delete(id);await fn();}};
}
function response(status,body){return {ok:status>=200&&status<300,status,text:async()=>JSON.stringify(body)};}
const task=id=>({task_id:id,status:'running',prompt:'test'});

test('poll recovery clears query errors and preserves submission feedback',async t=>{
  const h=harness(t);await settle();h.studio.selectTask(task('a'));
  h.replies.push(response(503,{error:'任务服务暂不可用'}));await h.poll();
  assert.equal(h.studio.pollError.value,'任务服务暂不可用');
  assert.equal(h.studio.generateError.value,'');
  h.replies.push(response(503,{error:'提交失败'}));await h.studio.submit('new prompt');
  assert.equal(h.studio.generateError.value,'提交失败');
  h.replies.push(response(200,{...task('a'),status:'succeeded'}));await h.poll();
  assert.equal(h.studio.current.value.status,'succeeded');
  assert.equal(h.studio.pollError.value,'');
  assert.equal(h.studio.generateError.value,'提交失败');
});

test('only valid dispatched forms record requests; concurrent submits and unknown outcomes do not invent terminal results', async t => {
  const events = [];
  const rum = { ...noRum, requested() { events.push('requested'); return 'ticket'; }, accepted(ticket, id) { events.push([ticket, id]); }, observed(task) { if (task?.status === 'succeeded') events.push('finished'); } };
  const h = harness(t, rum); await settle();
  await h.studio.submit('  a  '); assert.deepEqual(events, []);
  let resolve; h.replies.push(new Promise(r => resolve = r));
  const pending = h.studio.submit('😀😀😀'); await h.studio.submit('duplicate');
  assert.deepEqual(events, ['requested']);
  resolve(response(202, task('accepted'))); await pending;
  assert.deepEqual(events, ['requested', ['ticket', 'accepted']]);
  // Simulated network timeout leaves acceptance unknown and does not emit finished/failed.
  h.replies.push(Promise.reject(new Error('timeout'))); await h.studio.submit('retry');
  assert.match(h.studio.generateError.value, /暂无法确认/);
  assert.deepEqual(events, ['requested', ['ticket', 'accepted'], 'requested']);
});

test('switching tasks clears errors and fences stale results even after switching back',async t=>{
  const h=harness(t);await settle();h.studio.selectTask(task('a'));
  h.replies.push(response(503,{error:'temporary'}));await h.poll();
  h.studio.selectTask(task('b'));assert.equal(h.studio.pollError.value,'');
  let resolve;h.replies.push(new Promise(r=>resolve=r));const pending=h.poll();
  h.studio.selectTask(task('a'));h.studio.selectTask({...task('b'),status:'succeeded'});
  resolve(response(503,{error:'stale failure'}));await pending;
  assert.equal(h.studio.current.value.status,'succeeded');assert.equal(h.studio.pollError.value,'');
});
