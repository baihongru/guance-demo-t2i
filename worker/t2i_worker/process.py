"""A spawned task process provides an enforceable boundary for native inference."""
from collections import deque
import json
import logging
import multiprocessing
import os
from pathlib import Path
import shutil
import signal
import sys
import tempfile
import time
from .denoising import instrument_denoising
from .observability import carrier, message_context, observe
from .pipeline import Context, build_pipeline
from .profiling import Capture, EXPORT_SECONDS

logger = logging.getLogger(__name__)


class ExecutionStopped(RuntimeError):
    pass


def run_task(settings, worker_id, task_id, values, connection):
    from .telemetry import configure_logging, start
    configure_logging()
    telemetry = start(settings.group, "inference")
    result = ("done", "")
    client = None
    capture = Capture(task_id, worker_id, settings, values["profile_directory"]) if values.get("profile_directory") else None
    export_gate = values.get("export_gate")
    try:
        with observe("task execute", context=message_context(values.get("otel_context")),
                     attributes={"t2i.task.id": task_id}):
            try:
                from .upload import ImageClient
                client = ImageClient(settings, worker_id)
                _run_task(settings, client, task_id, values, connection, capture)
            except Exception as error:
                logger.warning("task %s inference process failed (%s)", task_id, type(error).__name__)
                raise
            logger.info("task %s inference process completed", task_id)
    except Exception as error:
        result = ("error", type(error).__name__ + ": " + str(error)[:200])
    outcome = (capture.error or "exporting") if capture is not None else ""
    try:
        connection.send((*result, outcome) if capture is not None else result)
        connection.close()
        if outcome == "exporting" and wait_for_export(export_gate):
            phase = "export_failed"
            try:
                artifact = capture.export()
                phase = "upload_failed"
                capture.upload(artifact)
            except Exception as error:
                logger.warning("Profile %s task=%s (%s)", phase, task_id, type(error).__name__)
                try:
                    from .store import Store
                    store = Store(settings, worker_id)
                    try:
                        store.fail_profile(task_id, phase)
                    finally:
                        store.db.close()
                except Exception as state_error:
                    logger.warning("Profile state unavailable task=%s (%s)", task_id, type(state_error).__name__)
    finally:
        connection.close()
        if export_gate is not None:
            export_gate.close()
        try:
            if client is not None:
                client.close()
        finally:
            telemetry.close()


def wait_for_export(gate):
    try:
        return gate.poll(EXPORT_SECONDS) and gate.recv_bytes() == b"\x01"
    except (EOFError, OSError):
        return False


def _run_task(settings, client, task_id, values, connection, capture=None):
    from .model import DiffusionModel
    connection.send(("stage", "loading"))
    with observe("model load") as span:
        model = DiffusionModel(settings)
        span.set_attribute("t2i.model.id", model.manifest["model"])
        span.set_attribute("t2i.model.revision", model.manifest["revision"])
        span.set_attribute("t2i.model.components", model.modules)

    def progress(_pipe, index, _timestep, result):
        connection.send(("progress", min(95, int((index + 1) / settings.steps * 90))))
        return result

    context = Context(task_id, {**values, "progress": progress},
                      lambda name: connection.send(("stage", name)))
    with instrument_denoising(model, capture):
        build_pipeline(model, client.save).run(context)


def _child(target, parent_pid, args):
    if sys.platform == "linux":
        import ctypes
        if ctypes.CDLL(None).prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
            raise RuntimeError("unable to bind child lifetime to supervisor")
        if os.getppid() != parent_pid:
            return
    target(*args)


