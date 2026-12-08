"""Transfer only inventoried public source, with remote-drift checks and a recovery copy."""

import io
import json
from pathlib import Path
import shlex
import subprocess
import tarfile
import uuid
from .config import ROOT
from .source import inventory

# Sent over SSH stdin, so first sync does not require preinstalled project helpers.
REMOTE = (
    (ROOT / "scripts/ops/source.py").read_text()
    + "\n"
    + (ROOT / "scripts/ops/sync_remote.py").read_text()
    + "\nsync_main(inventory)\n"
)


def sync(config):
    host = config["sync"]["host"]
    directory = config["sync"]["directory"]
    if not host or host.startswith("-") or any(x in host for x in " \n\r"):
        raise ValueError("Set a valid sync.host")
    if (
        not directory
        or ".." in Path(directory).parts
        or not (directory.startswith("~/") or directory.startswith("/"))
    ):
        raise ValueError("sync.directory must be an explicit absolute or ~/ path")
    if Path(directory).parts[-2:] != ("workspace", "guance-demo-t2i"):
        raise ValueError("Remote target must be workspace/guance-demo-t2i")
    quoted = (
        '"$HOME"/' + shlex.quote(directory[2:])
        if directory.startswith("~/")
        else shlex.quote(directory)
    )
    prefix = "mkdir -p " + quoted + " && cd " + quoted + " && "
    print("Source:", ROOT, "Target:", host + ":" + directory, flush=True)
    result = subprocess.run(
        ["ssh", host, prefix + "python3 - inspect"],
        input=REMOTE,
        text=True,
        capture_output=True,
        check=True,
    )
    remote = json.loads(result.stdout)
    local = inventory(ROOT)
    if remote["current"] == local:
        print("Target already matches the complete source snapshot")
        return
    if remote["current"] and remote["baseline"] != remote["current"]:
        raise ValueError(
            "Remote source is modified or has no verified baseline; preserve/reconcile it before sync"
        )
    token = uuid.uuid4().hex
    stage = ".runtime/cache/incoming-" + token
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        for item in local:
            tar.add(
                ROOT / item["path"], arcname="source/" + item["path"], recursive=False
            )
        for name, data in [
            ("manifest.json", local),
            ("before.json", remote["current"]),
        ]:
            value = json.dumps(data).encode()
            info = tarfile.TarInfo(name)
            info.size = len(value)
            info.mode = 0o600
            tar.addfile(info, io.BytesIO(value))
    subprocess.run(
        [
            "ssh",
            host,
            prefix
            + "test ! -L .runtime && test ! -L .runtime/cache && mkdir -p "
            + stage
            + " && tar -xzf - -C "
            + stage,
        ],
        input=archive.getvalue(),
        check=True,
    )
    subprocess.run(
        ["ssh", host, prefix + "python3 - apply " + token],
        input=REMOTE,
        text=True,
        check=True,
    )
