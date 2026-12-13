#!/usr/bin/env python3
"""
Per-setup statistics of the alert journal (Layer 3 of the roadmap).

Read only: no network, no Telegram, no trading.  Safe to run next to a live
bot.

    python scripts/setup_stats.py
    python scripts/setup_stats.py logs/alerts.csv logs/archive/alerts-*.csv
    python scripts/setup_stats.py logs/alerts.csv --reference logs/alerts.csv
    python scripts/setup_stats.py logs/alerts.csv --json
"""

from __future__ import annotations

import sys
from pathlib import Path

# Allow running the script from a checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from k15m.setup_stats import main  # noqa: E402


if __name__ == "__main__":
    sys.exit(main())
