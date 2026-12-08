"""Redis queue adapter; all task mutations use the shared state-machine scripts."""
from pathlib import Path
import time
import redis
from opentelemetry import trace
from . import CONSUMER_GROUP
from .observability import observe
from .profiling import EXPORT_SECONDS

CONTRACTS = Path(__file__).resolve().parents[2] / "contracts"


class QueueRedis(redis.Redis):
    def execute_command(self, *args, **kwargs):
        # Contrib Redis tracing serializes command arguments and raw exceptions.
        # Only trace commands within message processing and use their fixed operation name.
        if not trace.get_current_span().get_span_context().is_valid:
            return super().execute_command(*args, **kwargs)
        with observe(args[0], kind=trace.SpanKind.CLIENT, attributes={
            "db.system.name": "redis", "db.operation.name": args[0],
        }):
            return super().execute_command(*args, **kwargs)


def now_ms():
    return time.time_ns() // 1_000_000


class Store:
    def __init__(self, settings, worker_id):
        self.settings, self.worker_id = settings, worker_id
        self.db = QueueRedis.from_url(settings.redis_url, decode_responses=True, socket_timeout=1, socket_connect_timeout=1, retry_on_timeout=False)
        self.stream = "queue:tasks:" + settings.group
        self.scripts = {p.stem: self.db.register_script(p.read_text()) for p in CONTRACTS.glob("*.lua")}

    def initialize(self):
        from .settings import valid_group
        if not valid_group(self.settings.group):
            raise ValueError("invalid GROUP_ID")
        legacy = self.db.type("tasks:" + self.settings.group) == "stream"
        if legacy and self.settings.group == "dead":
            legacy = any(group["name"] == CONSUMER_GROUP for group in self.db.xinfo_groups("tasks:dead"))
        if legacy:
            raise ValueError("legacy queue detected; stop writers and run make migrate-queues (reserved-key conflicts require manual recovery)")
        try:
            self.db.xgroup_create(self.stream, CONSUMER_GROUP, id="0", mkstream=True)
        except redis.ResponseError as error:
            if "BUSYGROUP" not in str(error):
                raise

    def claim(self, task_id):
        return bool(self.scripts["claim"](keys=["task:" + task_id, "tasks:active"],
                    args=[task_id, self.worker_id, now_ms(), self.settings.lease_ms, self.settings.execution_timeout_ms]))

    def get(self, task_id):
        return self.db.hgetall("task:" + task_id)

    def heartbeat(self, task_id, stage="", progress=""):
        return bool(self.scripts["heartbeat"](keys=["task:" + task_id, "tasks:active"],
                    args=[task_id, self.worker_id, now_ms(), self.settings.lease_ms, stage, progress]))

    def finish(self, task_id, status, error, duration, profile_outcome=""):
        return bool(self.scripts["finish"](keys=["task:" + task_id, "tasks:active"],
                    args=[task_id, self.worker_id, now_ms(), status, error[:300], round(duration, 3),
                          profile_outcome, (EXPORT_SECONDS + 8) * 1000]))

    def timeout(self, task_id):
        self.scripts["timeout"](keys=["task:" + task_id, "tasks:active"], args=[task_id, now_ms()])

    def fail_profile(self, task_id, detail):
        try:
            code = self.scripts["profile"](keys=["task:" + task_id, "profiles:exporting"],
                args=[task_id, self.worker_id, self.settings.group, "fail", now_ms(), detail, ""])
            return code == 204
        except Exception:
            import logging
            logging.getLogger(__name__).warning("Profile failure state unavailable task=%s", task_id)
            return False

    def acknowledge(self, task_id, message_id):
        return bool(self.scripts["ack"](keys=["task:" + task_id, self.stream], args=[CONSUMER_GROUP, message_id]))

    def read(self):
        batch = self.db.xreadgroup(CONSUMER_GROUP, self.worker_id, {self.stream: ">"}, count=1, block=500)
        return [entry for _, entries in batch for entry in entries]

    def recover(self, cursor="0-0"):
        result = self.db.xautoclaim(self.stream, CONSUMER_GROUP, self.worker_id, min_idle_time=self.settings.lease_ms, start_id=cursor, count=20)
        return result[0], result[1]

    def reject(self, message_id):
        # Invalid envelopes are retained in a bounded dead-letter stream for inspection.
        script = self.db.register_script("""
redis.call('XADD',KEYS[2],'MAXLEN','~',100,'*','message_id',ARGV[2],'reason','invalid task identity')
redis.call('XACK',KEYS[1],ARGV[1],ARGV[2]);redis.call('XDEL',KEYS[1],ARGV[2]);return 1
""")
        script(keys=[self.stream, "tasks:dead"], args=[CONSUMER_GROUP, message_id])
