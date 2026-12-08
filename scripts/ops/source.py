"""One exclusion policy for source manifests, transfer and build context checks."""

import hashlib
import os
from pathlib import Path

EXCLUDED = {
    ".git",
    ".runtime",
    ".local",
    "models",
    "artifacts",
    ".cache",
    ".venv",
    "node_modules",
    "__pycache__",
    "dist",
}


def excluded(name):
    return (
        name in EXCLUDED
        or name.endswith(".local.json")
        or ".local.json." in name
        or name.startswith(".env")
        or name.endswith((".egg-info", ".pyc", ".test"))
    )


def inventory(root, skip=None):
    root = Path(root).resolve()
    files = []
    for directory, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not excluded(d))
        for name in dirs:
            if (Path(directory) / name).is_symlink():
                raise ValueError(
                    "Source directory symlinks are not supported: "
                    + str(Path(directory) / name)
                )
        for name in sorted(names):
            if excluded(name):
                continue
            path = Path(directory) / name
            if skip and path.resolve() == Path(skip).resolve():
                continue
            if path.is_symlink():
                raise ValueError("Source symlinks are not supported: " + str(path))
            files.append(
                {
                    "path": path.relative_to(root).as_posix(),
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "mode": path.stat().st_mode & 0o777,
                }
            )
    return sorted(files, key=lambda x: x["path"])
