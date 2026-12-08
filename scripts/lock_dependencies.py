"""Generate the Linux CPython 3.11 lock from a clean resolved wheel set."""

import argparse
import email
import hashlib
from pathlib import Path
import zipfile

p = argparse.ArgumentParser()
p.add_argument("wheels", type=Path)
p.add_argument("output", type=Path)
a = p.parse_args()
items = {}
for path in sorted(a.wheels.glob("*.whl")):
    with zipfile.ZipFile(path) as archive:
        names = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
        if len(names) != 1:
            raise ValueError("Expected one wheel METADATA: " + path.name)
        meta = email.message_from_bytes(archive.read(names[0]))
    name, version = meta["Name"], meta["Version"]
    if not name or not version:
        raise ValueError("Missing wheel name/version: " + path.name)
    if name.lower() in items:
        raise ValueError("duplicate dependency: " + name)
    digest_hash = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest_hash.update(block)
    digest = digest_hash.hexdigest()
    items[name.lower()] = f"{name}=={version} --hash=sha256:{digest}"
if not items:
    raise ValueError("Cannot generate an empty dependency lock")
a.output.write_text(
    "# Linux x86_64 / CPython 3.11; install with --require-hashes\n"
    + "\n".join(items[k] for k in sorted(items))
    + "\n"
)
print("Locked dependency wheels:", len(items))
