"""
The official Kalshi fee model, applied to the alert journal.

Why this module exists
----------------------
The paper P/L in the journal is gross: one contract per alert, no fees, no
slippage.  Kalshi charges a quadratic fee on every matched trade, and that
fee is not small compared to the profit the setups make (a 12c take profit on
a 14c entry is 86% of the stake, and the fee on that trade is about 1c per
leg).  Measuring a strategy without the fee is measuring a different
strategy, so the fee has to be part of the measurement.

What the official sources say
------------------------------
* The general fee schedule (Kalshi PDF, "Last updated and effective: July 7,
  2026", page 2)::

      fees = round up(M x 0.07 x C x P x (1-P))        # taker
      fees = round up(M x 0.0175 x C x P x (1-P))      # maker

  with ``P`` the contract price in dollars, ``C`` the number of contracts and
  ``M`` the multiplier of the series (1 for the taker fee, 0 for the maker
  fee - the maker multiplier is 0 unless the series is listed in the
  "Non-Standard Fees" table, and the ``KX*15M`` series are not in it).

  "round up = rounds up such that the fee + positionCost is rounded to a
  centicent".

* The rounding mechanics (docs.kalshi.com, "Fee Rounding")::

      trade_fee     = ceil_6dp(model_fee)
      aligned_change = floor_precision(revenue - trade_fee)
      rounding_fee  = (revenue - trade_fee) - aligned_change

  with the *user's* balance precision: ``$0.0001`` for a direct member and
  ``$0.01`` for a non-direct member (FCM cleared).  ``revenue`` is signed:
  negative for the buyer.  The balance change is always on the user's grid.

  For a single fill this is exactly "the fee is rounded up to the user's
  balance grid":

  * a buy costs ``ceil_grid(cost + model_fee)`` in total, so the fee is
    ``ceil_grid(cost + model_fee) - cost``;
  * a sell pays out ``floor_grid(revenue - model_fee)``, so the fee is
    ``revenue - floor_grid(revenue - model_fee)``.

  When the price sits on the user's grid (a whole cent on a cent account, a
  whole cent on a centicent account) both collapse to
  ``ceil_grid(model_fee)`` - which is the fee shown in the official table on
  pages 4 and 5 of the PDF.

Everything here is computed with :class:`decimal.Decimal`.  Binary floating
point is not usable for this: the fee has to land on the centicent grid, and a
float can put a leg on the wrong side of a grid boundary.  Measured over the
143 legs of the baseline sample, a naive float implementation overstates the
total fee by 0.07c when it rounds each leg up to the centicent grid and by
4.69c when it rounds each leg to a whole cent.  Those are small numbers, but
the fee-corrected baseline sits at -4.31c, so a few cents decide whether a
sample reads as break-even or as a loss.

What the module does *not* do
-----------------------------
It does not model slippage, and it does not model the fill itself: whether a
take profit would really have been filled at the target price is a question
about the order book, not about the fee schedule (see
:mod:`k15m.provenance`).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import Any, Dict, Iterable, List, Optional, Sequence

#: The taker rate of the general fee schedule (official PDF, page 2).
TAKER_RATE = Decimal("0.07")

#: The maker rate of the general fee schedule (official PDF, page 2).
MAKER_RATE = Decimal("0.0175")

#: Balance precision of a direct member (docs.kalshi.com, "Fee Rounding").
PRECISION_DIRECT = Decimal("0.0001")

#: Balance precision of a non-direct member (FCM cleared).
PRECISION_NON_DIRECT = Decimal("0.01")

#: The two sides of a trade.
TAKER = "taker"
MAKER = "maker"

#: The direction of a trade: the bot buys the contract and sells it again.
BUY = "buy"
SELL = "sell"

#: The multiplier of the general schedule: 1 for the taker fee, 0 for the
#: maker fee.  The ``KX*15M`` series are not in the "Non-Standard Fees"
#: table, so the general default applies to them.
MULTIPLIER = {TAKER: Decimal(1), MAKER: Decimal(0)}

#: The rate that belongs to a side.
RATE = {TAKER: TAKER_RATE, MAKER: MAKER_RATE}

_CENTS = Decimal(100)


def _dec(value: Any) -> Optional[Decimal]:
    """Parse a number into a Decimal; None when it is empty or broken."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return Decimal(text)
    except Exception:  # noqa: BLE001 - a broken cell is simply "no number"
        return None


