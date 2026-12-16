# -*- coding: utf-8 -*-
"""Sign dist/latest.json with the updater Ed25519 key.

Key file: base64 raw 32-byte seed (default ~/.mio_taskhub/update-signing.key).
Output: <manifest>.sig (base64 signature, one line).
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mio_taskhub.update.signing import SignatureError, sign_bytes  # noqa: E402


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--manifest", required=True)
    p.add_argument("--key", default=os.environ.get(
        "MIO_UPDATE_SIGNING_KEY_FILE",
        os.path.expanduser("~/.mio_taskhub/update-signing.key")))
    p.add_argument("--out", default=None)
    args = p.parse_args()
    manifest = Path(args.manifest)
    key_path = Path(args.key)
    if not manifest.exists():
        print(f"manifest not found: {manifest}", file=sys.stderr)
        return 2
    if not key_path.exists():
        print(f"signing key not found: {key_path}", file=sys.stderr)
        return 2
    try:
        signature = sign_bytes(manifest.read_bytes(),
                               key_path.read_text(encoding="utf-8"))
    except SignatureError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    out = Path(args.out) if args.out else Path(str(manifest) + ".sig")
    out.write_text(signature + "\n", encoding="ascii")
    print(f"signed {manifest} -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
