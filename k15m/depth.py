"""
The order book depth (P0-1).

What this module is for
-----------------------
The journal of the bot holds the top of the book and the volume, but not the
size that stood behind a price.  A take profit is therefore booked from the
target price the alert asked for, and nothing in the recorded data can say
afterwards whether one contract could really have been filled at it.

This module captures the depth of the book at the two moments that matter - the
entry of an alert and its take profit - and writes it to its own file.  The
journal keeps its 21 columns: the depth is a *sidecar*, not a new column of
the alert journal, so every reader of the journal keeps working.

What the API answers
--------------------
``GET /markets/{ticker}/orderbook`` answers with ``orderbook_fp``::

    {"orderbook_fp": {"yes_dollars": [["0.1200", "10256.8800"], ...],
                      "no_dollars":  [["0.8800", "4021.0000"], ...]}}

Every level is ``[price, size]`` as fixed point strings.  The price is a dollar
price, the size is a number of **contracts** and not a dollar amount (see
https://docs.kalshi.com/getting_started/orderbook_responses and
https://docs.kalshi.com/api-reference/market/get-market-orderbook).  The sizes
are parsed with :class:`decimal.Decimal` and never with ``float``: a float
would quietly turn a size of 10256.88 into 10256.880000000001 and a price of
0.145 into 0.14499999999999999.

The two sides
-------------
A level of the ``yes`` book is a bid to buy YES, a level of the ``no`` book is a
bid to buy NO.  The ask of one side is the bid of the other::

    a YES ask of P  ==  a NO bid of (100 - P)
    a NO  ask of P  ==  a YES bid of (100 - P)

So the liquidity behind a YES ask lives in the ``no`` book, and the liquidity
behind a NO ask lives in the ``yes`` book.  A long YES position is *exited*
against the YES bid, so the size of the YES bid is what decides whether the
exit was fillable; the entry of a long YES position lifts the NO bid.

Nothing here trades, writes to the alert journal or changes an alert: the
capture is best effort and may be switched off in the configuration.
"""

from __future__ import annotations

import csv
import logging
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

log = logging.getLogger("k15m.depth")

#: Where the depth samples go when the configuration says nothing else.
DEFAULT_DEPTH_CSV = "logs/depth.csv"

#: The two moments that are captured.
EVENT_ENTRY = "entry"
EVENT_EXIT = "exit"

#: The columns of the depth sidecar.  The order is fixed: an older reader of
#: the file keeps working when a column is added at the end.
DEPTH_COLUMNS = (
    "ts_iso",
    "ticker",
    "asset",
    "event",
    "direction",
    "source",
    "yes_bid_cents",
    "yes_bid_size",
    "yes_bid_depth3",
    "yes_ask_cents",
    "yes_ask_size",
    "yes_ask_depth3",
    "no_bid_cents",
    "no_bid_size",
    "no_bid_depth3",
    "no_ask_cents",
    "no_ask_size",
    "no_ask_depth3",
    "yes_levels",
    "no_levels",
    "sampled_ts_iso",
    "sample_delay_s",
)

#: How many levels of a side are summed up into the ``depth3`` columns.
DEPTH_LEVELS = 3

#: The tick of the price.  The markets this bot trades have sub-cent ticks
#: (``tapered_deci_cent``: a 0.1c step below and above the middle of the book),
#: so a price that is rounded to a whole cent can be wrong by half a cent - and
#: half a cent is enough to turn a "fillable" exit into "not fillable".  The
#: prices are therefore kept in cents with two decimals: 45.20c is 45.2c.
_CENT = Decimal("0.01")


