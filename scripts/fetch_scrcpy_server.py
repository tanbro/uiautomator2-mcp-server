"""Download the bundled scrcpy-server jar into ``src/u2mcp/assets``.

The jar is a binary asset and is deliberately NOT committed to git. Run this
script once after cloning (and whenever ``SCRCPY_SERVER_VERSION`` changes):

    python scripts/fetch_scrcpy_server.py

PyInstaller bundles the file into the executable; setuptools includes it as
package data when present.
"""

from __future__ import annotations

import hashlib
import sys
import urllib.request
from pathlib import Path

SCRCPY_SERVER_VERSION = "3.1"
SCRCPY_SERVER_SHA256 = "958f0944a62f23b1f33a16e9eb14844c1a04b882ca175a738c16d23cb22b86c0"

ASSET_NAME = f"scrcpy-server-v{SCRCPY_SERVER_VERSION}"
DOWNLOAD_URL = f"https://github.com/Genymobile/scrcpy/releases/download/v{SCRCPY_SERVER_VERSION}/{ASSET_NAME}"
DEST = Path(__file__).resolve().parent.parent / "src" / "u2mcp" / "assets" / ASSET_NAME


def main() -> int:
    DEST.parent.mkdir(parents=True, exist_ok=True)
    if DEST.is_file():
        if verify(DEST):
            print(f"{DEST} already present and verified")
            return 0
        print(f"{DEST} exists but sha256 mismatch, re-downloading")

    print(f"downloading {DOWNLOAD_URL} ...")
    urllib.request.urlretrieve(DOWNLOAD_URL, DEST)
    if not verify(DEST):
        print(f"sha256 mismatch for {DEST}", file=sys.stderr)
        DEST.unlink(missing_ok=True)
        return 1
    print(f"saved {DEST}")
    return 0


def verify(path: Path) -> bool:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return digest == SCRCPY_SERVER_SHA256


if __name__ == "__main__":
    raise SystemExit(main())