class ProcessRunner:
    def __init__(self, settings, worker_id, target=run_task, profile_status=None):
        self.settings, self.worker_id, self.target = settings, worker_id, target
        self.last_pid = None
        self.finished = None
        self.profile = None
        self.profile_outcome = ""
        self.profile_status = profile_status
        self.pending_cleanup = deque()
        self.next_cleanup = 0
        if profile_status and settings.profile_directory:
            for directory in Path(settings.profile_directory).glob("t2i-profile-*"):
                if directory.is_dir():
                    self.clean(directory, "startup")

    def run(self, task_id, values, supervise):
        if self.profile:
            self.reap(force=True)
        else:
            self.reap()
        self.profile_outcome = "capture_interrupted" if values.get("profile") else ""
        context = multiprocessing.get_context("spawn")
        reader, writer = context.Pipe(duplex=False)
        if self.target is run_task:
            values = {**values, "otel_context": json.dumps(carrier())}
        if values.get("profile") and self.profile_status:
            self.prepare_profile(task_id, values, context)
        process = context.Process(target=_child,
            args=(self.target, os.getpid(), (self.settings, self.worker_id, task_id, values, writer)), daemon=True)
        try:
            process.start()
        except BaseException:
            reader.close()
            writer.close()
            process.close()
            self.release_profile("capture_interrupted")
            raise
        finally:
            if values.get("export_gate") is not None:
                values["export_gate"].close()
        self.last_pid = process.pid
        writer.close()
        terminal = False
        try:
            while True:
                self.reap()
                supervise(None, None)
                if reader.poll(0.1):
                    try:
                        kind, value, *profile = reader.recv()
                    except EOFError:
                        raise RuntimeError("execution process exited without a result") from None
                    if kind in {"done", "error"}:
                        terminal = True
                        if self.profile and profile:
                            self.profile_outcome = profile[0]
                        if kind == "error":
                            raise RuntimeError(value)
                        return
                    if kind not in {"stage", "progress"}:
                        raise RuntimeError("invalid execution process response")
                    supervise(kind, value)
                elif not process.is_alive():
                    raise RuntimeError("execution process exited without a result")
        finally:
            reader.close()
            if terminal and (self.target is run_task or self.profile):
                # The result is authoritative now. Keep one slot for asynchronous SDK shutdown.
                if self.profile:
                    self.finished = (process, time.monotonic() + EXPORT_SECONDS)
                else:
                    self.reap(force=True)
                    self.finished = (process, time.monotonic() + 2.5)
            else:
                self._terminate(process)
                self.release_profile("capture_interrupted")

    def prepare_profile(self, task_id, values, context):
        if self.pending_cleanup:
            self.profile_outcome = "staging_unavailable"
            return
        if not self.settings.profile_url or not self.settings.profile_directory:
            self.profile_outcome = "profile_unavailable"
            return
        directory = None
        try:
            directory = tempfile.mkdtemp(prefix="t2i-profile-", dir=self.settings.profile_directory)
            export_gate, allow_export = context.Pipe(duplex=False)
        except OSError:
            if directory is not None:
                self.clean(directory, task_id)
            self.profile_outcome = "staging_unavailable"
            return
        self.reap(force=True)
        self.profile = (task_id, directory, allow_export)
        values["profile_directory"] = directory
        values["export_gate"] = export_gate

    def allow_export(self):
        if self.profile and self.profile_outcome == "exporting":
            try:
                self.profile[2].send_bytes(b"\x01")
            except OSError:
                logger.warning("Profile process exited before export task=%s", self.profile[0])

    def clean(self, directory, task_id):
        try:
            shutil.rmtree(directory)
        except FileNotFoundError:
            pass
        except OSError as error:
            self.pending_cleanup.append((directory, task_id))
            self.next_cleanup = time.monotonic() + 5
            logger.warning("Profile cleanup deferred task=%s directory=%s (%s)",
                           task_id, directory, type(error).__name__)

    def release_profile(self, reason):
        if self.profile:
            task_id, directory, gate = self.profile
            self.profile = None
            gate.close()
            self.clean(directory, task_id)
            if self.profile_outcome == "exporting":
                self.profile_status(task_id, reason)

    def drain_profile(self, stopping, committed):
        while committed and self.profile and not stopping.wait(0.1):
            self.reap()
        if self.profile:
            self.reap(force=True)

    def reap(self, force=False):
        if self.pending_cleanup and time.monotonic() >= self.next_cleanup:
            self.clean(*self.pending_cleanup.popleft())
        if self.finished is None:
            return
        process, deadline = self.finished
        if not process.is_alive():
            process.close()
            self.release_profile("export_interrupted")
        elif force or time.monotonic() >= deadline:
            self._terminate(process)
            self.release_profile("export_timeout" if time.monotonic() >= deadline else "export_interrupted")
        else:
            return
        self.finished = None

    def close(self):
        if self.finished is not None:
            if self.profile:
                self.reap(force=True)
                return
            process, deadline = self.finished
            process.join(max(0, deadline - time.monotonic()))
            self.reap(force=True)

    @staticmethod
    def _terminate(process):
        # Native libraries may never return or may ignore SIGTERM.
        if process.is_alive():
            process.terminate()
        process.join(0.5)
        if process.is_alive():
            process.kill()
            process.join(2)
        if process.is_alive():
            raise RuntimeError("execution process could not be reaped")
        process.close()
