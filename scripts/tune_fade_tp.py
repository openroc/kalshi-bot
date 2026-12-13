#!/usr/bin/env python3
"""
Tune the fade take profit against the recorded fade alerts.

Read only: it reads the alert journal and asks Kalshi for the price path of
the recorded contracts (public candlesticks).  No trading endpoint is touched
and nothing in the journal is modified.

    python scripts/tune_fade_tp.py
    python scripts/tune_fade_tp.py --logbook logs/alerts.csv --direction NO --levels 10-30
"""

from __future__ import annotations

import sys
from pathlib import Path

# Allow running the script from a checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from k15m.tune_fade_tp import main  # noqa: E402


if __name__ == "__main__":
    sys.exit(main())
