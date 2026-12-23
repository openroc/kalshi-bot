"""
Layer 0 - the small primitives that every other layer needs.

This module is the bottom of the dependency graph: it must not import any
other module of the package.  It holds the handful of helpers that used to
be copy-pasted into five modules (reading the journal, parsing a
timestamp) and it names the two different timestamp dialects the code has
to understand:

* :func:`parse_ts`     - the journal dialect: epoch seconds or a *naive*
  ISO stamp ("2026-12-12T17:50"), read as local time.
* :func:`parse_api_ts` - the Kalshi API dialect: ISO-8601 with a trailing
  "Z", read as UTC.

The two are deliberately **not** the same function: a "Z" stamp and a naive
stamp are different points in time, and mixing them up would move a
settlement by hours.
"""

from __future__ import annotations

import csv
import os
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

#: The naive ISO stamps the journal and the CLI accept.
ISO_FORMATS = (
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
)


# ---------------------------------------------------------------- timestamps
def parse_ts(value: Any) -> Optional[float]:
    """
    Epoch seconds or a naive ISO timestamp -> epoch seconds.

    "1797067800", "2026-12-12T17:50", "2026-12-12 17:50:00" and
    "2026-12-12" all work.  A value that cannot be read is ``None``; the
    function never raises, because a broken timestamp must not kill a loop.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    for fmt in ISO_FORMATS:
        try:
            return datetime.strptime(text, fmt).timestamp()
        except ValueError:
            continue
        except (OSError, OverflowError):
            # Windows cannot turn pre-1970 dates into a timestamp.
            return None
    return None


def row_ts(row: Dict[str, str]) -> Optional[float]:
    """The alert time of a journal row (``alert_ts``, then ``alert_ts_iso``)."""
    ts = parse_ts(row.get("alert_ts"))
    if ts is not None:
        return ts
    return parse_ts(row.get("alert_ts_iso"))


def parse_api_ts(value: Any) -> Optional[float]:
    """
    A Kalshi API timestamp -> epoch seconds.

    The API writes ISO-8601 with a timezone ("2026-12-17T05:30:00Z"), older
    payloads used epoch seconds.  A naive stamp is read as UTC.  A broken
    value is ``None`` - it never raises.
    """
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def to_float(value: Any) -> Optional[float]:
    """A number that may arrive as int, float or numeric string (no bools)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


# ----------------------------------------------------------------------- http
def parse_retry_after(value: Optional[str]) -> Optional[float]:
    """
    Read the ``Retry-After`` header of a 429 answer.

    The header holds either a number of seconds ("5") or an HTTP date
    ("Wed, 21 Oct 2015 07:28:00 GMT").  Both are read; anything else is
    ignored (``None``), and the caller falls back to its own backoff.
    """
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        pass
    else:
        return max(0.0, seconds)
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, when.timestamp() - time.time())


# -------------------------------------------------------------------- journal
def read_journal_rows(
    path: str | os.PathLike,
    *,
    missing_ok: bool = True,
    ignore_errors: bool = True,
) -> List[Dict[str, str]]:
    """
    Read the alert journal (a CSV with a header row).

    The file is opened, read and closed in one go, so the window in which
    the bot cannot replace the journal is as short as possible.

    ``missing_ok`` decides what a journal that does not exist means: an
    empty list (the default) or a ``FileNotFoundError``.  ``ignore_errors``
    decides what an unreadable file means: an empty list (the default) or
    the original ``OSError``.
    """
    file_path = Path(path)
    if not file_path.exists():
        if missing_ok:
            return []
        raise FileNotFoundError(str(file_path))
    try:
        with file_path.open("r", newline="", encoding="utf-8-sig") as fh:
            rows = list(csv.DictReader(fh))
    except OSError:
        if ignore_errors:
            return []
        raise
    return [dict(row) for row in rows]


def filter_setup_rows(
    rows: List[Dict[str, str]],
    setup: str,
    direction: Optional[str] = None,
) -> List[Dict[str, str]]:
    """The rows of one setup (and optionally one direction), oldest first."""
    out: List[Dict[str, str]] = []
    for row in rows:
        if (row.get("setup") or "").strip().lower() != setup:
            continue
        if direction and (row.get("direction") or "").strip().upper() != direction.upper():
            continue
        out.append(row)
    return out
