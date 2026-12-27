"""Check that the natural images are complete and unchanged; reads only."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from rpi_vstim.core.asset_audit import AssetAuditError, verify_corpus

DEFAULT_ROOT = (
    Path(__file__).resolve().parents[3]
    / "assets/natural_images/stringer_natimg2800_center_crop"
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, nargs="?", default=DEFAULT_ROOT)
    args = parser.parse_args(argv)
    try:
        report = verify_corpus(args.root)
    except (AssetAuditError, OSError) as exc:
        print(f"images are not valid: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
