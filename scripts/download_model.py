"""Download and inventory the supported model revision."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from t2i_worker.model import MODEL_ID, MODEL_REVISION, MODEL_FILES, verify_model

FILES = sorted(MODEL_FILES)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dest", type=Path, default=Path("models/tiny-sd"))
    args = parser.parse_args()
    files = []
    for name in FILES:
        target = args.dest / name
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(target.suffix + ".part")
        try:
            with urllib.request.urlopen(f"https://huggingface.co/{MODEL_ID}/resolve/{MODEL_REVISION}/{name}", timeout=120) as source, temporary.open("wb") as output:
                while block := source.read(1024 * 1024):
                    output.write(block)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
        with target.open("rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
        files.append({"path": name, "bytes": target.stat().st_size, "sha256": digest})
        print("Downloaded", name)
    manifest = args.dest / "manifest.json"
    temporary = manifest.with_suffix(".tmp")
    temporary.write_text(json.dumps({"model": MODEL_ID, "revision": MODEL_REVISION, "files": files}, indent=2))
    temporary.replace(manifest)
    verify_model(args.dest)


if __name__ == "__main__":
    main()
