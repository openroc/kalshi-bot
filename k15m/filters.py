"""
Filters.

A filter can veto an alert.  When several filters are enabled, ALL of them
must agree before the alert is sent ("all must agree before an alert fires").

Every filter returns a `FilterResult` that says whether it passed and why,
so the reason can be shown in the Telegram message and the CSV journal.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from .indicators import PriceSeries, correlation


@dataclass
class FilterResult:
    name: str
    passed: bool
    detail: str

    @property
    def icon(self) -> str:
        return "✅" if self.passed else "⛔"


@dataclass
class FilterInputs:
    """Everything the filters need, computed once per evaluation."""

    asset: str
    now: float
    setup: str
    direction: str            # "YES" or "NO"
    trend: str = "unknown"    # "up" / "down" / "flat" / "unknown"
    correlation: Optional[float] = None
    dxy_direction: str = "unknown"   # "up" / "down" / "flat" / "unknown"
    other_return_pct: Optional[float] = None  # the other metal's move, %


def _trend_requirement(rule: str, direction: str) -> Optional[str]:
    """Translate a configured rule into the trend we require."""
    rule = (rule or "").lower()
    if rule in ("", "none", "any"):
        return None
    if rule == "aligned":
        return "up" if direction.upper() == "YES" else "down"
    if rule in ("up", "down", "flat"):
        return rule
    return None


def evaluate_trend(cfg: Dict[str, Any], inputs: FilterInputs) -> FilterResult:
    rules = (cfg.get("rules") or {}).get(inputs.setup) or {}
    required = _trend_requirement(rules.get(inputs.direction, ""), inputs.direction)
    fail_open = bool(cfg.get("fail_open", False))
    if required is None:
        return FilterResult("trend", True, "no rule for this setup")
    if inputs.trend == "unknown":
        return FilterResult(
            "trend", fail_open, "trend unknown (not enough history)" if fail_open else "trend unknown"
        )
    ok = inputs.trend == required
    return FilterResult("trend", ok, f"trend {inputs.trend} (need {required})")


def evaluate_correlation(cfg: Dict[str, Any], inputs: FilterInputs) -> FilterResult:
    mode = str(cfg.get("mode", "abs_min")).lower()
    min_abs = float(cfg.get("min_abs_corr", 0.5))
    fail_open = bool(cfg.get("fail_open", False))
    corr = inputs.correlation
    if corr is None:
        return FilterResult("correlation", fail_open, "correlation unavailable")
    if mode == "same_sign":
        other = inputs.other_return_pct
        if other is None:
            return FilterResult("correlation", fail_open, "other asset move unavailable")
        wanted_sign = 1.0 if inputs.direction.upper() == "YES" else -1.0
        ok = (other * wanted_sign) > 0 or abs(other) < min_abs
        return FilterResult("correlation", ok, f"other metal {other:+.3f}%")
    ok = abs(corr) >= min_abs
    return FilterResult("correlation", ok, f"corr {corr:+.2f} (need |{min_abs:.2f}|)")


def evaluate_dxy(cfg: Dict[str, Any], inputs: FilterInputs) -> FilterResult:
    allowed = cfg.get("rules", {}).get(inputs.direction) or []
    fail_open = bool(cfg.get("fail_open", False))
    if not allowed:
        return FilterResult("dxy", True, "no rule for this direction")
    if inputs.dxy_direction == "unknown":
        return FilterResult("dxy", fail_open, "DXY unavailable")
    ok = inputs.dxy_direction in allowed
    return FilterResult("dxy", ok, f"DXY {inputs.dxy_direction} (allowed: {','.join(allowed)})")


def evaluate_all(
    config,
    inputs: FilterInputs,
    series_by_asset: Dict[str, PriceSeries],
    other_assets: List[str],
) -> List[FilterResult]:
    """Run every enabled filter and return the results."""
    results: List[FilterResult] = []

    if config.filter_enabled("trend"):
        results.append(evaluate_trend(config.filter_cfg("trend"), inputs))

    if config.filter_enabled("correlation"):
        cfg = config.filter_cfg("correlation")
        if inputs.other_return_pct is None:
            # Fall back to the series we were given (the caller does not
            # always know the other asset's move).
            for other in other_assets:
                series = series_by_asset.get(other)
                if series is None:
                    continue
                lookback = float(cfg.get("lookback_minutes", 15)) * 60
                other_return = series.pct_change(lookback, inputs.now)
                if other_return is not None:
                    inputs.other_return_pct = other_return
                    break
        results.append(evaluate_correlation(cfg, inputs))

    if config.filter_enabled("dxy"):
        results.append(evaluate_dxy(config.filter_cfg("dxy"), inputs))

    return results
