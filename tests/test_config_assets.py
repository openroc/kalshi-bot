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
    return Config.load(PROJECT_ROOT / "config.yaml")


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
            # The dip setup holds to expiry, so it has no take profit;
            # the two scalping setups must define one.
            key = "max_entry_cents" if setup == "dip" else "take_profit_cents"
            assert key in cfg, f"{name}.{setup}: no {key}"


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
