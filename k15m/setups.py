"""
The three alert setups.

Each setup is a pure function of a `SetupContext`, so it can be unit tested
and replayed against recorded data without any network access.

Setup A -- Dip Reversal      price below target + YES ask cheap + bounce
Setup B -- Momentum Scalp     fast underlying move, odds lagging behind
Setup C -- Overreaction Fade  price overshoots the target, fade the expensive side
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional

from .indicators import PriceSeries

# A Kalshi binary pays at most 100 cents, so no take profit can ever be
# filled above that.  Alerts must never quote an unreachable target.
MAX_PAYOUT_CENTS = 100


@dataclass
class OddsHistory:
    """Rolling history of the YES ask so we can measure how fast odds move."""

    window_s: float = 300.0
    _points: Deque = field(default_factory=deque)

    def add(self, ts: float, yes_ask: Optional[int]) -> None:
        if yes_ask is None:
            return
        self._points.append((ts, int(yes_ask)))
        cutoff = ts - self.window_s
        while self._points and self._points[0][0] < cutoff:
            self._points.popleft()

    def ask_at(self, ts: float) -> Optional[int]:
        """Most recent YES ask recorded at or before `ts`."""
        found = None
        for point_ts, ask in self._points:
            if point_ts <= ts:
                found = ask
            else:
                break
        return found

    def move_cents(self, ts: float, now: float) -> Optional[int]:
        """How many cents the YES ask moved between `ts` and now."""
        then = self.ask_at(ts)
        if then is None:
            return None
        latest = self._points[-1][1] if self._points else None
        if latest is None:
            return None
        return abs(latest - then)


@dataclass
class SetupContext:
    """Everything a setup needs to decide whether to fire."""

    asset: str
    now: float
    contract: Any                 # kalshi.Contract
    price: Optional[float]        # underlying price (Pyth)
    series: PriceSeries           # underlying price history
    ask_yes: Optional[int]        # best ask for YES, cents
    ask_no: Optional[int]         # best ask for NO, cents
    minutes_left: Optional[float]
    odds: OddsHistory
    settings: Dict[str, Any]      # effective settings for this setup
    setup: str = ""
    # Why the setup did not fire ("YES ask 43c > 15c").  Written by the
    # evaluators, read by the engine - so the log can explain itself
    # instead of the bot just staying silent.
    last_reason: str = ""

    # ------------------------------------------------------------ helpers
    @property
    def target(self) -> Optional[float]:
        return getattr(self.contract, "target_price", None)

    def _minutes_in_range(self, low: Optional[float], high: Optional[float]) -> bool:
        if self.minutes_left is None:
            return False
        if low is not None and self.minutes_left < low:
            return False
        if high is not None and self.minutes_left > high:
            return False
        return True

    def bounce(self, window_s: float, min_from_low: bool) -> Optional[float]:
        """
        Percent bounce measured over the last `window_s` seconds.

        With min_from_low the rebound is measured off the low of the window
        (a dip that is bouncing back), otherwise it is the net move.
        """
        current = self.price
        if current is None:
            return None
        if min_from_low:
            low = self.series.min_since(self.now - window_s, self.now)
            if low is None or low <= 0:
                return None
            return (current - low) / low * 100.0
        return self.series.pct_change(window_s, self.now)


@dataclass
class Candidate:
    """A setup that wants to fire."""

    asset: str
    setup: str
    direction: str            # "YES" or "NO"
    entry_ask: int            # current ask for the traded side, cents
    max_entry: int            # maximum price we are willing to pay, cents
    take_profit_cents: int    # target profit in cents (0 => hold to expiry)
    target_price: Optional[float]
    price_at_alert: Optional[float]
    minutes_left: Optional[float]
    reasons: List[str] = field(default_factory=list)
    numbers: Dict[str, Any] = field(default_factory=dict)

    @property
    def tp_target(self) -> Optional[int]:
        if not self.take_profit_cents:
            return None
        return self.entry_ask + self.take_profit_cents


# --------------------------------------------------------------- direction
def allowed_directions(settings: Dict[str, Any]) -> Optional[set]:
    """
    The trade directions a setup may use, or None when both are allowed.

    The setups derive their direction from the market itself (the fade buys
    the cheap side, the scalp follows the move), so there was no way to
    switch one side off from config.yaml.  A setup block may now carry

        directions: ["NO"]

    to trade that side only; an empty list trades neither side.  The key is
    optional -- without it the behaviour is unchanged.
    """
    raw = settings.get("directions")
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = [raw]
    out = {str(item).strip().upper() for item in raw}
    out.discard("")
    return out


def direction_allowed(settings: Dict[str, Any], direction: str) -> bool:
    """True when the setup may trade this side."""
    allowed = allowed_directions(settings)
    return True if allowed is None else direction.upper() in allowed


# --------------------------------------------------------------- Setup A
def evaluate_dip(ctx: SetupContext) -> Optional[Candidate]:
    """
    Dip reversal: price below target, YES ask cheap, price bouncing back.

    This setup is held to expiry by default, so it only pays when the
    settlement price is back at (or above) the target.  A small bounce
    on a deep hole is not a recovery, which is why three extra guards
    exist:

      * ``min_entry_cents``       - a 2c contract is a lottery ticket, not
                                    a dip; refuse to alert on those.
      * ``max_gap_pct``           - only shallow dips qualify: the price
                                    may not be too far away from the target.
      * ``min_bounce_vs_gap_ratio`` - the bounce has to cover a share of
                                    the hole the price must climb out of,
                                    otherwise the setup fires on noise.

    All three default to 0 (= "no limit"), so a config that does not set
    them keeps the old behaviour.

    ``take_profit_cents`` is optional and defaults to 0 (= hold to
    expiry).  When it is set, the dip becomes a scalp on the bounce:
    the contract spikes for a moment and then collapses back towards
    zero, so the profit has to be taken while the spike is still there.
    See ``scripts/tune_dip_tp.py`` for how the default was derived.
    """
    s = ctx.settings
    max_entry = int(s.get("max_entry_cents", 15))
    min_entry = int(s.get("min_entry_cents", 0) or 0)
    min_left = float(s.get("min_minutes_left", 4))
    max_left = float(s.get("max_minutes_left", 8))
    bounce_pct = float(s.get("bounce_pct", 0.1))
    bounce_window = float(s.get("bounce_window_s", 60))
    min_from_low = bool(s.get("min_bounce_from_low", True))
    require_below = bool(s.get("require_price_below_target", True))
    max_gap_pct = float(s.get("max_gap_pct", 0) or 0)
    min_ratio = float(s.get("min_bounce_vs_gap_ratio", 0) or 0)
    tp_cents = int(s.get("take_profit_cents", 0) or 0)

    if ctx.ask_yes is None or ctx.price is None or ctx.target is None:
        ctx.last_reason = "no price/ask/target yet"
        return None
    if not ctx._minutes_in_range(min_left, max_left):
        ctx.last_reason = f"{ctx.minutes_left:.1f} min left (need {min_left}-{max_left})"
        return None
    if ctx.ask_yes > max_entry:
        ctx.last_reason = f"YES ask {ctx.ask_yes}c > {max_entry}c"
        return None
    if min_entry and ctx.ask_yes < min_entry:
        ctx.last_reason = f"YES ask {ctx.ask_yes}c < {min_entry}c (too cheap to enter)"
        return None
    # A binary pays at most 100c, so a take profit that needs a price
    # above the payout cap can never be filled.  Fall back to holding to
    # expiry instead of quoting a dead target.
    if tp_cents and int(ctx.ask_yes) + tp_cents >= MAX_PAYOUT_CENTS:
        tp_cents = 0
    if require_below and not (ctx.price < ctx.target):
        ctx.last_reason = f"price {ctx.price:.2f} not below target {ctx.target:.2f}"
        return None

    # Distance to the target.  "gap" is the hole the price has to climb
    # back out of (0 when it is already above the target).  The gap guard
    # only looks at that hole: a config that allows a dip above the
    # target must not be rejected for being far away from it.
    gap_pct = max(0.0, (ctx.target - ctx.price) / ctx.target * 100.0)
    if max_gap_pct and gap_pct > max_gap_pct:
        ctx.last_reason = (
            f"price is {gap_pct:.3f}% below target {ctx.target:.3f} "
            f"(max {max_gap_pct}%)"
        )
        return None

    bounce = ctx.bounce(bounce_window, min_from_low)
    if bounce is None:
        ctx.last_reason = "not enough price history for the bounce window"
        return None
    # A bounce must be an actual upward move, not a continued slide.
    net = ctx.series.pct_change(bounce_window, ctx.now)
    if net is None or net <= 0:
        ctx.last_reason = f"still sliding (net {net if net is None else round(net, 3)}% over {bounce_window:.0f}s)"
        return None
    # The bounce has to be big enough on its own AND big enough relative
    # to the hole the price still has to close.
    required = bounce_pct
    if min_ratio and gap_pct > 0:
        required = max(required, gap_pct * min_ratio)
    if bounce < required:
        extra = ""
        if min_ratio and gap_pct > 0:
            extra = f" (need {bounce_pct:.2f}% or {min_ratio:.0%} of the {gap_pct:.3f}% gap)"
        ctx.last_reason = f"bounce {bounce:.3f}% < {required:.3f}%{extra}"
        return None

    reasons = [
        f"price {ctx.price:.3f} below target {ctx.target:.3f}",
        f"YES ask {ctx.ask_yes}c <= {max_entry}c",
        f"bounce {bounce:.3f}% over {bounce_window:.0f}s",
        f"{ctx.minutes_left:.1f} min left",
    ]
    if gap_pct > 0:
        coverage = bounce / gap_pct * 100.0 if gap_pct else 0.0
        reasons.insert(1, f"gap to target {gap_pct:.3f}%, bounce covers {coverage:.0f}% of it")
    if tp_cents:
        reasons.append(f"take profit at {int(ctx.ask_yes) + tp_cents}c")

    return Candidate(
        asset=ctx.asset,
        setup="dip",
        direction="YES",
        entry_ask=int(ctx.ask_yes),
        max_entry=max_entry,
        take_profit_cents=tp_cents,
        target_price=ctx.target,
        price_at_alert=ctx.price,
        minutes_left=ctx.minutes_left,
        reasons=reasons,
        numbers={
            "bounce_pct": bounce,
            "net_pct": net,
            "gap_pct": gap_pct,
            "required_bounce_pct": required,
        },
    )


# --------------------------------------------------------------- Setup B
def evaluate_momentum(ctx: SetupContext) -> Optional[Candidate]:
    """Momentum scalp: underlying moved, odds have not caught up yet."""
    s = ctx.settings
    move_pct = float(s.get("move_pct", 0.15))
    window_s = float(s.get("window_s", 45))
    max_odds_move = int(s.get("max_odds_move_cents", 3))
    min_left = float(s.get("min_minutes_left", 5))
    max_left = float(s.get("max_minutes_left", 12))
    tp_cents = int(s.get("take_profit_cents", 12))
    min_ask = int(s.get("min_ask_cents", 3))

    if ctx.price is None:
        ctx.last_reason = "no underlying price yet"
        return None
    if not ctx._minutes_in_range(min_left, max_left):
        ctx.last_reason = f"{ctx.minutes_left:.1f} min left (need {min_left}-{max_left})"
        return None

    move = ctx.series.pct_change(window_s, ctx.now)
    if move is None:
        ctx.last_reason = f"not enough price history for the {window_s:.0f}s window"
        return None
    if abs(move) < move_pct:
        ctx.last_reason = f"underlying moved {move:+.3f}% (< {move_pct}%)"
        return None

    odds_move = ctx.odds.move_cents(ctx.now - window_s, ctx.now)
    if odds_move is None:
        ctx.last_reason = "not enough odds history yet"
        return None  # not enough odds history yet -> no alert
    if odds_move >= max_odds_move:
        ctx.last_reason = f"odds already moved {odds_move}c (>= {max_odds_move}c)"
        return None

    direction = "YES" if move > 0 else "NO"
    if not direction_allowed(s, direction):
        ctx.last_reason = f"direction {direction} is not enabled for this setup"
        return None
    ask = ctx.ask_yes if direction == "YES" else ctx.ask_no
    if ask is None:
        ctx.last_reason = f"no {direction} ask yet"
        return None
    if ask < min_ask:
        ctx.last_reason = f"{direction} ask {ask}c < {min_ask}c (too cheap to enter)"
        return None

    # The scalp only makes sense while the take profit is still reachable:
    # a binary pays at most 100c, so entry + take_profit must stay below the
    # payout cap.  Without this guard we would happily alert "buy at 98c,
    # take profit at 110c" -- a target that can never be filled.
    # The cap is derived from take_profit_cents unless the config overrides it.
    configured_max_entry = s.get("max_entry_cents")
    max_entry = (
        int(configured_max_entry)
        if configured_max_entry is not None
        else MAX_PAYOUT_CENTS - 1 - tp_cents
    )
    if ask > max_entry:
        ctx.last_reason = (
            f"{direction} ask {ask}c too high for a {tp_cents}c scalp "
            f"(need <= {max_entry}c)"
        )
        return None

    return Candidate(
        asset=ctx.asset,
        setup="momentum",
        direction=direction,
        entry_ask=int(ask),
        max_entry=int(ask),
        take_profit_cents=tp_cents,
        target_price=ctx.target,
        price_at_alert=ctx.price,
        minutes_left=ctx.minutes_left,
        reasons=[
            f"underlying {move:+.3f}% over {window_s:.0f}s",
            f"odds moved only {odds_move}c (< {max_odds_move}c)",
            f"{direction} ask {ask}c",
            f"{ctx.minutes_left:.1f} min left",
        ],
        numbers={"move_pct": move, "odds_move_cents": odds_move},
    )


# --------------------------------------------------------------- Setup C
def evaluate_fade(ctx: SetupContext) -> Optional[Candidate]:
    """Overreaction fade: price overshot the target, buy the cheap side."""
    s = ctx.settings
    min_left = float(s.get("min_minutes_left", 10))
    spike_pct = float(s.get("spike_pct", 0.03))
    extreme_cents = int(s.get("extreme_cents", 85))
    cheap_cents = int(s.get("cheap_cents", 15))
    tp_cents = int(s.get("take_profit_cents", 15))
    min_ask = int(s.get("min_ask_cents", 3))

    if ctx.ask_yes is None or ctx.price is None or ctx.target is None:
        ctx.last_reason = "no price/ask/target yet"
        return None
    if ctx.minutes_left is None or ctx.minutes_left < min_left:
        ctx.last_reason = f"{ctx.minutes_left if ctx.minutes_left is not None else 0:.1f} min left (need {min_left}+)"
        return None

    distance_pct = (ctx.price - ctx.target) / ctx.target * 100.0
    if abs(distance_pct) < spike_pct:
        ctx.last_reason = f"price {distance_pct:+.3f}% vs target (< {spike_pct}%)"
        return None

    if ctx.ask_yes >= extreme_cents:
        direction = "NO"
        ask = ctx.ask_no
        reason = f"YES {ctx.ask_yes}c >= {extreme_cents}c (overreaction)"
    elif ctx.ask_yes <= cheap_cents:
        direction = "YES"
        ask = ctx.ask_yes
        reason = f"YES {ctx.ask_yes}c <= {cheap_cents}c (overreaction)"
    else:
        ctx.last_reason = f"YES {ctx.ask_yes}c is not extreme (need >= {extreme_cents}c or <= {cheap_cents}c)"
        return None

    if not direction_allowed(s, direction):
        ctx.last_reason = f"direction {direction} is not enabled for this setup"
        return None

    if ask is None:
        ctx.last_reason = f"no {direction} ask yet"
        return None
    if ask < min_ask:
        ctx.last_reason = f"{direction} ask {ask}c < {min_ask}c"
        return None
    if ask > cheap_cents:
        ctx.last_reason = f"{direction} ask {ask}c > {cheap_cents}c"
        return None

    return Candidate(
        asset=ctx.asset,
        setup="fade",
        direction=direction,
        entry_ask=int(ask),
        max_entry=int(cheap_cents),
        take_profit_cents=tp_cents,
        target_price=ctx.target,
        price_at_alert=ctx.price,
        minutes_left=ctx.minutes_left,
        reasons=[
            f"price {distance_pct:+.3f}% vs target {ctx.target:.3f}",
            reason,
            f"buy {direction} at {ask}c (max {cheap_cents}c)",
            f"{ctx.minutes_left:.1f} min left",
        ],
        numbers={"distance_pct": distance_pct},
    )


EVALUATORS = {
    "dip": evaluate_dip,
    "momentum": evaluate_momentum,
    "fade": evaluate_fade,
}
