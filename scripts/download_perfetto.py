"""Download and verify the pinned, unmodified official Perfetto UI release."""
import argparse
import hashlib
from pathlib import Path
import tempfile
import urllib.request
import zipfile

VERSION = "v59.1"
SHA256 = "df4433f5d8d98d2c490249870944c819ff85206f61e55e5983bbcc2338c83904"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dest", type=Path, required=True)
    parser.add_argument("--cache", type=Path)
    args = parser.parse_args()
    args.dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="perfetto-") as folder:
        archive = args.cache and args.cache / "perfetto-ui.zip"
        if not archive or not archive.is_file():
            archive = Path(folder) / "ui.zip"
            urllib.request.urlretrieve(f"https://github.com/google/perfetto/releases/download/{VERSION}/perfetto-ui.zip", archive)
        if hashlib.sha256(archive.read_bytes()).hexdigest() != SHA256:
            raise ValueError("Perfetto archive checksum mismatch")
        with zipfile.ZipFile(archive) as source:
            for name in source.namelist():
                if name.startswith("/") or ".." in Path(name).parts:
                    raise ValueError("invalid archive path")
            source.extractall(args.dest)
    print("Verified Perfetto", VERSION)


if __name__ == "__main__":
    main()
