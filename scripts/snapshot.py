"""Create or verify a source manifest, excluding configuration, credentials and runtime data."""

import argparse
import hashlib
import json
from pathlib import Path
from ops.source import inventory

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("manifest", type=Path)
parser.add_argument("--verify", action="store_true")
args = parser.parse_args()
files = inventory(Path.cwd(), args.manifest)
if args.verify:
    if files != json.loads(args.manifest.read_text()):
        raise SystemExit("Source snapshot mismatch")
    print("Verified source files:", len(files))
else:
    args.manifest.parent.mkdir(parents=True, exist_ok=True)
    args.manifest.write_text(json.dumps(files, indent=2) + "\n")
    print("Source files:", len(files))
print("Manifest SHA-256:", hashlib.sha256(args.manifest.read_bytes()).hexdigest())
