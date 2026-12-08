import os
from pathlib import Path
import signal
import threading
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from t2i_worker.executor import Executor
from t2i_worker.process import ProcessRunner, wait_for_export


def child(settings, worker, task, values, connection):
    connection.send(("stage", "inference"))
    if values["prompt"] == "hang":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        while True:
            time.sleep(10)
    if values["prompt"] in {"export hangs", "export gated"}:
        connection.send(("done", "", "exporting"))
        if wait_for_export(values["export_gate"]):
            directory = Path(values["profile_directory"])
            if values["prompt"] == "export gated":
                (directory.parent / "exported").touch()
                return
            (directory / "trace.json").write_text("partial")
            while True:
                time.sleep(10)
        return
    if values["prompt"] == "crash":
        os._exit(3)
    if values["prompt"] == "fail":
        connection.send(("error", "invalid prompt"))
    else:
        connection.send(("done", ""))


class ExecutionTests(unittest.TestCase):
    def fixture(self, prompt="ok", timeout=3000, lease=1000):
        store = Mock()
        store.stream = "queue:tasks:group-a"
        store.settings = SimpleNamespace(steps=12, lease_ms=lease, execution_timeout_ms=timeout)
        store.get.return_value = {"prompt": prompt}
        store.claim.return_value = store.heartbeat.return_value = store.finish.return_value = True
        runner = ProcessRunner(store.settings, "b" * 32, target=child)
        return store, runner

    def execute(self, store, runner, stopping=None):
        Executor(store, runner, stopping=stopping).execute("1-0", {"task_id": "a" * 32})
        with self.assertRaises(ProcessLookupError):
            os.kill(runner.last_pid, 0)

    def test_hard_timeout_kills_native_hang_and_next_task_succeeds(self):
        store, runner = self.fixture("hang", timeout=500)
        start = time.monotonic()
        self.execute(store, runner)
        self.assertLess(time.monotonic() - start, 2)
        self.assertEqual(store.finish.call_args.args[1], "failed")
        self.assertIn("timeout", store.finish.call_args.args[2])
        store.get.return_value = {"prompt": "ok"}
        # Recovery checks normal execution; allow the usual spawn budget again.
        store.settings.execution_timeout_ms = 3000
        self.execute(store, runner)
        self.assertEqual(store.finish.call_args.args[1], "succeeded")

    def test_lease_loss_kills_process(self):
        store, runner = self.fixture("hang")
        store.heartbeat.side_effect = [True, False]
        self.execute(store, runner)
        self.assertIn("lease lost", store.finish.call_args.args[2])

    def test_redis_outage_stops_when_lease_expires(self):
        store, runner = self.fixture("hang", timeout=5000, lease=350)
        store.heartbeat.side_effect = ConnectionError("unavailable")
        self.execute(store, runner)
        self.assertEqual(store.finish.call_args.args[1], "failed")

    def test_shutdown_terminates_active_child(self):
        store, runner = self.fixture("hang")
        stopping = threading.Event()
        timer = threading.Timer(.25, stopping.set)
        timer.start()
        try:
            deadline = time.monotonic() + 0.4
            Executor(store, runner, stopping=stopping, drain_deadline=lambda: deadline if stopping.is_set() else None).execute("1-0", {"task_id": "a" * 32})
        finally:
            timer.join()
        self.assertIn("drain timeout", store.finish.call_args.args[2])

    def test_draining_keeps_claimed_job_and_refuses_next_claim(self):
        store, runner = self.fixture()
        stopping = threading.Event()
        store.get.side_effect = lambda _: (stopping.set() or {"prompt": "ok"})
        executor = Executor(store, runner, stopping=stopping, drain_deadline=lambda: time.monotonic()+2)
        executor.execute("1-0", {"task_id":"a"*32})
        self.assertEqual(store.finish.call_args.args[1], "succeeded")
        store.heartbeat.assert_called()
        store.acknowledge.assert_called_once()
        executor.execute("2-0", {"task_id":"b"*32}, recovered=True)
        store.claim.assert_called_once()

    def test_child_crash_and_error_are_failures(self):
        for prompt in ("crash", "fail"):
            with self.subTest(prompt=prompt):
                store, runner = self.fixture(prompt)
                self.execute(store, runner)
                self.assertEqual(store.finish.call_args.args[1], "failed")
                self.assertGreater(store.finish.call_args.args[3], 0)
                store.acknowledge.assert_called_once()

    def test_claim_or_finish_failure_preserves_pending_message(self):
        for operation in ("claim", "finish"):
            store, runner = self.fixture()
            getattr(store, operation).side_effect = ConnectionError("unavailable")
            with self.assertRaises(ConnectionError):
                Executor(store, runner).execute("1-0", {"task_id": "a" * 32})
            store.acknowledge.assert_not_called()

    def test_ack_failure_is_recoverable_without_reexecuting(self):
        store, runner = self.fixture()
        store.acknowledge.side_effect = ConnectionError("unavailable")
        with self.assertRaises(ConnectionError):
            Executor(store, runner).execute("1-0", {"task_id": "a" * 32})
        store.claim.return_value = False
        store.acknowledge.side_effect = None
        runner.run = Mock()
        Executor(store, runner).execute("1-0", {"task_id": "a" * 32})
        runner.run.assert_not_called()
        self.assertEqual(store.finish.call_count, 1)

    def test_profile_export_timeout_keeps_success_and_reclaims_slot(self):
        with tempfile.TemporaryDirectory() as directory:
            store, _ = self.fixture("export hangs")
            store.settings.profile_directory = directory
            store.settings.profile_url = "http://profile:8081"
            store.get.return_value["profile_status"] = "capturing"
            runner = ProcessRunner(store.settings, "b" * 32, target=child, profile_status=store.fail_profile)
            with patch("t2i_worker.process.EXPORT_SECONDS", 0.2):
                self.execute(store, runner)
            self.assertEqual(store.finish.call_args.args[1], "succeeded")
            self.assertEqual(store.finish.call_args.args[-1], "exporting")
            store.fail_profile.assert_called_once_with("a" * 32, "export_timeout")
            self.assertEqual(list(Path(directory).iterdir()), [])
            store.get.return_value = {"prompt": "ok"}
            self.execute(store, runner)
            self.assertEqual(store.finish.call_args.args[1], "succeeded")

    def test_cleanup_retry_preserves_slot_and_business(self):
        with tempfile.TemporaryDirectory() as directory:
            store, _ = self.fixture()
            store.settings.profile_url = "http://profile:8081"
            store.settings.profile_directory = directory
            leftover = Path(directory) / "t2i-profile-old"
            leftover.mkdir()
            with patch("t2i_worker.process.shutil.rmtree", side_effect=OSError("busy")):
                runner = ProcessRunner(store.settings, "b" * 32, target=child, profile_status=store.fail_profile)
            store.get.return_value["profile_status"] = "capturing"
            self.execute(store, runner)
            self.assertEqual(store.finish.call_args.args[1], "succeeded")
            self.assertEqual(store.finish.call_args.args[-1], "staging_unavailable")
            self.assertEqual(list(Path(directory).iterdir()), [leftover])
            runner.next_cleanup = 0
            runner.reap()
            self.assertFalse(leftover.exists())
            store.get.return_value["prompt"] = "export gated"
            self.execute(store, runner)
            self.assertTrue((Path(directory) / "exported").is_file())

    def test_profile_configuration_unavailable_preserves_business(self):
        store, _ = self.fixture()
        store.settings.profile_directory = ""
        store.settings.profile_url = ""
        store.get.return_value["profile_status"] = "capturing"
        runner = ProcessRunner(store.settings, "b" * 32, target=child, profile_status=store.fail_profile)
        self.execute(store, runner)
        self.assertEqual(store.finish.call_args.args[1], "succeeded")
        self.assertEqual(store.finish.call_args.args[-1], "profile_unavailable")
        store.fail_profile.assert_not_called()

    def test_profile_export_waits_for_durable_business_completion(self):
        for committed in (True, False):
            with self.subTest(committed=committed), tempfile.TemporaryDirectory() as directory:
                store, _ = self.fixture("export gated")
                store.settings.profile_directory = directory
                store.settings.profile_url = "http://profile:8081"
                store.get.return_value["profile_status"] = "capturing"
                marker = Path(directory) / "exported"

                def finish(*args):
                    self.assertEqual(args[1], "succeeded")
                    self.assertEqual(args[-1], "exporting")
                    self.assertFalse(marker.exists())
                    return committed

                store.finish.side_effect = finish
                runner = ProcessRunner(store.settings, "b" * 32, target=child, profile_status=store.fail_profile)
                self.execute(store, runner)
                self.assertEqual(marker.exists(), committed)
