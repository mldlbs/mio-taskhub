# -*- coding: utf-8 -*-
"""Generate a new Ed25519 updater signing keypair.

Writes the private seed (base64) to the key file and prints the public key.
Rotating the key requires updating DEFAULT_PUBLIC_KEY_B64 in signing.py.
"""
from __future__ import annotations

import argparse
import base64
import os
import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--key", default=os.path.expanduser(
        "~/.mio_taskhub/update-signing.key"))
    p.add_argument("--force", action="store_true")
    args = p.parse_args()
    path = Path(args.key)
    if path.exists() and not args.force:
        print(f"key exists: {path} (use --force to replace)", file=sys.stderr)
        return 2
    key = Ed25519PrivateKey.generate()
    seed = key.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
        serialization.NoEncryption())
    pub = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(base64.b64encode(seed).decode("ascii") + "\n",
                    encoding="ascii")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    print(base64.b64encode(pub).decode("ascii"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