def ceil_grid(value: Decimal, grid: Decimal) -> Decimal:
    """Round ``value`` up onto the ``grid`` (the user's balance precision)."""
    return value.quantize(grid, rounding=ROUND_CEILING)


def floor_grid(value: Decimal, grid: Decimal) -> Decimal:
    """Round ``value`` down onto the ``grid`` (the user's balance precision)."""
    return value.quantize(grid, rounding=ROUND_FLOOR)


def model_fee_dollars(
    price_cents: Any,
    contracts: int = 1,
    role: str = TAKER,
) -> Decimal:
    """
    The fee model of the official schedule, in dollars.

    ``fees = M x rate x C x P x (1-P)`` - the expected earnings of the
    contract (``P`` times ``1-P``) times the rate, times the multiplier of
    the series and times the number of contracts.
    """
    price = _dec(price_cents)
    if price is None:
        return Decimal(0)
    if role not in RATE:
        raise ValueError(f"unknown role: {role!r}")
    p = price / _CENTS
    return MULTIPLIER[role] * RATE[role] * Decimal(contracts) * p * (Decimal(1) - p)


@dataclass(frozen=True)
class FeeModel:
    """
    One way of paying for the trades.

    * ``precision`` - the balance grid of the account (direct member
      ``$0.0001``, non-direct member ``$0.01``).
    * ``entry_role`` / ``exit_role`` - ``taker`` or ``maker``.  The take
      profit exit can be a maker order (a resting sell at the target), which
      on the ``KX*15M`` series carries no fee at all (maker multiplier 0).
    * ``contracts`` - how many contracts per alert.  The bot's paper model
      is one contract per alert.
    """

    name: str
    precision: Decimal = PRECISION_DIRECT
    entry_role: str = TAKER
    exit_role: str = TAKER
    contracts: int = 1
    description: str = ""

    @property
    def label(self) -> str:
        return self.name

    def __str__(self) -> str:  # pragma: no cover - cosmetic
        return self.name


#: The account of a direct member (the common case: an individual account
#: opened on the Kalshi app or website).
DIRECT_MEMBER = FeeModel(
    name="direct member",
    precision=PRECISION_DIRECT,
    description=(
        "balance precision $0.0001 - a direct member of the exchange"
    ),
)

#: The account of a non-direct member (cleared through an FCM).
NON_DIRECT_MEMBER = FeeModel(
    name="non-direct member",
    precision=PRECISION_NON_DIRECT,
    description=(
        "balance precision $0.01 - a non-direct member (FCM cleared).  "
        "This is the fee column of the official price table."
    ),
)

#: Direct member, but the take profit exit rests on the book (maker).
DIRECT_MEMBER_MAKER_EXIT = FeeModel(
    name="direct member, maker exit",
    precision=PRECISION_DIRECT,
    entry_role=TAKER,
    exit_role=MAKER,
    description=(
        "balance precision $0.0001, the take profit exit is a resting "
        "order (maker multiplier 0 on the KX*15M series, so the exit leg "
        "is free)"
    ),
)

#: Non-direct member, but the take profit exit rests on the book (maker).
NON_DIRECT_MEMBER_MAKER_EXIT = FeeModel(
    name="non-direct member, maker exit",
    precision=PRECISION_NON_DIRECT,
    entry_role=TAKER,
    exit_role=MAKER,
    description=(
        "balance precision $0.01, the take profit exit is a resting order "
        "(free on the KX*15M series)"
    ),
)

