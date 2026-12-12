#!/usr/bin/env python3
"""
Reconcile an alert journal against Kalshi's official settlement results.

Read only: one GET per settled contract, no trading endpoint, and the alert
journal itself is never modified.  The comparison is written to a sidecar CSV
(next to the journal by default).

    python scripts/reconcile_settlements.py
    python scripts/reconcile_settlements.py /path/to/alerts.csv --include-tp
"""

from __future__ import annotations

import sys
from pathlib import Path

# Allow running the script from a checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from k15m.reconcile import main  # noqa: E402


if __name__ == "__main__":
    sys.exit(main())
