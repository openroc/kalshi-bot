"""
Guard rails for the asset blocks in config.yaml.

The whole point of the config-driven design is that a new 15-minute
market is added by writing one YAML block.  These tests make sure such
a block is actually usable (series ticker, Pyth feed, all three setups)
and that growing the asset list does not silently push the bot over
the Kalshi read limit.
"""

from __future__ import annotations

from pathlib import Path

from k15m.config import Config

PROJECT_ROOT = Path(__file__).resolve().parents[1]

SETUPS = ("dip", "momentum", "fade")

# Every 15-minute Kalshi series looks like this.
SERIES_PATTERN = "KX"

# The read limit is per host.  The bot asks for
#     assets / poll_interval_s  +  assets / discovery_interval_s
# requests per second, and that has to stay well below the limit.
MAX_REQUESTS_PER_SECOND = 2.5


def _config() -> Config:
    # The shared file alone: a machine-local overlay must not change what
    # the shipped configuration says.
    return Config.load(PROJECT_ROOT / "config.yaml", use_local_overlay=False)


def test_every_enabled_asset_has_a_15m_series() -> None:
    config = _config()
    assets = config.asset_names
    assert assets, "config.yaml has no enabled assets"

    seen = {}
    for name in assets:
        cfg = config.asset(name)
        series = str(cfg.get("kalshi_series") or "")
        assert series.startswith(SERIES_PATTERN), f"{name}: series ticker {series!r} looks wrong"
        assert series.endswith("15M"), f"{name}: {series!r} is not a 15-minute series"
        assert series not in seen, f"{name} and {seen.get(series)} share the series {series}"
        seen[series] = name


def test_every_enabled_asset_has_a_pyth_feed() -> None:
    config = _config()
    for name in config.asset_names:
        pyth = config.asset(name).get("pyth") or {}
        assert pyth.get("symbol"), f"{name}: no Pyth symbol"
        assert pyth.get("price_feed_id"), f"{name}: no Pyth feed id"
        assert pyth.get("query"), f"{name}: no Pyth query"


def test_every_enabled_asset_has_all_three_setups() -> None:
    config = _config()
    for name in config.asset_names:
        for setup in SETUPS:
            cfg = config.setup_cfg(name, setup)
            assert cfg, f"{name}: setup {setup} is missing"
            assert "enabled" in cfg, f"{name}.{setup}: no enabled flag"
            # Every setup needs a take profit (the dip got one as well: it
            # used to be the only setup held to expiry).
            assert "take_profit_cents" in cfg, f"{name}.{setup}: no take_profit_cents"
            if setup == "dip":
                assert "max_entry_cents" in cfg, f"{name}.dip: no max_entry_cents"


def test_crypto_assets_use_the_crypto_pyth_symbols() -> None:
    """The crypto feeds must not fall back to a metal/commodity feed."""
    config = _config()
    crypto = {
        "btc": "CRYPTO.BTC/USD",
        "eth": "CRYPTO.ETH/USD",
        "xrp": "CRYPTO.XRP/USD",
        "sol": "CRYPTO.SOL/USD",
        "doge": "CRYPTO.DOGE/USD",
        "bnb": "CRYPTO.BNB/USD",
        "hype": "CRYPTO.HYPE/USD",
    }
    for name, symbol in crypto.items():
        cfg = config.asset(name)
        assert cfg.get("enabled", False), f"{name} should be enabled"
        assert (cfg.get("pyth") or {}).get("symbol") == symbol


def test_polling_stays_inside_the_read_limit() -> None:
    """
    The number of requests per second grows with the number of assets.

    Every asset polls its contract (poll_interval_s) and re-scans its
    series for the next window (discovery_interval_s).  With enough
    assets this crosses the Kalshi read limit, the snapshots come back
    empty and the bot stops seeing prices - so it is guarded here.
    """
    config = _config()
    assets = len(config.asset_names)
    poll = float(config.get("kalshi.poll_interval_s", 3) or 3)
    discovery = float(config.get("kalshi.discovery_interval_s", 20) or 20)
    rate = assets / poll + assets / discovery
    assert rate <= MAX_REQUESTS_PER_SECOND, (
        f"{assets} assets at poll={poll}s / discovery={discovery}s means "
        f"{rate:.2f} requests/s, above the {MAX_REQUESTS_PER_SECOND}/s budget"
    )


def test_dip_blocks_carry_the_three_guards() -> None:
    """
    Every dip block must set the three entry guards.

    The dip now has a take profit, but when no spike comes it is still
    held to expiry and only pays when the settlement price is back at
    the target.  Without these guards the bot alerts on deep holes that
    a small bounce cannot close.
    """
    config = _config()
    for name in config.asset_names:
        cfg = config.setup_cfg(name, "dip")
        for key in ("min_entry_cents", "max_gap_pct", "min_bounce_vs_gap_ratio"):
            assert key in cfg, f"{name}.dip: no {key}"
        min_entry = float(cfg["min_entry_cents"])
        max_entry = float(cfg["max_entry_cents"])
        assert 0 < min_entry < max_entry, f"{name}.dip: min_entry_cents must sit below max_entry_cents"
        assert float(cfg["max_gap_pct"]) > 0, f"{name}.dip: max_gap_pct must be positive"
        assert 0 < float(cfg["min_bounce_vs_gap_ratio"]) <= 1, f"{name}.dip: bad ratio"
        assert cfg.get("min_bounce_from_low") is False, f"{name}.dip: min_bounce_from_low must be false"


def test_momentum_blocks_cap_the_entry_price() -> None:
    """
    The scalp must never enter above 40c.

    Without an explicit cap the entry price is derived as
    99 - take_profit_cents (= 87c), which means risking 65c to make 12c.
    """
    config = _config()
    for name in config.asset_names:
        cfg = config.setup_cfg(name, "momentum")
        assert "max_entry_cents" in cfg, f"{name}.momentum: no max_entry_cents"
        cap = int(cfg["max_entry_cents"])
        take_profit = int(cfg["take_profit_cents"])
        assert cap <= 40, f"{name}.momentum: max_entry_cents {cap} is above the 40c cap"
        # A binary pays at most 100c, so the take profit has to stay reachable.
        assert cap + take_profit < 100, f"{name}.momentum: take profit is unreachable"


def test_fade_blocks_are_tightened() -> None:
    """The fade must buy a genuinely extreme market, not a near-miss."""
    config = _config()
    for name in config.asset_names:
        cfg = config.setup_cfg(name, "fade")
        assert int(cfg["extreme_cents"]) == 88, f"{name}.fade: extreme_cents must be 88"
        assert int(cfg["cheap_cents"]) == 12, f"{name}.fade: cheap_cents must be 12"
        assert float(cfg["spike_pct"]) == 0.05, f"{name}.fade: spike_pct must be 0.05"


def test_asset_cooldown_is_at_least_two_minutes() -> None:
    """One alert per asset per 120s keeps two setups on one contract apart."""
    config = _config()
    cooldown = float(config.get("risk.per_asset_cooldown_s", 30) or 30)
    assert cooldown >= 120, f"per_asset_cooldown_s is {cooldown}, expected at least 120"
