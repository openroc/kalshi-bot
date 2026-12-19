"""
CSV journal of every alert.

One row per alert.  The row is created when the alert fires and updated
later when the take-profit is hit and/or the contract settles, so the file
always holds the full life cycle:

    alert_ts, asset, setup, ticker, target_price, direction, entry_ask_cents,
    max_entry_cents, tp_cents, tp_target_cents, price_at_alert, minutes_left,
    filters, odds_at_alert, odds_at_tp, odds_at_expiry, settlement_price,
    outcome, pnl_cents, notes
"""

from __future__ import annotations

import csv
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

HEADERS = [
    "alert_ts",
    "alert_ts_iso",
    "asset",
    "setup",
    "ticker",
    "target_price",
    "direction",
    "entry_ask_cents",
    "max_entry_cents",
    "tp_cents",
    "tp_target_cents",
    "price_at_alert",
    "minutes_left",
    "filters",
    "odds_at_alert",
    "odds_at_tp",
    "odds_at_expiry",
    "settlement_price",
    "outcome",
    "pnl_cents",
    "notes",
]

#: Marker in the ``notes`` column of a row that was booked from Kalshi's own
#: finalized result (the contract had expired while the bot was offline and
#: the official settlement was fetched afterwards).
OFFICIAL_SETTLEMENT_MARKER = "official settlement backfilled"

#: Marker in the ``notes`` column of a row that was booked from Kalshi's own
#: finalized result while the bot was running.
OFFICIAL_RESULT_NOTE = "settled with the official Kalshi result"

#: Every note text that means "this row was booked from the official Kalshi
#: result".  Rows without one of them were settled from the bot's own reading
#: of the price at the close.
OFFICIAL_SETTLEMENT_MARKERS = (
    OFFICIAL_RESULT_NOTE,
    OFFICIAL_SETTLEMENT_MARKER,
)

# ---------------------------------------------------------------------
# The settlement source of a row (P1-3)
# ---------------------------------------------------------------------
#: The journal keeps its 21 columns, so the settlement source of a row has
#: to travel inside the ``notes`` column.  It is written as a token
#: ``src=<source>`` at the end of the notes - the notes are separated by
#: ``"; "``, and only the three values below are accepted, so a sentence that
#: happens to contain the text "src=" cannot be mistaken for a marker.
SETTLEMENT_SOURCE_PREFIX = "src="

#: The row was booked from Kalshi's own finalized result.
SETTLEMENT_SOURCE_OFFICIAL = "official"

#: The row was booked from the bot's own reading of the price at the close.
SETTLEMENT_SOURCE_BOT = "bot"

#: The row was closed by the take profit (the bot's own exit).
SETTLEMENT_SOURCE_TP_EXIT = "tp_exit"

#: Every value the ``src=`` marker may carry.
SETTLEMENT_SOURCES = (
    SETTLEMENT_SOURCE_OFFICIAL,
    SETTLEMENT_SOURCE_BOT,
    SETTLEMENT_SOURCE_TP_EXIT,
)


def settlement_source_marker(source: str) -> str:
    """The note that carries the settlement source of a row."""
    value = str(source or "").strip().lower()
    if value not in SETTLEMENT_SOURCES:
        return ""
    return f"{SETTLEMENT_SOURCE_PREFIX}{value}"


def parse_settlement_source(notes: Any) -> str:
    """
    The settlement source carried by a ``notes`` cell.

    Returns one of :data:`SETTLEMENT_SOURCES` or an empty string when the
    notes carry no marker (every row that was written before 2026-12-19).
    """
    text = str(notes or "")
    if not text:
        return ""
    for token in text.replace("\n", " ").split(";"):
        token = token.strip()
        if not token.startswith(SETTLEMENT_SOURCE_PREFIX):
            continue
        value = token[len(SETTLEMENT_SOURCE_PREFIX):].strip().lower()
        if value in SETTLEMENT_SOURCES:
            return value
    return ""


