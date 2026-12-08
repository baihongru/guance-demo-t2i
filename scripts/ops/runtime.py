"""Runtime ownership: rebuildable cache, durable state, immutable run identity, backups."""

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import uuid
from .config import ROOT, digest
from .source import inventory

RUNTIME = ROOT / ".runtime"
CACHE = RUNTIME / "cache"
STATE = RUNTIME / "state"
RUNS = RUNTIME / "runs"
BACKUPS = RUNTIME / "backups"


def now():
    return datetime.now(timezone.utc).isoformat()


def read_json(path, default=None):
    return json.loads(Path(path).read_text()) if Path(path).exists() else default


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.replace(path)


def config_identity(config):
    return {
        "path": getattr(config, "source", None),
        "file_sha256": getattr(config, "source_sha256", None),
        "effective_sha256": digest(config),
    }


class RunRecord:
    def __init__(
        self, action, config=None, *, target=None, directory=None, runtime=None
    ):
        runtime = Path(runtime or RUNTIME)
        ident = (
            datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            + "-"
            + action
            + "-"
            + uuid.uuid4().hex[:12]
        )
        self.directory = (
            Path(directory) if directory is not None else runtime / "runs" / ident
        )
        self.directory.mkdir(parents=True, exist_ok=False)
        target = (
            target
            if target is not None
            else (
                {
                    "kind": "kubernetes",
                    "context": config["cluster"]["context"],
                    "namespace": config["cluster"]["namespace"],
                    "base_url": config["acceptance"]["base_url"],
                }
                if config is not None
                else {"kind": "local-workspace"}
            )
        )
        self.data = {
            "run_id": ident,
            "action": action,
            "started_at": now(),
            "finished_at": None,
            "status": "running",
            "passed": False,
            "target": target,
            "configuration": config_identity(config) if config is not None else None,
            "source": {"directory": str(ROOT), "sha256": None},
        }
        self.path = self.directory / "run.json"
        self.update()
        # latest is an index to an attempt, never a second success report.
        key = digest(
            {
                "action": action,
                "target": target,
                "configuration_path": (
                    self.data["configuration"]["path"]
                    if self.data["configuration"]
                    else None
                ),
            }
        )[:16]
        write_json(
            runtime / "state/latest" / (action + "-" + key + ".json"),
            {
                "run_id": ident,
                "record": (
                    str(self.path.relative_to(runtime))
                    if self.path.is_relative_to(runtime)
                    else str(self.path)
                ),
            },
        )
        print("Run record: " + str(self.path), flush=True)

    def __enter__(self):
        try:
            files = inventory(ROOT)
            write_json(self.directory / "source-manifest.json", files)
            self.data["source"]["sha256"] = digest(files)
            self.update()
        except BaseException as error:
            self.__exit__(type(error), error, error.__traceback__)
            raise
        return self

    def update(self, **values):
        self.data.update(values)
        write_json(self.path, self.data)

    def __exit__(self, kind, error, traceback):
        self.data.update(
            finished_at=now(),
            status="failed" if error else "passed",
            passed=error is None,
        )
        if error:
            self.data["error"] = {"type": type(error).__name__, "message": str(error)}
        self.update()
        return False


def migrate_runtime(runtime=RUNTIME):
    """Copy known durable state; leave all historical evidence and configurations intact."""
    runtime = Path(runtime)
    if runtime.is_symlink() or (runtime / "state").is_symlink():
        raise ValueError("State migration refuses symlinks")
    mappings = {}
    for name in (
        "release.json",
        "deployment-state.json",
        "synced-source.json",
        "source-manifest.json",
    ):
        source, target = runtime / name, runtime / "state" / name
        if not source.exists():
            continue
        if source.is_symlink() or target.is_symlink():
            raise ValueError("State migration refuses symlinks")
        if target.exists():
            # The new state may have advanced since the previous migration.
            mappings[name] = {"target": str(target), "copied": False}
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        if source.read_bytes() != target.read_bytes():
            raise ValueError("State migration verification failed")
        mappings[name] = {
            "target": str(target),
            "copied": True,
            "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        }
    index = runtime / "state/legacy-index.json"
    if not index.exists():
        write_json(
            index,
            {
                "recorded_at": now(),
                "policy": "Historical only; not current configuration or current acceptance",
                "entries": sorted(
                    p.name
                    for p in runtime.iterdir()
                    if p.name not in {"cache", "state", "runs", "backups"}
                ),
                "state_copies": mappings,
            },
        )
    print("Legacy files retained; state migration index: " + str(index))
    configs_index = runtime / "state/legacy-configs.json"
    if not configs_index.exists():
        configs = []
        for path in sorted(
            set(runtime.glob("*/config.json")) | set(runtime.glob("*/*/config.json"))
        ):
            if path.relative_to(runtime).parts[0] in {
                "cache",
                "state",
                "runs",
                "backups",
            }:
                continue
            configs.append(
                {
                    "path": str(path),
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "purpose": "Historical test configuration; not an active operating entry",
                }
            )
        write_json(configs_index, {"recorded_at": now(), "configurations": configs})


def clean_cache(runtime=RUNTIME):
    runtime = Path(runtime)
    cache = runtime / "cache"
    if runtime.is_symlink() or cache.is_symlink():
        raise ValueError("Cache cleanup refuses symlinks")
    if cache.exists():
        shutil.rmtree(cache)
    print("Removed rebuildable cache only: " + str(cache))
