#!/usr/bin/env python3
"""
Tune the dip take profit against the recorded dip alerts.

Read only: it reads the alert journal and asks Kalshi for the price path of
the recorded contracts (public candlesticks).  No trading endpoint is touched
and nothing in the journal is modified.

    python scripts/tune_dip_tp.py
    python scripts/tune_dip_tp.py --logbook logs/alerts.csv --levels 1-12
"""

from __future__ import annotations

import sys
from pathlib import Path

# Allow running the script from a checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from k15m.tune_dip_tp import main  # noqa: E402


if __name__ == "__main__":
    sys.exit(main())
