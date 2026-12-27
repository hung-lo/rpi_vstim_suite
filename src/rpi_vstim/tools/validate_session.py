"""Check the files of a finished session; the same as `rpi-vstim inspect-session`."""

from __future__ import annotations

import sys

from rpi_vstim.cli import main as cli


def main(argv: list[str] | None = None) -> int:
    return cli(["inspect-session", *(sys.argv[1:] if argv is None else argv)])


if __name__ == "__main__":
    raise SystemExit(main())
