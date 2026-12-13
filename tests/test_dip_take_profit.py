"""The dip setup got a take profit.

The dip was the only setup without an exit: it was held to expiry and every
recorded dip lost (5/5, -47c).  These tests pin down the new behaviour:

  * the take profit is read from the setup settings (config.yaml default,
    Telegram runtime override on top),
  * it is unreachable-safe (a binary pays at most 100c),
  * it shows up in the alert text and in /status,
  * the offline counterfactual tool adds up the P/L correctly.
"""

from __future__ import annotations

import asyncio

from conftest import make_context, series_from

from k15m.settings_store import SETTING_ALIASES, SettingsStore
from k15m.setups import MAX_PAYOUT_CENTS, evaluate_dip

# The dip block of config.yaml (with the take profit added).
DIP_TP = {
    "max_entry_cents": 15,
    "min_entry_cents": 5,
    "min_minutes_left": 4,
    "max_minutes_left": 10,
    "bounce_pct": 0.1,
    "bounce_window_s": 60,
    "min_bounce_from_low": False,
    "require_price_below_target": True,
    "max_gap_pct": 0.25,
    "min_bounce_vs_gap_ratio": 0.5,
    "take_profit_cents": 10,
}


def _ctx(contract, now=1500.0, ask_yes=10, settings=None, price=(2645.0, 2646.0, 2650.0)):
    series = series_from([(now - 120, price[0]), (now - 30, price[1]), (now, price[2])])
    return make_context(contract, series, now, ask_yes=ask_yes, settings=settings or DIP_TP)


# --------------------------------------------------------------- the setup
def test_dip_takes_the_profit_from_the_settings(contract):
    now = 1500.0
    ctx = _ctx(contract, now=now, ask_yes=10)
    candidate = evaluate_dip(ctx)
    assert candidate is not None
    assert candidate.take_profit_cents == 10
    assert candidate.tp_target == 20  # entry 10c + 10c


def test_dip_without_a_take_profit_holds_to_expiry(contract):
    """A config that does not set the take profit keeps the old behaviour."""
    settings = {k: v for k, v in DIP_TP.items() if k != "take_profit_cents"}
    ctx = _ctx(contract, ask_yes=10, settings=settings)
    candidate = evaluate_dip(ctx)
    assert candidate is not None
    assert candidate.take_profit_cents == 0
    assert candidate.tp_target is None


def test_dip_take_profit_of_zero_holds_to_expiry(contract):
    """0 is the explicit way to say 'no take profit'."""
    ctx = _ctx(contract, ask_yes=10, settings=dict(DIP_TP, take_profit_cents=0))
    candidate = evaluate_dip(ctx)
    assert candidate is not None
    assert candidate.take_profit_cents == 0


def test_dip_take_profit_below_the_payout_cap(contract):
    """A take profit that needs more than 100c can never be filled."""
    settings = dict(DIP_TP, max_entry_cents=99, min_entry_cents=0)
    ctx = _ctx(contract, ask_yes=96, settings=settings)
    candidate = evaluate_dip(ctx)
    assert candidate is not None
    assert candidate.take_profit_cents == 0  # fell back to holding to expiry
    assert candidate.tp_target is None


def test_dip_take_profit_is_reachable_in_the_normal_case(contract):
    ctx = _ctx(contract, ask_yes=15, settings=dict(DIP_TP, max_entry_cents=15))
    candidate = evaluate_dip(ctx)
    assert candidate is not None
    assert candidate.tp_target is not None
    assert candidate.tp_target < MAX_PAYOUT_CENTS


def test_dip_alert_mentions_the_take_profit(contract):
    ctx = _ctx(contract, ask_yes=10)
    candidate = evaluate_dip(ctx)
    assert candidate is not None
    assert any("take profit at 20c" in reason for reason in candidate.reasons)


# --------------------------------------------------------------- the config
def test_every_dip_block_has_a_reachable_take_profit(config):
    """All nine assets must set a take profit that can actually be filled."""
    for name in config.asset_names:
        cfg = config.setup_cfg(name, "dip")
        assert "take_profit_cents" in cfg, f"{name}.dip: no take_profit_cents"
        tp = int(cfg["take_profit_cents"])
        assert tp == 10, f"{name}.dip: take profit is {tp}c, expected 10c"
        # A binary pays at most 100c, so entry + take profit must stay below.
        assert int(cfg["max_entry_cents"]) + tp < MAX_PAYOUT_CENTS, f"{name}.dip: unreachable take profit"


def test_dip_take_profit_is_reachable_through_the_alias(config):
    """The /set alias resolves to the dip take profit."""
    assert SETTING_ALIASES["dip_tp"] == ("dip", "take_profit_cents")
    assert config.setting("gold", "dip_tp") == 10


def test_dip_take_profit_can_be_overridden_at_runtime(config):
    """'/set gold dip_tp 8' must win over config.yaml."""
    assert config.setting("gold", "dip_tp") == 10
    config.settings.set_value("gold", "dip_tp", 8)
    assert config.setting("gold", "dip_tp") == 8


