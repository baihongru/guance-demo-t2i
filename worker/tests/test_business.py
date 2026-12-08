import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from t2i_worker.pipeline import Context, Pipeline, Step
from t2i_worker.executor import Executor


class PipelineTests(unittest.TestCase):
    def test_steps_fail_fast_and_unlock(self):
        seen = []
        def fail(ctx):
            raise ValueError("business failure")
        pipe = Pipeline("test", [Step("first", lambda ctx: seen.append(1)), Step("fail", fail), Step("last", lambda ctx: seen.append(3))])
        with self.assertRaisesRegex(ValueError, "business failure"):
            pipe.run(Context("task"))
        self.assertEqual(seen, [1])
        self.assertFalse(pipe._lock.locked())

    def test_names_and_concurrency(self):
        with self.assertRaises(ValueError):
            Pipeline("test", [Step("same", None), Step("same", None)])
        pipe = Pipeline("test", [Step("one", lambda ctx: None)])
        pipe._lock.acquire()
        try:
            with self.assertRaises(RuntimeError):
                pipe.run(Context("task"))
        finally:
            pipe._lock.release()



class GroupNamesTests(unittest.TestCase):
    def test_group_name_contract(self):
        from t2i_worker.settings import valid_group
        for name in ('active','expiry','cleanup','dead','a','group-b'):
            self.assertTrue(valid_group(name),name)
        for name in ('','-a','a-','a:b','A','a'*64):
            self.assertFalse(valid_group(name),name)
