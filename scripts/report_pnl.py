#!/usr/bin/env python3
"""
P/L report for an alert journal - works on any CSV produced by the bot.

Useful when the journal lives on another machine: copy the CSV over and run
this script on it.  Read only, no network, no trading.

    python scripts/report_pnl.py
    python scripts/report_pnl.py /path/to/alerts.csv --limit 20
    python scripts/report_pnl.py /path/to/alerts.csv --json
"""

from __future__ import annotations

import sys
from pathlib import Path

# Allow running the script from a checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from k15m.report import main  # noqa: E402


if __name__ == "__main__":
    sys.exit(main())
