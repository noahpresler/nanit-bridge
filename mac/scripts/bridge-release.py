#!/usr/bin/env python3
"""Builds the bridge's release assets for `mac-vX.Y.Z` (see issue #44).

  bridge-release.py build  VERSION OUTDIR        nanit-bridge.tar.gz and bridge.json from HEAD
  bridge-release.py verify OUTDIR [PUBLIC_KEY]   check bridge.json against bridge.json.sig (needs `cryptography`)

The signature is made by the workflow with Sparkle's `sign_update`: base64 Ed25519 over bridge.json's exact bytes.
"""
import base64
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def build(version: str, out: Path) -> None:
    declared = re.search(r'^VERSION\s*=\s*"([^"]+)"', (ROOT / "version.py").read_text(), re.M).group(1)
    if declared != version:
        sys.exit(f"version.py says {declared}, but this release is {version}. Bump version.py with build-app.sh.")
    out.mkdir(parents=True, exist_ok=True)
    tar = out / "nanit-bridge.tar.gz"
    subprocess.run(["git", "-C", str(ROOT), "archive", "--format=tar.gz", f"--prefix=nanit-bridge-{version}/",
                    "-o", str(tar), "HEAD"], check=True)
    commit = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], check=True, capture_output=True,
                            text=True).stdout.strip()
    data = tar.read_bytes()
    manifest = {"version": version, "commit": commit, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
    (out / "bridge.json").write_text(json.dumps(manifest, separators=(",", ":")))


def verify(out: Path, key: str) -> None:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    raw = (out / "bridge.json").read_bytes()
    sig = base64.b64decode((out / "bridge.json.sig").read_text().strip(), validate=True)
    Ed25519PublicKey.from_public_bytes(base64.b64decode(key)).verify(sig, raw)  # raises if wrong
    m = json.loads(raw)
    data = (out / "nanit-bridge.tar.gz").read_bytes()
    assert hashlib.sha256(data).hexdigest() == m["sha256"] and len(data) == m["size"], "tarball doesn't match bridge.json"


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "build":
        build(sys.argv[2], Path(sys.argv[3]))
    elif len(sys.argv) >= 3 and sys.argv[1] == "verify":
        verify(Path(sys.argv[2]), sys.argv[3] if len(sys.argv) > 3 else "")
        print("bridge.json signature verified")
    else:
        sys.exit(__doc__)
