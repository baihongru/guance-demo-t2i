"""Real Redis tests require an explicitly isolated empty instance."""
import os
from pathlib import Path
import time
import unittest
import uuid
from dataclasses import replace
from t2i_worker.settings import Settings
from t2i_worker.executor import Executor
from t2i_worker.process import ProcessRunner
from test_execution import child


@unittest.skipUnless(os.environ.get('REDIS_TEST_URL'), 'isolated Redis not configured')
class RedisIntegrationTests(unittest.TestCase):
    def setUp(self):
        global Store, now_ms
        from t2i_worker.store import Store, now_ms
        self.settings=Settings(os.environ['REDIS_TEST_URL'],'http://localhost','test','test-group',Path('/unused'),Path('/unused'),lease_ms=300,execution_timeout_ms=1000)
        self.store=Store(self.settings,uuid.uuid4().hex)
        self.assertEqual(self.store.db.dbsize(),0,'test Redis must be empty')
        self.store.initialize()
        self.created=[]

    def tearDown(self):
        # This entire dedicated instance was asserted empty in setUp.
        self.store.db.flushdb()
        self.store.db.close()

    def create(self,prompt='ok'):
        ident=uuid.uuid4().hex
        self.store.scripts['create'](keys=['task:'+ident,'history:test','tasks:active','tasks:expiry','dispatch:counter','owner-active:test'],args=[ident,'test',prompt,now_ms(),10000,60000,10,'test-group'])
        self.created.append(ident)
        return ident

    def test_optional_trace_carrier_keeps_worker_execution_and_ack_compatible(self):
        ident=uuid.uuid4().hex
        carrier='{"traceparent":"00-12345678901234567890123456789012-1234567890123456-01"}'
        self.store.scripts['create'](keys=['task:'+ident,'history:test','tasks:active','tasks:expiry','dispatch:counter','owner-active:test'],args=[ident,'test','fail',now_ms(),10000,60000,10,'test-group',carrier])
        message=self.store.read()[0]
        self.assertEqual(message[1]['task_id'],ident)
        self.assertEqual(message[1]['otel_context'],carrier)
        Executor(self.store,self.runner()).execute(*message)
        self.assertEqual(self.store.get(ident)['status'],'failed')
        self.assertEqual(self.store.db.xlen(self.store.stream),0)
        self.assertEqual(self.store.db.xpending(self.store.stream,'workers')['pending'],0)

    def runner(self): return ProcessRunner(self.settings,self.store.worker_id,child)

    def test_dead_worker_pending_recovery_and_next_task(self):
        ident=self.create('hang')
        message_id,message=self.store.read()[0]
        self.assertTrue(self.store.claim(ident))
        time.sleep(.35)
        replacement=Store(self.settings,uuid.uuid4().hex)
        try:
            cursor,entries=replacement.recover()
            self.assertEqual(entries[0][0],message_id)
            Executor(replacement,self.runner()).execute(*entries[0])
            self.assertEqual(replacement.get(ident)['status'],'failed')
            self.assertEqual(replacement.db.xpending(replacement.stream,'workers')['pending'],0)
            self.create('fail')
            Executor(replacement,ProcessRunner(self.settings,replacement.worker_id,child)).execute(*replacement.read()[0])
            self.assertEqual(replacement.db.xpending(replacement.stream,'workers')['pending'],0)
        finally: replacement.db.close()

    def test_ack_connection_failure_then_recover_terminal_without_reexecution(self):
        ident=self.create('fail')
        message=self.store.read()[0]
        original=self.store.acknowledge
        def fail(*_): raise ConnectionError('injected ACK failure')
        self.store.acknowledge=fail
        with self.assertRaises(ConnectionError): Executor(self.store,self.runner()).execute(*message)
        self.assertEqual(self.store.get(ident)['status'],'failed')
        self.assertEqual(self.store.db.xpending(self.store.stream,'workers')['pending'],1)
        self.store.acknowledge=original
        time.sleep(.35)
        _,entries=self.store.recover()
        Executor(self.store,self.runner()).execute(*entries[0])
        self.assertEqual(self.store.db.xlen(self.store.stream),0)

    def test_hard_timeout_removes_process_and_fences_late_result(self):
        ident=self.create('hang')
        runner=self.runner()
        Executor(self.store,runner).execute(*self.store.read()[0])
        with self.assertRaises(ProcessLookupError): os.kill(runner.last_pid,0)
        self.assertEqual(self.store.get(ident)['status'],'failed')
        self.assertFalse(self.store.finish(ident,'failed','late',1))
        self.assertEqual(self.store.db.xpending(self.store.stream,'workers')['pending'],0)

    def test_queue_expiry_and_queued_delete_never_execute(self):
        ident=self.create()
        self.store.db.zadd('tasks:active',{ident:1})
        Executor(self.store,self.runner()).execute(*self.store.read()[0])
        self.assertEqual(self.store.get(ident)['status'],'failed')
        ident=self.create()
        self.assertEqual(self.store.scripts['delete'](keys=['task:'+ident,'tasks:active','tasks:cleanup','tasks:expiry'],args=[ident,'test',now_ms()]),202)
        Executor(self.store,self.runner()).execute(*self.store.read()[0])
        self.assertEqual(self.store.get(ident)['status'],'deleting')
        self.assertEqual(self.store.db.xlen(self.store.stream),0)

    def test_malformed_envelope_is_bounded_and_acknowledged(self):
        self.store.db.xadd(self.store.stream,{'task_id':'invalid'})
        Executor(self.store,self.runner()).execute(*self.store.read()[0])
        self.assertEqual(self.store.db.xlen('tasks:dead'),1)
        self.assertEqual(self.store.db.xlen(self.store.stream),0)

    def test_real_redis_pause_cannot_keep_native_inference_alive(self):
        import threading
        ident=self.create('hang')
        entry=self.store.read()[0]
        original=self.store.heartbeat
        paused=False
        def heartbeat(*args,**kwargs):
            nonlocal paused
            result=original(*args,**kwargs)
            if kwargs.get('stage')=='inference' and not paused:
                paused=True
                self.store.db.client_pause(1500)
            return result
        self.store.heartbeat=heartbeat
        runner=self.runner()
        started=time.monotonic()
        Executor(self.store,runner).execute(*entry)
        self.assertLess(time.monotonic()-started,4)
        self.assertTrue(paused)
        with self.assertRaises(ProcessLookupError): os.kill(runner.last_pid,0)
        self.assertEqual(self.store.get(ident)['status'],'failed')

    def test_reserved_names_are_isolated_and_legacy_pending_migration_preserves_identity(self):
        for group in ('active','expiry','cleanup','dead'):
            store=Store(replace(self.settings,group=group),uuid.uuid4().hex)
            try:
                store.initialize()
                ident=uuid.uuid4().hex
                store.scripts['create'](keys=['task:'+ident,'history:test','tasks:active','tasks:expiry','dispatch:counter','owner-active:test'],args=[ident,'test','ok',now_ms(),10000,60000,10,group])
                message=store.read()[0]
                self.assertEqual(message[1]['task_id'],ident)
                self.assertEqual(store.db.type('tasks:active'),'zset')
                self.assertEqual(store.db.type(store.stream),'stream')
            finally:store.db.close()
        # Ordinary dead letters are retained; an old execution consumer group is ambiguous.
        self.store.db.xadd('tasks:dead',{'reason':'example'})
        dead=Store(replace(self.settings,group='dead'),uuid.uuid4().hex)
        try:
            dead.initialize()
            self.store.db.xgroup_create('tasks:dead','workers','0')
            with self.assertRaises(ValueError):dead.initialize()
            import redis
            with self.assertRaises(redis.ResponseError):self.store.scripts['migrate_queues'](args=['dead'])
        finally:dead.db.close()
        legacy='tasks:legacy'
        self.store.db.xgroup_create(legacy,'workers','0',mkstream=True)
        message_id=self.store.db.xadd(legacy,{'task_id':'a'*32})
        self.store.db.xreadgroup('workers','old',{legacy:'>'},count=1)
        replacement=Store(replace(self.settings,group='legacy'),uuid.uuid4().hex)
        try:
            with self.assertRaises(ValueError):replacement.initialize()
            self.assertEqual(self.store.scripts['migrate_queues'](args=['legacy']),1)
            replacement.initialize()
            self.assertEqual(replacement.db.xpending(replacement.stream,'workers')['pending'],1)
            self.assertEqual(replacement.db.xrange(replacement.stream)[0][0],message_id)
            self.assertEqual(self.store.scripts['migrate_queues'](args=['legacy']),0)
        finally:replacement.db.close()