#: The models a report can show side by side.
MODELS: Dict[str, FeeModel] = {
    "direct": DIRECT_MEMBER,
    "non_direct": NON_DIRECT_MEMBER,
    "direct_maker_exit": DIRECT_MEMBER_MAKER_EXIT,
    "non_direct_maker_exit": NON_DIRECT_MEMBER_MAKER_EXIT,
}


@dataclass(frozen=True)
class Leg:
    """One matched trade of an alert."""

    kind: str  # "entry" or "exit"
    role: str  # "taker" or "maker"
    price_cents: Decimal
    fee_cents: Decimal
    side: str = BUY  # "buy" or "sell"

    @property
    def price(self) -> Decimal:
        return self.price_cents


def leg_fee_cents(
    price_cents: Any,
    model: FeeModel,
    role: str = TAKER,
    contracts: Optional[int] = None,
    side: str = BUY,
) -> Decimal:
    """
    The fee of one matched trade, in cents.

    The mechanic is the one of the official rounding documentation: the
    balance change is put on the user's grid and the fee is what is left of
    it.

    * a buy (the entry) costs ``ceil_grid(cost + model_fee)`` in total;
    * a sell (the exit) pays out ``floor_grid(revenue - model_fee)``, so the
      fee is the difference.

    Both are the same as "the model fee rounded up to the user's grid" when
    the price sits on that grid.

    ``side`` is the direction of the trade and ``role`` is who takes the
    liquidity; they are independent.  The bot buys the entry and sells the
    exit, so the exit leg is a *sell* whether it is a taker (it lifts the
    offer) or a maker (it rests on the book).  Only the role decides whether
    the series carries a fee at all.
    """
    price = _dec(price_cents)
    if price is None:
        return Decimal(0)
    if side not in (BUY, SELL):
        raise ValueError(f"unknown side: {side!r}")
    count = contracts if contracts is not None else model.contracts
    fee = model_fee_dollars(price, contracts=count, role=role)
    amount = (price / _CENTS) * Decimal(count)
    if role == MAKER and MULTIPLIER[role] == 0:
        # A maker order on a series with multiplier 0 is free.
        return Decimal(0)
    if side == SELL:
        # The proceeds are floored onto the balance grid, the fee is the rest.
        fee = amount - floor_grid(amount - fee, model.precision)
    else:
        # The debit is the cost plus the fee, put on the balance grid.
        fee = ceil_grid(amount + fee, model.precision) - amount
    return fee * _CENTS


def tp_exit_price_cents(row: Dict[str, str], source: str = "target") -> Optional[Decimal]:
    """
    The price the take profit exit is modelled at.

    * ``target`` - the take profit price the alert asked for.  This is the
      paper assumption of the journal and the optimistic bound: the exit is
      booked at exactly the target.
    * ``observed`` - the ask the bot actually saw when the target was hit
      (``odds_at_tp``).  This is the price a taker would have paid, so it
      is the realistic bound.
    """
    if source == "observed":
        value = _dec(row.get("odds_at_tp"))
        if value is not None:
            return value
        return None
    return _dec(row.get("tp_target_cents"))


def legs_of(row: Dict[str, str], model: FeeModel, source: str = "target") -> List[Leg]:
    """
    The matched trades of one alert.

    * every alert has an entry leg (the bot buys the contract at the ask);
    * a take profit exit adds an exit leg at the modelled exit price;
    * a win or a loss has no exit leg: the position is held to the expiry
      and there is no settlement fee (official PDF, page 3).
    """
    legs: List[Leg] = []
    entry = _dec(row.get("entry_ask_cents"))
    if entry is None:
        return legs
    legs.append(
        Leg(
            kind="entry",
            role=model.entry_role,
            price_cents=entry,
            fee_cents=leg_fee_cents(entry, model, model.entry_role, side=BUY),
            side=BUY,
        )
    )
    outcome = str(row.get("outcome", "") or "").strip().lower()
    if outcome == "tp":
        exit_price = tp_exit_price_cents(row, source=source)
        if exit_price is not None:
            legs.append(
                Leg(
                    kind="exit",
                    role=model.exit_role,
                    price_cents=exit_price,
                    fee_cents=leg_fee_cents(
                        exit_price, model, model.exit_role, side=SELL),
                    side=SELL,
                )
            )
    return legs


