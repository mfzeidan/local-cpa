"""Allow running LocalCPA directly via `python3 -m local_cpa`."""
from __future__ import annotations

import sys

from .cli import main

if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, FileNotFoundError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
