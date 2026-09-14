#!/usr/bin/env python3
"""Export committed source only; no binary downloads or generated binaries."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys

root = Path(__file__).resolve().parents[1]


def git(*args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


if git("status", "--porcelain"):
    raise SystemExit(
        "Commit or preserve working changes before packaging; refusing a dirty source tree"
    )
out = Path(sys.argv[1]).resolve()
if out == root or root in out.parents:
    raise SystemExit("Choose an output directory outside the product repository")
out.mkdir(parents=True, exist_ok=True, mode=0o700)
revision = git("rev-parse", "HEAD")
archive = out / "hermes-tailcat-link-source.tar.gz"
bundle = out / "hermes-tailcat-link.bundle"
git(
    "archive",
    "--format=tar.gz",
    "--prefix=hermes-tailcat-link/",
    "-o",
    str(archive),
    "HEAD",
)
branch = git("symbolic-ref", "HEAD")
git("bundle", "create", str(bundle), "HEAD", branch)
manifest = {
    "revision": revision,
    "tailcat": "v0.6.0",
    "helper_protocol": 1,
    "files": {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (archive, bundle)
    },
}
(out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
print(json.dumps(manifest))
