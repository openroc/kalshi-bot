#!/usr/bin/env python3
"""
Split the alert journal: the old alerts go to an archive file, the new ones
stay in the live journal.

Use it when the rules of the bot change (a new take profit, new filters):
the P/L of the alerts from before the change is not comparable with the P/L
after it, so the two eras are kept apart.  The archive has the same columns
as the live journal, so every read-only tool can read it.

    python scripts/archive_journal.py --before 2026-12-12T17:50
    python scripts/archive_journal.py --before 2026-12-12T17:50 --dry-run

Local files only: no network, no trading.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Allow running the script from a checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from k15m.archive import main  # noqa: E402


if __name__ == "__main__":
    sys.exit(main())