def row_fees(
    row: Dict[str, str],
    model: FeeModel,
    source: str = "target",
) -> Dict[str, Any]:
    """The fees of one alert: entry leg, exit leg and total, in cents."""
    legs = legs_of(row, model, source=source)
    entry_fee = sum((leg.fee_cents for leg in legs if leg.kind == "entry"), Decimal(0))
    exit_fee = sum((leg.fee_cents for leg in legs if leg.kind == "exit"), Decimal(0))
    return {
        "entry_fee_cents": entry_fee,
        "exit_fee_cents": exit_fee,
        "total_fee_cents": entry_fee + exit_fee,
        "legs": legs,
    }


def row_net_pnl_cents(
    row: Dict[str, str],
    model: FeeModel,
    pnl_cents: Any = None,
    source: str = "target",
) -> Optional[Decimal]:
    """
    The P/L of one alert after the fees.

    ``pnl_cents`` overrides the booked P/L - the reconciliation passes the
    *official* corrected P/L here, so that a wrong verdict does not hide
    inside the fee arithmetic.
    """
    booked = _dec(pnl_cents if pnl_cents is not None else row.get("pnl_cents"))
    if booked is None:
        return None
    fees = row_fees(row, model, source=source)
    return booked - fees["total_fee_cents"]


def summarize(
    rows: Sequence[Dict[str, str]],
    model: FeeModel,
    source: str = "target",
    pnl_of: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    The fee-aware measurement of a set of journal rows.

    ``pnl_of`` is an optional callable that returns the P/L of a row (used
    by the reconciliation to hand in the official corrected P/L).
    """
    turnover = Decimal(0)
    booked = Decimal(0)
    fees = Decimal(0)
    entry_fees = Decimal(0)
    exit_fees = Decimal(0)
    legs = 0
    closed = 0
    for row in rows:
        price = _dec(row.get("entry_ask_cents"))
        if price is not None:
            turnover += price
        value = _dec(pnl_of(row)) if pnl_of is not None else _dec(row.get("pnl_cents"))
        if value is not None:
            booked += value
            closed += 1
        breakdown = row_fees(row, model, source=source)
        entry_fees += breakdown["entry_fee_cents"]
        exit_fees += breakdown["exit_fee_cents"]
        fees += breakdown["total_fee_cents"]
        legs += len(breakdown["legs"])
    net = booked - fees
    return {
        "model": model.name,
        "alerts": len(rows),
        "closed": closed,
        "legs": legs,
        "turnover_cents": turnover,
        "booked_pnl_cents": booked,
        "entry_fee_cents": entry_fees,
        "exit_fee_cents": exit_fees,
        "fee_cents": fees,
        "net_pnl_cents": net,
        "roi_on_turnover": (net / turnover) if turnover else None,
        "breakeven_win_rate": None,
    }


def format_cents(value: Any) -> str:
    """A cent amount with two decimals - the fee numbers need them."""
    number = _dec(value)
    if number is None:
        return "-"
    return f"{number:.2f}c"


def format_pct(value: Optional[float]) -> str:
    return "-" if value is None else f"{value * 100:.1f}%"


def describe_models(models: Iterable[FeeModel]) -> List[str]:
    """The models and what they mean - printed next to a fee-aware table."""
    lines: List[str] = []
    for model in models:
        lines.append(f"  {model.name}: {model.description}")
    return lines
