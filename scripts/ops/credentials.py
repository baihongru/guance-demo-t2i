"""Local secrets are written privately and never passed in process arguments."""
import base64
import fcntl
import json
import os
from pathlib import Path
import secrets
import tempfile
from contextlib import contextmanager

from .config import ROOT
from .render import operation

LOCAL = ROOT / "deploy/secrets.local.json"
EXAMPLE = ROOT / "deploy/secrets.example.json"


def private_write(path, data, *, create=False):
    path = Path(path)
    if path.is_symlink():
        raise ValueError("Refusing symbolic link: " + path.name)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + ".", delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            if create:
                try:
                    os.link(tmp, path)
                except FileExistsError:
                    pass
            else:
                os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def initialize():
    for kind in ("config", "secrets"):
        directory = ROOT / "deploy"
        private_write(directory / (kind + ".local.json"),
                      (directory / (kind + ".example.json")).read_bytes(), create=True)


@contextmanager
def local_lock(path):
    fd = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def manage(project, action, path=LOCAL):
    if action not in ("ensure", "import", "push"):
        raise ValueError("credentials ACTION must be ensure, import or push")
    with local_lock(path):
        if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
            raise ValueError("Expected a private regular deploy/secrets.local.json (0600)")
        local = json.loads(path.read_bytes())
        if not isinstance(local, dict) or local.keys() != json.loads(EXAMPLE.read_bytes()).keys() or not all(isinstance(v, str) for v in local.values()):
            raise ValueError("Invalid fields in deploy/secrets.local.json")
        app_keys = ["APP_PASSWORD", "WORKER_TOKEN"]
        if project.config["otel"]["use_headers"]:
            app_keys.append("OTEL_EXPORTER_OTLP_HEADERS")
        groups = {project.target["application_secret"]: app_keys, "t2i-profile-access": ["PROFILE_READ_TOKEN"]}
        writes = []
        effective = {}
        for name, keys in groups.items():
            obj = project.get("Secret", name)
            if obj and action == "push":
                project.ownership(obj)
            if not obj and action == "import":
                raise ValueError("Missing Secret/" + name)
            data = (obj or {}).get("data", {})
            for key in keys:
                remote = base64.b64decode(data.get(key, ""), validate=True).decode()
                if obj and not remote and action != "push":
                    raise ValueError(f"Missing {key} in Secret/{name}")
                if action == "import":
                    local[key] = remote
                elif action == "ensure" and remote and local[key] and remote != local[key]:
                    raise ValueError(f"{key} differs between secrets.local.json and Secret/{name}; select import or push")
                if not obj and not local[key] and action == "ensure" and key != "OTEL_EXPORTER_OTLP_HEADERS":
                    local[key] = secrets.token_urlsafe(32)
                effective[key] = local[key] or remote
                if not effective[key] or (action == "push" and not local[key]):
                    raise ValueError("Set " + key + " in deploy/secrets.local.json")
            if action != "import" and (not obj or action == "push"):
                writes.append((name, keys, obj))
        if len(effective["PROFILE_READ_TOKEN"].encode()) < 24 or effective["WORKER_TOKEN"] == effective["PROFILE_READ_TOKEN"]:
            raise ValueError("PROFILE_READ_TOKEN must be distinct from WORKER_TOKEN and at least 24 bytes")
        private_write(path, (json.dumps(local, indent=2) + "\n").encode())
        for name, keys, obj in writes:
            if obj is None:
                obj = operation("secret", project.config, project.images, {}, name=name, credentials={k:local[k] for k in keys})
                verb = "create"
            else:
                verb = "replace"
            data = obj.setdefault("data", {})
            encoded = {k:base64.b64encode(local[k].encode()).decode() for k in keys}
            if all(data.get(k) == v for k,v in encoded.items()):
                continue
            if verb == "replace":
                data.update(encoded)
            result = project.kubectl(verb, "-f", "-", input=json.dumps(obj), text=True, capture_output=True, check=False)
            if result.returncode:
                raise ValueError(f"Secret/{name} {verb} failed; check permissions or resourceVersion and retry")