def _decimal(value: Any) -> Optional[Decimal]:
    """A fixed point string as a Decimal - ``None`` when it is not a number."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    try:
        text = str(value).strip()
    except Exception:  # noqa: BLE001 - a broken level is skipped, never fatal
        return None
    if not text:
        return None
    try:
        return Decimal(text)
    except (InvalidOperation, ValueError, ArithmeticError):
        return None


def _cents(price: Optional[Decimal]) -> Optional[Decimal]:
    """A dollar price in cents, keeping the sub-cent tick."""
    if price is None:
        return None
    return (price * 100).quantize(_CENT, rounding=ROUND_HALF_UP)


def _levels(raw: Any) -> List[Tuple[Decimal, Decimal]]:
    """
    The levels of one side of the book, cheapest first.

    A level that cannot be read is skipped rather than guessed: a wrong size
    would be worse than no size at all.
    """
    out: List[Tuple[Decimal, Decimal]] = []
    if not isinstance(raw, list):
        return out
    for level in raw:
        if not isinstance(level, (list, tuple)) or len(level) < 2:
            continue
        price = _decimal(level[0])
        size = _decimal(level[1])
        if price is None or size is None:
            continue
        if size <= 0:
            continue
        out.append((price, size))
    out.sort(key=lambda item: item[0])
    return out


def _top_sizes(levels: Sequence[Tuple[Decimal, Decimal]]) -> Optional[Decimal]:
    """The summed size of the best levels of one side."""
    if not levels:
        return None
    best = levels[-DEPTH_LEVELS:]
    total = Decimal("0")
    for _price, size in best:
        total += size
    return total


@dataclass(frozen=True)
class DepthSnapshot:
    """
    One sample of the order book of one market.

    The prices are in cents (with the sub-cent tick of the market), the sizes in
    contracts.
    """

    ticker: str
    ts: float
    yes_bid_cents: Optional[Decimal] = None
    yes_bid_size: Optional[Decimal] = None
    yes_bid_depth3: Optional[Decimal] = None
    yes_ask_cents: Optional[Decimal] = None
    yes_ask_size: Optional[Decimal] = None
    yes_ask_depth3: Optional[Decimal] = None
    no_bid_cents: Optional[Decimal] = None
    no_bid_size: Optional[Decimal] = None
    no_bid_depth3: Optional[Decimal] = None
    no_ask_cents: Optional[Decimal] = None
    no_ask_size: Optional[Decimal] = None
    no_ask_depth3: Optional[Decimal] = None
    yes_levels: int = 0
    no_levels: int = 0
    source: str = "rest_orderbook"
    #: The moment the book was really read.  ``ts`` is the moment of the
    #: event (the alert); the two are not the same, because the lookup is an
    #: HTTP round trip that happens after the event.  ``None`` means "the same
    #: moment as the event".
    sampled_ts: Optional[float] = None

    # ------------------------------------------------------------ the helpers
    def exit_sample(self, direction: str) -> Optional[Dict[str, Any]]:
        """
        What a long position of that direction is sold into.

        A long YES is exited against the YES bid, a long NO against the NO bid.
        """
        if str(direction).strip().upper() == "NO":
            price, size = self.no_bid_cents, self.no_bid_size
        else:
            price, size = self.yes_bid_cents, self.yes_bid_size
        if price is None or size is None:
            return None
        return {"price_cents": price, "size": size}

    def entry_sample(self, direction: str) -> Optional[Dict[str, Any]]:
        """
        What a long position of that direction is bought from.

        A long YES is bought from the YES ask, which is the NO bid.
        """
        if str(direction).strip().upper() == "NO":
            price, size = self.no_ask_cents, self.no_ask_size
        else:
            price, size = self.yes_ask_cents, self.yes_ask_size
        if price is None or size is None:
            return None
        return {"price_cents": price, "size": size}

    # ---------------------------------------------------------------- the row
    def row(
        self,
        event: str = EVENT_ENTRY,
        asset: str = "",
        direction: str = "",
        ts: Optional[float] = None,
    ) -> Dict[str, str]:
        """The sample as a row of the depth sidecar."""
        stamp = self.ts if ts is None else ts
        # The book was read a little after the event happened - the lookup is
        # an HTTP round trip.  Both stamps are stored: the event time (which
        # is what the alert is matched by) and the sampling time (which is
        # what the prices belong to).  A reader that only knows one of them
        # must not confuse the two.
        sampled = self.sampled_ts if self.sampled_ts is not None else stamp
        delay = sampled - stamp

        def _num(value: Any) -> str:
            if value is None:
                return ""
            if isinstance(value, Decimal):
                return format(value.normalize(), "f")
            return str(value)

        def _price(value: Optional[Decimal]) -> str:
            """A price in cents, with the sub-cent tick of the market."""
            if value is None:
                return ""
            return format(value.quantize(_CENT), "f")

        return {
            "ts_iso": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(stamp)),
            "ticker": self.ticker,
            "asset": asset,
            "event": event,
            "direction": direction,
            "source": self.source,
            "yes_bid_cents": _price(self.yes_bid_cents),
            "yes_bid_size": _num(self.yes_bid_size),
            "yes_bid_depth3": _num(self.yes_bid_depth3),
            "yes_ask_cents": _price(self.yes_ask_cents),
            "yes_ask_size": _num(self.yes_ask_size),
            "yes_ask_depth3": _num(self.yes_ask_depth3),
            "no_bid_cents": _price(self.no_bid_cents),
            "no_bid_size": _num(self.no_bid_size),
            "no_bid_depth3": _num(self.no_bid_depth3),
            "no_ask_cents": _price(self.no_ask_cents),
            "no_ask_size": _num(self.no_ask_size),
            "no_ask_depth3": _num(self.no_ask_depth3),
            "yes_levels": str(self.yes_levels),
            "no_levels": str(self.no_levels),
            "sampled_ts_iso": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(sampled)),
            "sample_delay_s": f"{delay:.3f}",
        }


def parse_orderbook(
    payload: Any,
    ticker: str = "",
    ts: Optional[float] = None,
    sampled_ts: Optional[float] = None,
) -> Optional[DepthSnapshot]:
    """
    The depth of one market out of an order book payload.

    ``ts`` is the moment of the *event* (the alert), ``sampled_ts`` the moment
    the book was really read - the two are a HTTP round trip apart, and the
    prices belong to the second one.

    ``None`` when the payload holds no book at all - an empty answer, a 429 or
    a body that is not an order book.
    """
    if not isinstance(payload, dict) or not payload:
        return None

    yes_raw: Any = None
    no_raw: Any = None
    book = payload.get("orderbook_fp")
    if isinstance(book, dict):
        yes_raw = book.get("yes_dollars")
        no_raw = book.get("no_dollars")
    if yes_raw is None and no_raw is None:
        # The older shape of the answer, kept so a payload from a cached or an
        # older endpoint still reads.
        legacy = payload.get("orderbook")
        if isinstance(legacy, dict):
            yes_raw = legacy.get("yes")
            no_raw = legacy.get("no")

    yes = _levels(yes_raw)
    no = _levels(no_raw)
    if not yes and not no:
        return None

    yes_bid_price, yes_bid_size = yes[-1] if yes else (None, None)
    no_bid_price, no_bid_size = no[-1] if no else (None, None)

    yes_bid_cents = _cents(yes_bid_price)
    no_bid_cents = _cents(no_bid_price)
    # The ask of one side is the bid of the other.
    hundred = Decimal("100")
    yes_ask_cents = None if no_bid_cents is None else max(Decimal("0"), hundred - no_bid_cents)
    no_ask_cents = None if yes_bid_cents is None else max(Decimal("0"), hundred - yes_bid_cents)

    return DepthSnapshot(
        ticker=str(ticker or ""),
        ts=float(ts if ts is not None else time.time()),
        yes_bid_cents=yes_bid_cents,
        yes_bid_size=yes_bid_size,
        yes_bid_depth3=_top_sizes(yes),
        yes_ask_cents=yes_ask_cents,
        yes_ask_size=no_bid_size,
        yes_ask_depth3=_top_sizes(no),
        no_bid_cents=no_bid_cents,
        no_bid_size=no_bid_size,
        no_bid_depth3=_top_sizes(no),
        no_ask_cents=no_ask_cents,
        no_ask_size=yes_bid_size,
        no_ask_depth3=_top_sizes(yes),
        yes_levels=len(yes),
        no_levels=len(no),
        sampled_ts=None if sampled_ts is None else float(sampled_ts),
    )


# ------------------------------------------------------------------- the writer

class DepthRecorder:
    """
    Writes the depth samples into their own file.

    The recorder never raises: a depth sample that cannot be written is a lost
    measurement, not a reason to interrupt the bot.
    """

    def __init__(self, path: str | Path = DEFAULT_DEPTH_CSV, enabled: bool = True) -> None:
        self.path = Path(path)
        self.enabled = bool(enabled)
        self.rows_written = 0
        self.errors = 0

    def _header_is_current(self) -> bool:
        """
        Does the file on disk still carry the columns of this build?

        A file that was written by an older build has a shorter header.  Rows
        appended to it would be read as if they were in the current columns -
        every value after the missing ones would be shifted into the wrong
        column.  A wrong number that looks right is worse than no number, so
        the recorder refuses to write into such a file.
        """
        try:
            if not self.path.exists() or self.path.stat().st_size == 0:
                return True
            with self.path.open("r", newline="", encoding="utf-8") as fh:
                header = fh.readline().strip()
        except OSError as exc:
            log.warning("could not read the header of %s: %s", self.path, exc)
            return True
        expected = ",".join(DEPTH_COLUMNS)
        if header == expected:
            return True
        self.errors += 1
        log.error(
            "the depth file %s has the columns of an older build (%d instead of %d) - "
            "nothing is written into it, otherwise the rows would be read in the "
            "wrong columns. Move the file aside (or delete it) to start a new one.",
            self.path,
            len(header.split(",")),
            len(DEPTH_COLUMNS),
        )
        return False

    def record(
        self,
        snapshot: Optional[DepthSnapshot],
        event: str = EVENT_ENTRY,
        asset: str = "",
        direction: str = "",
    ) -> bool:
        """Write one sample.  Returns whether it was written."""
        if not self.enabled or snapshot is None:
            return False
        row = snapshot.row(event=event, asset=asset, direction=direction)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            new_file = not self.path.exists() or self.path.stat().st_size == 0
            if not new_file and not self._header_is_current():
                return False
            with self.path.open("a", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=list(DEPTH_COLUMNS))
                if new_file:
                    writer.writeheader()
                writer.writerow(row)
        except OSError as exc:
            self.errors += 1
            log.warning("could not write the depth sample: %s", exc)
            return False
        self.rows_written += 1
        return True


# ------------------------------------------------------------------ the reader

def load_depth(path: str | Path) -> List[Dict[str, str]]:
    """The depth samples of a file (empty when the file does not exist)."""
    target = Path(path)
    if not target.exists():
        return []
    try:
        with target.open("r", newline="", encoding="utf-8") as fh:
            return [dict(row) for row in csv.DictReader(fh)]
    except OSError as exc:
        log.warning("could not read the depth file %s: %s", target, exc)
        return []


def row_ts(row: Optional[Dict[str, str]]) -> Optional[float]:
    """The time of a stored sample (``None`` when it cannot be read)."""
    if not row:
        return None
    text = str(row.get("ts_iso", "") or "").strip()
    if not text:
        return None
    try:
        return time.mktime(time.strptime(text[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return None


#: The capture of an entry is taken *after* the alert was written to the
#: journal, so the sample of an alert is a little later than the alert itself.
#: This is how much later it may be and still belong to that alert.  The
#: window is short on purpose: a missing capture of one alert must not borrow
#: the sample of the next alert of the same ticker.
ENTRY_MATCH_WINDOW_S = 60.0

#: The take profit of a position is booked later - the position lives until the
#: contract expires.  This is how long after the entry the exit sample may be
#: and still belong to that position.  The journal knows how long the position
#: lived (``minutes_left``), and that is the bound that is used when it is
#: there; this is the fallback for a row that does not say.
EXIT_MATCH_WINDOW_S = 7200.0


class DepthIndex:
    """
    The depth samples of the sidecar, indexed by ticker.

    It answers two questions: what did the book look like when the alert
    fired, and what did it look like when the take profit was booked.
    """

    def __init__(self, rows: Sequence[Dict[str, str]]) -> None:
        self.rows = list(rows)
        self._by_ticker: Dict[str, List[Dict[str, str]]] = {}
        for row in self.rows:
            ticker = str(row.get("ticker", "") or "").strip().upper()
            if not ticker:
                continue
            self._by_ticker.setdefault(ticker, []).append(row)

    @classmethod
    def from_file(cls, path: str | Path) -> "DepthIndex":
        return cls(load_depth(path))

    def _candidates(self, ticker: str, event: str) -> List[Dict[str, str]]:
        rows = self._by_ticker.get(str(ticker or "").strip().upper(), [])
        return [row for row in rows if str(row.get("event", "") or "").strip().lower() == event]

    def entry_for(self, ticker: str, ts: Optional[float]) -> Optional[Dict[str, str]]:
        """
        The entry sample of the alert that fired at ``ts``.

        The capture is taken *after* the alert was written to the journal, so
        the sample of an alert is a little later than the alert itself: the
        first sample at or after the alert is the one that belongs to it.
        When there is none - the capture was off or failed - the answer is
        ``None``: a sample of an earlier alert of the same ticker would be a
        different book.
        """
        return self._pick(
            self._candidates(ticker, EVENT_ENTRY),
            ts,
            window=ENTRY_MATCH_WINDOW_S,
        )

    def exit_for(
        self,
        ticker: str,
        ts: Optional[float],
        after: Optional[float] = None,
        until: Optional[float] = None,
    ) -> Optional[Dict[str, str]]:
        """
        The exit sample of the position of that alert.

        The journal does not record when a take profit was booked, so the
        sample is looked up from the time of the *entry* sample of the same
        alert (``after``): the exit sample of a position is the first exit
        sample of that ticker at or after the entry.  Without the anchor the
        closest exit sample of the ticker would be used, which pairs the wrong
        exit with the wrong alert when a ticker is alerted more than once.

        ``until`` is the moment the position could not have outlived (the
        expiry of the contract, from ``minutes_left``).  It keeps the search
        inside the life of the position: the exit of a *later* alert of the
        same ticker is then not a candidate for this one.
        """
        anchor = after if after is not None else ts
        window = EXIT_MATCH_WINDOW_S
        if anchor is not None and until is not None and until > anchor:
            window = min(window, until - anchor)
        return self._pick(
            self._candidates(ticker, EVENT_EXIT),
            anchor,
            window=window,
        )

    @staticmethod
    def _sorted(rows: Sequence[Dict[str, str]]) -> List[Dict[str, str]]:
        """The samples of one kind, oldest first."""

        def _key(row: Dict[str, str]) -> Tuple[int, float]:
            value = row_ts(row)
            return (0, value) if value is not None else (1, 0.0)

        return sorted(rows, key=_key)

    @staticmethod
    def _pick(
        rows: Sequence[Dict[str, str]],
        ts: Optional[float],
        window: float = ENTRY_MATCH_WINDOW_S,
    ) -> Optional[Dict[str, str]]:
        """
        The sample that belongs to the moment ``ts``.

        The sample of an alert is taken *after* the alert, so the sample that
        belongs to the moment is the first one at or after it - inside the
        window.  When there is none, ``None`` is returned: a sample of an
        earlier alert of the same ticker would be a different book, and
        calling it the book of this alert would be a wrong answer that looks
        right.
        """
        ordered = DepthIndex._sorted(rows)
        if not ordered:
            return None
        if ts is None:
            return ordered[0]
        after = [
            row
            for row in ordered
            if (value := row_ts(row)) is not None and ts <= value <= ts + window
        ]
        return after[0] if after else None


def row_sample(
    row: Optional[Dict[str, str]],
    direction: str,
    kind: str = "exit",
) -> Optional[Dict[str, Any]]:
    """
    The depth of one side of a stored sample, as a fill sample.

    ``kind="exit"`` is the bid the position would be sold into, ``kind="entry"``
    the ask it would be bought from.
    """
    if not row:
        return None
    side = str(direction or "").strip().upper()
    if side == "NO":
        bid_cents, bid_size = row.get("no_bid_cents"), row.get("no_bid_size")
        ask_cents, ask_size = row.get("no_ask_cents"), row.get("no_ask_size")
    else:
        bid_cents, bid_size = row.get("yes_bid_cents"), row.get("yes_bid_size")
        ask_cents, ask_size = row.get("yes_ask_cents"), row.get("yes_ask_size")
    if kind == "entry":
        price, size = ask_cents, ask_size
    else:
        price, size = bid_cents, bid_size
    if price is None or price == "":
        return None
    price_value = _decimal(price)
    if price_value is None:
        return None
    size_value = _decimal(size)
    if size_value is None:
        size_value = Decimal("0")
    return {"price_cents": price_value, "size": size_value}