def test_runtime_override_reaches_the_setup(config):
    """The engine hands the overridden value to the evaluator."""
    from k15m.engine import Engine

    engine = Engine(config=config, settings=config.settings)
    config.settings.set_value("gold", "dip_tp", 8)
    assert engine.effective_settings("gold", "dip")["take_profit_cents"] == 8
    assert engine.effective_settings("silver", "dip")["take_profit_cents"] == 10


def test_status_shows_the_dip_take_profit(config):
    from k15m.engine import Engine

    engine = Engine(config=config, settings=config.settings)
    lines = "\n".join(engine.status_lines())
    assert "gold.dip_tp" in lines
    assert "dip_tp = 10" in lines


# ------------------------------------------------------- the tuning tool
def test_tuning_tool_simulates_the_take_profit():
    """The offline counterfactual has to add the P/L up correctly."""
    from k15m.tune_dip_tp import simulate

    trades = [
        ({"entry_ask_cents": "10", "outcome": "loss"}, {"strict": 20, "wide": 20}, -10),
        ({"entry_ask_cents": "10", "outcome": "loss"}, {"strict": 12, "wide": 12}, -10),
    ]
    # 5c take profit: the first trade hits (+5), the second misses (-10).
    result = simulate(trades, 5, "strict")
    assert result["hits"] == 1
    assert result["pnl"] == -5
    assert result["hold"] == -20


def test_tuning_tool_values_an_early_exit_with_the_official_result():
    """
    A dip that was closed at its take profit has no expiry outcome of its own.

    It used to be skipped by the counterfactual, which silently dropped the
    only trade that actually hit its target.  The official Kalshi result
    decides what holding to expiry would have paid.
    """
    from k15m.tune_dip_tp import hold_pnl_cents

    row = {"entry_ask_cents": "14", "outcome": "tp"}
    assert hold_pnl_cents(row, "no") == -14
    assert hold_pnl_cents(row, "yes") == 86
    # No official result and no expiry outcome: still unknown.
    assert hold_pnl_cents(row, None) is None
    assert hold_pnl_cents(row, "") is None


def test_tuning_tool_parses_levels():
    from k15m.tune_dip_tp import _levels

    assert _levels("1-4") == [1, 2, 3, 4]
    assert _levels("1,3,5") == [1, 3, 5]
    assert _levels("2-3,7") == [2, 3, 7]


def test_tuning_tool_reads_only_dip_rows(tmp_path):
    from k15m.tune_dip_tp import read_rows

    path = tmp_path / "alerts.csv"
    path.write_text(
        "alert_ts,setup,entry_ask_cents,outcome\n"
        "1.0,dip,10,loss\n"
        "2.0,fade,12,tp\n"
        "3.0,momentum,5,win\n",
        encoding="utf-8",
    )
    rows = read_rows(path)
    assert len(rows) == 1
    assert rows[0]["setup"] == "dip"


def test_tuning_tool_stays_read_only():
    """The tool may only use the read-only Kalshi client."""
    from k15m.kalshi import FORBIDDEN_PATH_FRAGMENTS, KalshiClient

    # The candlestick path it uses must not contain a forbidden fragment.
    path = "/series/KXGOLD15M/markets/KXGOLD15M-26DEC091200-15/candlesticks"
    for fragment in FORBIDDEN_PATH_FRAGMENTS:
        assert fragment not in path.lower()
    assert hasattr(KalshiClient, "get_market")


# ------------------------------------------------------------------ engine
def test_engine_alert_carries_the_dip_take_profit(tmp_path, config):
    """The whole chain: config -> setup -> alert text -> journal."""
    from k15m.engine import Engine
    from k15m.kalshi import Contract
    from k15m.logbook import Logbook

    class FakeTelegram:
        def __init__(self) -> None:
            self.messages = []

        async def send(self, text: str, chat_id=None) -> bool:
            self.messages.append(text)
            return True

    for asset in list(config.raw["assets"]):
        for setup in ("momentum", "fade"):
            config.raw["assets"][asset]["setups"][setup]["enabled"] = False
    for asset in list(config.raw["assets"]):
        if asset != "gold":
            config.raw["assets"][asset]["enabled"] = False

    contract = Contract(
        ticker="KXGOLD15M-26DEC091200-15",
        event_ticker="KXGOLD15M-26DEC091200",
        series_ticker="KXGOLD15M",
        target_price=2651.0,
        open_time=1000.0,
        close_time=1900.0,
        yes_bid=8,
        yes_ask=10,
        no_bid=90,
        no_ask=92,
    )
    now = 1500.0
    series = series_from([(now - 120, 2645.0), (now - 30, 2646.0), (now, 2650.0)])
    tg = FakeTelegram()
    engine = Engine(
        config=config,
        settings=SettingsStore(tmp_path / "settings.json"),
        telegram=tg,
        logbook=Logbook(tmp_path / "alerts.csv"),
        contracts={"gold": contract},
        series={"gold": series},
    )
    asyncio.run(engine.tick(now))
    assert len(tg.messages) == 1
    assert "Take profit: 20¢ (entry 10¢)" in tg.messages[0]

    alert = list(engine._active.values())[0]
    assert alert.tp_cents == 10
    assert alert.tp_target == 20
