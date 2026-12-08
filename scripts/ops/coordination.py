"""Serialize maintenance for this project across clients in one namespace."""
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
import json
import sys
import threading
import uuid

from .config import LABEL, PROJECT

NAME = "t2i-maintenance"
TTL = 90
JOURNAL = "t2i.guance-demo/restart"


class Lease:
    def __init__(self, project):
        self.project = project
        self.identity = uuid.uuid4().hex
        self.mutex = threading.Lock()
        self.done = threading.Event()
        self.lost = threading.Event()
        self.journal = None

    def update(self, acquiring=False, releasing=False):
        with self.mutex:
            live = self.project.get("lease", NAME, timeout=10)
            instant = datetime.now(timezone.utc)
            if live:
                self.project.ownership(live)
                spec = live["spec"]
                holder = spec.get("holderIdentity")
                if acquiring and holder:
                    until = datetime.fromisoformat(spec["renewTime"].replace("Z", "+00:00")) + timedelta(seconds=spec["leaseDurationSeconds"])
                    if until > instant:
                        raise ValueError("Another project maintenance operation holds " + NAME)
                elif not acquiring and holder != self.identity:
                    raise ValueError("Project maintenance lock lost")
            else:
                if not acquiring:
                    raise ValueError("Project maintenance lock missing")
                live = {"apiVersion":"coordination.k8s.io/v1", "kind":"Lease",
                        "metadata":{"name":NAME,"labels":{LABEL:PROJECT}}, "spec":{}}
            annotations = live["metadata"].setdefault("annotations", {})
            if acquiring:
                self.journal = json.loads(annotations[JOURNAL]) if JOURNAL in annotations else None
            if self.journal is None:
                annotations.pop(JOURNAL, None)
            else:
                annotations[JOURNAL] = json.dumps(self.journal)
            live["spec"].update(holderIdentity="" if releasing else self.identity,
                                renewTime=instant.isoformat(timespec="microseconds").replace("+00:00", "Z"),
                                leaseDurationSeconds=TTL)
            self.project.kubectl("replace" if "resourceVersion" in live["metadata"] else "create",
                                 "-f", "-", input=json.dumps(live), text=True, capture_output=True, timeout=10)

    def heartbeat(self):
        while not self.done.wait(TTL // 3):
            try:
                self.update()
            except Exception:
                self.lost.set()
                return

    def check(self):
        if self.lost.is_set():
            raise ValueError("Project maintenance lease renewal failed")
        live = self.project.get("lease", NAME, timeout=10)
        if live:
            spec = live["spec"]
            expiry = datetime.fromisoformat(spec["renewTime"].replace("Z", "+00:00")) + timedelta(seconds=spec["leaseDurationSeconds"])
            if expiry <= datetime.now(timezone.utc):
                raise ValueError("Project maintenance lease expired")
        if not live or live["spec"].get("holderIdentity") != self.identity:
            raise ValueError("Project maintenance lease holder changed")


@contextmanager
def coordinate(project, action):
    lease = Lease(project)
    lease.update(acquiring=True)
    project.lease = lease
    thread = threading.Thread(target=lease.heartbeat, daemon=True)
    thread.start()
    try:
        if lease.journal and action != "restart":
            raise ValueError("An interrupted restart must be resumed with make restart")
        yield lease
    finally:
        lease.done.set()
        thread.join()
        project.lease = None
        if not lease.lost.is_set():
            primary = sys.exc_info()[1]
            try:
                lease.update(releasing=True)
            except Exception:
                if primary is None:
                    raise
                print("Could not release maintenance lease; check its holder and expiry", file=sys.stderr)
