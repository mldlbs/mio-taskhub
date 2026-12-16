# -*- coding: utf-8 -*-
"""Collect a redacted diagnostics JSON for issue reports."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mio_taskhub.diagnostics import collect  # noqa: E402


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--out", required=True)
    p.add_argument("--db", default=None)
    p.add_argument("--log", default=None)
    p.add_argument("--lines", type=int, default=50)
    args = p.parse_args()
    data = collect(Path(args.db) if args.db else None,
                   Path(args.log) if args.log else None,
                   args.lines)
    out = Path(args.out)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    try:
        os.chmod(out, 0o600)
    except OSError:
        pass
    print(f"wrote {out} (redacted)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
