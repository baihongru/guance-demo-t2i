"""Remote half of source synchronization; inventory is supplied from source.py."""

import json
from pathlib import Path
import shutil
import sys
import fcntl


def sync_main(inventory):
    root = Path.cwd()
    runtime = root / ".runtime"
    if runtime.is_symlink():
        raise SystemExit("Runtime directory cannot be a symlink")
    runtime.mkdir(exist_ok=True)
    for name in (
        "state",
        "cache",
        "backups",
        "backups/sync",
        "state/sync.lock",
        "state/synced-source.json",
        "state/source-manifest.json",
        "synced-source.json",
        "source-manifest.json",
    ):
        if (runtime / name).is_symlink():
            raise SystemExit("Synchronization metadata cannot be a symlink")
    (runtime / "state").mkdir(exist_ok=True)
    with (runtime / "state/sync.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = inventory(root)
        baseline = None
        for name in (
            "state/synced-source.json",
            "state/source-manifest.json",
            "synced-source.json",
            "source-manifest.json",
        ):
            path = runtime / name
            if path.exists():
                baseline = json.loads(path.read_text())
                break
        if sys.argv[1] == "inspect":
            print(json.dumps({"current": current, "baseline": baseline}))
            return
        token = sys.argv[2]
        if not token.isalnum():
            raise SystemExit("Invalid transfer identity")
        stage = runtime / "cache" / ("incoming-" + token)
        if stage.is_symlink():
            raise SystemExit("Transfer directory cannot be a symlink")
        manifest = json.loads((stage / "manifest.json").read_text())
        inspected = json.loads((stage / "before.json").read_text())
        if current != inspected:
            raise SystemExit("Target changed during transfer")
        if inventory(stage / "source") != manifest:
            raise SystemExit("Incoming source hash mismatch")
        backup = runtime / "backups/sync" / token
        saved_source = backup / "source"
        saved_source.mkdir(parents=True)
        for item in current:
            destination = saved_source / item["path"]
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root / item["path"], destination)
        if inventory(saved_source) != current:
            raise SystemExit(
                "Backup verification failed; source has not been overwritten"
            )
        (backup / "manifest.json").write_text(json.dumps(current))
        try:
            # Remove only obsolete inventoried files, then empty source directories.
            # This also permits a source path to change between file and directory.
            wanted = {item["path"] for item in manifest}
            for item in current:
                if item["path"] in wanted:
                    continue
                old = root / item["path"]
                old.unlink()
                parent = old.parent
                while parent != root:
                    try:
                        parent.rmdir()
                    except OSError:
                        break
                    parent = parent.parent
            for item in manifest:
                destination = root / item["path"]
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(stage / "source" / item["path"], destination)
            if inventory(root) != manifest:
                raise ValueError("Post-sync source verification failed")
            temporary = runtime / "state" / ("synced-source-" + token + ".json")
            temporary.write_text(json.dumps(manifest, indent=2) + "\n")
            temporary.replace(runtime / "state/synced-source.json")
            shutil.rmtree(stage)
        except BaseException:
            print(
                "Source sync incomplete; verified recovery copy: " + str(backup),
                file=sys.stderr,
            )
            raise
        print("Source synchronized and verified; recovery copy: " + str(backup))
