"""
The claim of one alert - the helper of the shared place.  (P1-6)

This script runs on the machine that *holds* the shared directory.  The
other machine reaches it over ssh:

    ssh mac13 'cd /Users/roc/code/kalshi-alerts && .venv/bin/python \
        scripts/claim_alert.py --dir /tmp/k15m-dedup --key <key> --ttl 900'

It answers with one word:

    claimed     - nobody had the claim, this machine may send the alert
    duplicate  - the claim is fresh, the other machine already alerted

Every other answer (a timeout, a broken ssh) means "no answer", and the
caller sends the alert anyway: a de-duplication that cannot be reached must
never silence the trader.

    python scripts/claim_alert.py --dir /tmp/k15m-dedup --key KXETH15M-... --ttl 900
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

# The script has to run inside the repository (it imports the package).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from k15m.dedup import FileClaimStore  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="claim an alert on the shared place")
    parser.add_argument("--dir", required=True, help="the shared directory")
    parser.add_argument("--key", required=True, help="the contract of the alert")
    parser.add_argument("--ttl", type=int, default=900, help="how long the claim silences")
    parser.add_argument("--node", default="", help="the name of this machine")
    args = parser.parse_args(argv)

    store = FileClaimStore(args.dir, ttl_s=args.ttl, node_id=args.node)
    result = store.claim(args.key)
    if result.claimed:
        print("claimed")
        return 0
    print("duplicate")
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
