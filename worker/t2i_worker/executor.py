"""Serial task supervision, lease fencing and durable completion."""
import logging
import threading
import time
from opentelemetry.trace import SpanKind
from .observability import mark_error, message_context, observe, task_completed
from .process import ExecutionStopped
from . import CONSUMER_GROUP

logger = logging.getLogger(__name__)


class Executor:
    def __init__(self, store, runner, ready=lambda: None, stopping=None, drain_deadline=lambda: None):
        self.store, self.runner, self.ready = store, runner, ready
        self.drain_deadline = drain_deadline
        self.stopping = stopping if stopping is not None else threading.Event()

    def execute(self, message_id, message, *, recovered=False):
        with observe("process " + self.store.stream,
                     context=message_context(message.get("otel_context")),
                     kind=SpanKind.CONSUMER, attributes={
                         "messaging.system": "redis",
                         "messaging.operation.name": "process",
                         "messaging.operation.type": "process",
                         "messaging.destination.name": self.store.stream,
                         "messaging.consumer.group.name": CONSUMER_GROUP,
                         "messaging.message.id": message_id,
                         "t2i.message.recovered": recovered,
                     }) as span:
            try:
                self._execute(message_id, message, span)
            except Exception as error:
                logger.warning("message processing interrupted (%s)", type(error).__name__)
                raise

    def _execute(self, message_id, message, span):
        task_id = message.get("task_id", "")
        if len(task_id) != 32 or any(c not in "0123456789abcdef" for c in task_id):
            self.store.reject(message_id)
            span.add_event("message rejected")
            return
        span.set_attribute("t2i.task.id", task_id)
        started = time.monotonic()
        if self.stopping.is_set():
            return
        if not self.store.claim(task_id):
            span.add_event("claim declined")
            self.store.timeout(task_id)
            self._acknowledge(task_id, message_id, span)
            return
        task = self.store.get(task_id)
        lease_seconds = self.store.settings.lease_ms / 1000
        deadline = started + self.store.settings.execution_timeout_ms / 1000
        last_lease, next_heartbeat = started, started
        stage, progress = "starting", ""
        draining = False

        def supervise(kind, value):
            nonlocal last_lease, next_heartbeat, stage, progress, draining
            now = time.monotonic()
            drain_until = self.drain_deadline()
            if drain_until is not None and not draining:
                draining = True
                logger.info("worker draining active task %s", task_id)
            if drain_until is not None and now >= drain_until:
                raise ExecutionStopped("worker drain timeout")
            if now >= deadline:
                raise ExecutionStopped("execution timeout")
            if now - last_lease >= lease_seconds:
                raise ExecutionStopped("task lease expired")
            if kind == "stage":
                stage = value
            elif kind == "progress":
                progress = value
            if now < next_heartbeat and kind != "stage":
                return
            try:
                if not self.store.heartbeat(task_id, stage=stage, progress=progress):
                    raise ExecutionStopped("task lease lost")
                last_lease = now
                self.ready()
            except ExecutionStopped:
                raise
            except Exception:
                logger.warning("heartbeat unavailable; execution remains bounded by lease")
            next_heartbeat = now + min(5, lease_seconds / 3)
            if time.monotonic() >= min(deadline, last_lease + lease_seconds):
                raise ExecutionStopped("task deadline exceeded")

        status, error = "succeeded", ""
        profiled = task.get("profile_status") == "capturing"
        try:
            values = {"prompt": task["prompt"], "steps": self.store.settings.steps, "seed": int(task_id[:8], 16)}
            if profiled:
                values["profile"] = True
            self.runner.run(task_id, values, supervise)
            supervise(None, None)
        except Exception as exc:
            status, error = "failed", type(exc).__name__ + ": " + str(exc)[:200]
            mark_error(span, type(exc).__name__)
            logger.warning("task %s failed (%s)", task_id, type(exc).__name__)
        duration = time.monotonic() - started
        # Any persistence/ACK exception deliberately leaves the stream entry recoverable.
        persisted = False
        try:
            profile_outcome = (self.runner.profile_outcome,) if profiled else ()
            persisted = self.store.finish(task_id, status, error, duration, *profile_outcome)
            if persisted:
                if profiled:
                    self.runner.allow_export()
                task_completed(status, duration)
                span.set_attribute("t2i.task.outcome", status)
                span.add_event("completion persisted")
            else:
                self.store.timeout(task_id)
                span.add_event("completion fenced")
            self._acknowledge(task_id, message_id, span)  # Lua refuses queued/running tasks.
        finally:
            if profiled:
                self.runner.drain_profile(threading.Event(), persisted)
        logger.info("task %s execution ended: %s %.3fs", task_id, status if persisted else "fenced", duration)

    def _acknowledge(self, task_id, message_id, span):
        if self.store.acknowledge(task_id, message_id):
            span.add_event("message acknowledged")
        else:
            span.add_event("acknowledgement deferred")
