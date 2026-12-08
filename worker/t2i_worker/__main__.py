import logging
import signal
import threading
import time
import uuid
from .executor import Executor
from .model import verify_model
from .process import ProcessRunner
from .settings import Settings
from .store import Store
from .telemetry import configure_logging, start


def main():
    configure_logging()
    settings = Settings.load()
    settings.ready_file.unlink(missing_ok=True)
    stopping = threading.Event()
    drain_deadline = None

    def drain(*_):
        nonlocal drain_deadline
        if drain_deadline is None:
            drain_deadline = time.monotonic() + settings.drain_seconds
            stopping.set()
            settings.ready_file.unlink(missing_ok=True)

    def ready():
        settings.ready_file.touch()
        if stopping.is_set():
            settings.ready_file.unlink(missing_ok=True)

    signal.signal(signal.SIGTERM, drain)
    signal.signal(signal.SIGINT, drain)
    worker_id = uuid.uuid4().hex
    telemetry = start(settings.group, "supervisor")
    try:
        store = Store(settings, worker_id)
    except Exception:
        telemetry.close()
        raise
    runner = ProcessRunner(settings, worker_id, profile_status=store.fail_profile)
    try:
        verify_model(settings.model_path)
        executor = Executor(store, runner, ready, stopping, lambda: drain_deadline)
        cursor, recovery_due = "0-0", 0
        while not stopping.is_set():
            try:
                runner.reap()
                store.initialize()
                entries = []
                if not stopping.is_set() and time.monotonic() >= recovery_due:
                    cursor, entries = store.recover(cursor)
                    recovery_due = time.monotonic() + (10 if cursor == "0-0" else 0)
                recovered = bool(entries)
                if not stopping.is_set() and not entries:
                    entries = store.read()
                ready()
                for message_id, message in entries:
                    if stopping.is_set():
                        break
                    executor.execute(message_id, message, recovered=recovered)
            except Exception as error:
                settings.ready_file.unlink(missing_ok=True)
                logging.warning("queue operation failed (%s); pending entries remain recoverable",
                                type(error).__name__)
                stopping.wait(3)
    finally:
        if stopping.is_set():
            logging.info("worker draining; queue intake stopped")
        try:
            runner.close()
        finally:
            try:
                settings.ready_file.unlink(missing_ok=True)
                store.db.close()
            finally:
                telemetry.close()


if __name__ == "__main__":
    main()