class Logbook:
    """Append-only CSV journal with in-place updates of alert rows."""

    def __init__(self, path: str | os.PathLike = "logs/alerts.csv") -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._row_index: Dict[str, int] = {}   # alert_id -> row number
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            with self.path.open("w", newline="", encoding="utf-8") as fh:
                csv.writer(fh).writerow(HEADERS)
        else:
            self._load_index()

    def _load_index(self) -> None:
        """Rebuild the alert-id -> row index from an existing journal."""
        try:
            with self.path.open("r", newline="", encoding="utf-8") as fh:
                reader = csv.DictReader(fh)
                for index, row in enumerate(reader, start=2):  # header is row 1
                    ticker = row.get("ticker", "")
                    ts = row.get("alert_ts", "")
                    setup = row.get("setup", "")
                    if ticker and ts:
                        self._row_index[f"{ticker}|{ts}|{setup}"] = index
        except OSError:
            return

    @staticmethod
    def _row_key(ticker: str, ts: str, setup: str) -> str:
        return f"{ticker}|{ts}|{setup}"

    def _index_matches(self, rows: List[List[str]], row_number: int, key: str) -> bool:
        """
        Is the cached row number still the row of that alert?

        The journal can be archived (rotated) while the bot is running: the
        old rows move into an archive file and the live journal starts over.
        The in-memory index then points at rows that no longer exist - or at
        rows that belong to *other* alerts.  Updating the wrong row would
        corrupt another alert's outcome, so the identity of the row is
        checked before anything is written.
        """
        if row_number - 1 < 0 or row_number - 1 >= len(rows):
            return False
        row = rows[row_number - 1]
        if len(row) < 5:
            return False
        ticker, ts, setup = row[4], row[0], row[3]
        return self._row_key(ticker, ts, setup) == key

    # ------------------------------------------------------------- write
    def add_alert(self, alert: Dict[str, Any]) -> None:
        row = {key: alert.get(key, "") for key in HEADERS}
        row["alert_ts_iso"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(float(alert.get("alert_ts", time.time()))))
        with self._lock:
            with self.path.open("a", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=HEADERS)
                writer.writerow(row)
            key = self._row_key(
                str(alert.get("ticker", "")), str(alert.get("alert_ts", "")),
                str(alert.get("setup", "")),
            )
            # Row number of the row we just wrote.
            self._row_index[key] = self._last_row_number()

    def update_alert(self, alert: Dict[str, Any], updates: Dict[str, Any]) -> None:
        """Update fields of an existing row (TP hit, settlement, outcome...)."""
        key = self._row_key(
            str(alert.get("ticker", "")), str(alert.get("alert_ts", "")),
            str(alert.get("setup", "")),
        )
        with self._lock:
            row_number = self._row_index.get(key)
            if row_number is None:
                return
            try:
                with self.path.open("r", newline="", encoding="utf-8") as fh:
                    rows = list(csv.reader(fh))
            except OSError:
                return
            if not self._index_matches(rows, row_number, key):
                # The journal was rotated (archived) under us - rebuild the
                # index from the file and try once more.  Without this the
                # cached row number could point at a different alert.
                self._row_index.clear()
                self._load_index()
                row_number = self._row_index.get(key)
                if row_number is None or not self._index_matches(rows, row_number, key):
                    return
            header = rows[0]
            row = rows[row_number - 1]
            for name, value in updates.items():
                if name in header:
                    row[header.index(name)] = "" if value is None else str(value)
            rows[row_number - 1] = row
            tmp = self.path.with_suffix(".csv.tmp")
            with tmp.open("w", newline="", encoding="utf-8") as fh:
                csv.writer(fh).writerows(rows)
            self._atomic_replace(tmp, self.path)

    @staticmethod
    def _atomic_replace(tmp: Path, target: Path, attempts: int = 5) -> None:
        """
        Replace the journal with the rewritten copy.

        On Windows a reader that has the file open (the P/L report running next
        to the bot) can make the replace fail with a sharing violation, so
        retry a few times before giving up.
        """
        for attempt in range(attempts):
            try:
                os.replace(tmp, target)
                return
            except PermissionError:
                if attempt == attempts - 1:
                    raise
                time.sleep(0.05 * (attempt + 1))

    def _last_row_number(self) -> int:
        try:
            with self.path.open("r", newline="", encoding="utf-8") as fh:
                return max(1, sum(1 for _ in fh))
        except OSError:
            return 2

    # -------------------------------------------------------------- read
    def count_since(self, ts: float) -> int:
        """
        How many alerts were journalled at or after ``ts``.

        Used to seed the per-window alert counter after a restart: the
        counter lives in memory only, so without this a restart in the
        middle of a busy window would hand out a fresh allowance.
        """
        count = 0
        try:
            with self.path.open("r", newline="", encoding="utf-8") as fh:
                for row in csv.DictReader(fh):
                    try:
                        value = float(row.get("alert_ts") or "")
                    except ValueError:
                        continue
                    if value >= ts:
                        count += 1
        except OSError:
            return 0
        return count

    def recent(self, limit: int = 10) -> List[Dict[str, str]]:
        try:
            with self.path.open("r", newline="", encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
        except OSError:
            return []
        return rows[-limit:][::-1]
