"""
The advisory exit (the reminder that a position is losing too much).

The bot never trades, so the exit can only be a reminder: it says "consider
closing this", it does not close anything.  The rules it follows:

  * the price it looks at is the **bid of the traded side** - that is the
    price an exit would really get.  The mid price is not used on purpose:
    the mid falls back to the last traded price, which is not an exit quote.
  * the stop level is read from the configuration **every time**, so a
    restart or a runtime ``/set`` is picked up,
  * the reminder is sent **once per alert and per process**, and it is never
    written to the journal (the journal format stays what it is),
  * a contract that just hit its take profit is a winner, not a position to
    close, so the take profit wins.
"""

from __future__ import annotations

import asyncio

from conftest import series_from

from k15m.engine import ActiveAlert, Engine
from k15m.kalshi import Contract
from k15m.logbook import Logbook
from k15m.settings_store import SettingsStore


class FakeTelegram:
    def __init__(self) -> None:
        self.messages = []

    async def send(self, text: str, chat_id=None) -> bool:
        self.messages.append(text)
        return True


def _contract(close_time=1900.0, yes_bid=10, yes_ask=12) -> Contract:
    return Contract(
        ticker="KXGOLD15M-26DEC091200-15",
        event_ticker="KXGOLD15M-26DEC091200",
        series_ticker="KXGOLD15M",
        target_price=2651.0,
        open_time=close_time - 900.0,
        close_time=close_time,
        yes_bid=yes_bid,
        yes_ask=yes_ask,
        no_bid=100 - yes_bid,
        no_ask=100 - yes_ask,
        volume=500,
    )


def _engine(config, tmp_path, contract=None, now=1500.0):
    contract = contract or _contract()
    return Engine(
        config=config,
        settings=SettingsStore(tmp_path / "settings.json"),
        telegram=FakeTelegram(),
        logbook=Logbook(tmp_path / "alerts.csv"),
        contracts={"gold": contract},
        series={"gold": series_from([(now - 60, 2650.0), (now, 2650.5)])},
        clock=lambda: now,
    )


def _alert(engine, direction="YES", entry=20, tp=0, **kwargs) -> ActiveAlert:
    """Put an open alert into the engine (as if it had fired)."""
    contract = engine.contracts["gold"]
    alert = ActiveAlert(
        key=f"gold|dip|{contract.ticker}",
        asset="gold",
        setup="dip",
        ticker=contract.ticker,
        direction=direction,
        entry_ask=entry,
        max_entry=entry + 5,
        tp_cents=tp,
        tp_target=(entry + tp) if tp else None,
        target_price=contract.target_price,
        close_time=contract.close_time,
        alerted_ts=1500.0,
        **kwargs,
    )
    engine._active[alert.key] = alert
    return alert


def _dip_setup(config) -> None:
    """The stop level lives in the setup block of the asset."""
    config.raw["assets"]["gold"]["setups"]["dip"]["stop_loss_cents"] = 10


# --------------------------------------------------------------- the basics
def test_without_a_stop_level_there_is_no_advisory(config, tmp_path):
    """No stop level configured means no exit reminder at all."""
    engine = _engine(config, tmp_path)
    _alert(engine)
    asyncio.run(engine.check_open_alerts(1500.0))
    assert engine.telegram.messages == []


def test_the_advisory_is_sent_when_the_bid_reaches_the_stop(config, tmp_path):
    """The traded bid fell to the stop level -> one reminder."""
    _dip_setup(config)
    engine = _engine(config, tmp_path)
    _alert(engine)
    asyncio.run(engine.check_open_alerts(1500.0))
    assert len(engine.telegram.messages) == 1
    text = engine.telegram.messages[0]
    assert "EXIT ADVISORY" in text
    assert "KXGOLD15M-26DEC091200-15" in text
    assert "20¢" in text          # the entry price
    assert "10¢" in text          # the bid now
    assert "-10¢" in text         # the loss
    assert "stop level 10¢" in text
    assert "the bot does not trade" in text


def test_the_advisory_looks_at_the_bid_and_not_at_the_mid(config, tmp_path):
    """
    The mid price is not an exit price.

    The mid of this contract is (10 + 12) // 2 = 11c, which is above the 10c
    stop level - so a mid-based check would stay quiet.  The bid is the
    price an exit really gets, and it is 10c, so the reminder goes out.
    """
    _dip_setup(config)
    engine = _engine(config, tmp_path)
    contract = engine.contracts["gold"]
    assert contract.mid_for("YES") == 11
    _alert(engine)
    asyncio.run(engine.check_open_alerts(1500.0))
    assert len(engine.telegram.messages) == 1


def test_the_advisory_uses_the_bid_of_the_traded_side(config, tmp_path):
    """A NO position is judged by the NO bid."""
    _dip_setup(config)
    engine = _engine(config, tmp_path)
    # yes_bid 90 -> no_bid 10, so the NO side is the one at the stop level.
    contract = _contract(yes_bid=90, yes_ask=92)
    engine.contracts["gold"] = contract
    _alert(engine, direction="NO")
    asyncio.run(engine.check_open_alerts(1500.0))
    assert len(engine.telegram.messages) == 1
    assert "Buy NO at 20¢" in engine.telegram.messages[0]


def test_the_advisory_is_sent_only_once(config, tmp_path):
    """The reminder is not repeated while the position stays open."""
    _dip_setup(config)
    engine = _engine(config, tmp_path)
    alert = _alert(engine)
    asyncio.run(engine.check_open_alerts(1500.0))
    asyncio.run(engine.check_open_alerts(1501.0))
    asyncio.run(engine.check_open_alerts(1502.0))
    assert len(engine.telegram.messages) == 1
    assert alert.stop_warned is True


def test_the_advisory_is_not_written_to_the_journal(config, tmp_path):
    """The journal format stays the same - the reminder is not a row."""
    _dip_setup(config)
    engine = _engine(config, tmp_path)
    _alert(engine)
    asyncio.run(engine.check_open_alerts(1500.0))
    assert len(engine.telegram.messages) == 1
    text = engine.logbook.path.read_text(encoding="utf-8")
    assert text.count("\n") == 1        # the header only
    assert "KXGOLD15M-26DEC091200-15" not in text


def test_a_take_profit_wins_over_the_advisory(config, tmp_path):
    """
    A contract that just hit its target is a winner.

    Both events happen in the same tick here, and only the take profit is
    announced - telling the user to close a position that just reached its
    target would be nonsense.
    """
    _dip_setup(config)
    engine = _engine(config, tmp_path)
    # yes_ask 30 >= the take profit target of 25, and the bid 10 sits at the
    # stop level of 10.
    contract = _contract(yes_bid=10, yes_ask=30)
    engine.contracts["gold"] = contract
    _alert(engine, tp=5)
    asyncio.run(engine.check_open_alerts(1500.0))
    assert len(engine.telegram.messages) == 1
    assert "EXIT ADVISORY" not in engine.telegram.messages[0]


def test_a_settled_alert_is_not_advised(config, tmp_path):
    """A closed position does not get an exit reminder."""
    _dip_setup(config)
    engine = _engine(config, tmp_path)
    _alert(engine, settled=True)
    asyncio.run(engine.check_open_alerts(1500.0))
    assert engine.telegram.messages == []


def test_an_expired_contract_is_not_advised(config, tmp_path):
    """
    Once the contract is over, Kalshi settles it and there is nothing to close.

    The reminder is checked before the settlement, so without this rule the
    bot would say "consider closing" about a contract that has just expired.
    """
    _dip_setup(config)
    engine = _engine(config, tmp_path)
    _alert(engine)
    # The contract closes at 1900 - the bid sits at the stop level of 10c.
    asyncio.run(engine.check_open_alerts(1900.0))
    assert not any("EXIT ADVISORY" in text for text in engine.telegram.messages)


# ---------------------------------------------------------- the stop level
def test_the_stop_level_is_read_from_the_config_on_every_check(config, tmp_path):
    """A config change is picked up without a restart."""
    engine = _engine(config, tmp_path)
    _alert(engine)
    # Far away: the reminder stays quiet.
    config.raw["assets"]["gold"]["setups"]["dip"]["stop_loss_cents"] = 30
    asyncio.run(engine.check_open_alerts(1500.0))
    assert engine.telegram.messages == []
    # Now the stop level reaches the bid.
    config.raw["assets"]["gold"]["setups"]["dip"]["stop_loss_cents"] = 10
    asyncio.run(engine.check_open_alerts(1501.0))
    assert len(engine.telegram.messages) == 1


def test_the_percentage_is_a_share_of_the_entry_price(config, tmp_path):
    """
    ``stop_loss_pct: 50`` means "half of the entry price".

    The entry was 20c, so the stop level is 20 - 10 = 10c, which the bid of
    10c reaches.
    """
    config.raw["assets"]["gold"]["setups"]["dip"]["stop_loss_pct"] = 50
    engine = _engine(config, tmp_path)
    _alert(engine)
    asyncio.run(engine.check_open_alerts(1500.0))
    assert len(engine.telegram.messages) == 1
    assert "stop level 10¢" in engine.telegram.messages[0]


def test_the_absolute_distance_wins_over_the_percentage(config, tmp_path):
    """When both are set, the absolute distance (in cents) is used."""
    config.raw["assets"]["gold"]["setups"]["dip"]["stop_loss_cents"] = 30
    config.raw["assets"]["gold"]["setups"]["dip"]["stop_loss_pct"] = 50
    engine = _engine(config, tmp_path)
    _alert(engine)
    asyncio.run(engine.check_open_alerts(1500.0))
    # 30c below a 20c entry is a stop level of -10c - never reached.
    assert engine.telegram.messages == []


# ----------------------------------------------------------- the restart
def test_a_re_adopted_alert_can_be_advised_again(config, tmp_path):
    """
    "Once" means once per process.

    The flag that remembers the reminder lives in memory only: the journal
    has no column for it and its format is frozen.  So an alert that is
    re-adopted from the journal after a restart may be advised again - the
    reminder is harmless, and it is the price of not changing the journal.
    """
    _dip_setup(config)
    engine = _engine(config, tmp_path)
    alert = _alert(engine, claimed=True)
    asyncio.run(engine.check_open_alerts(1500.0))
    assert len(engine.telegram.messages) == 1

    # A new process picks the alert up again from the journal.
    fresh = _engine(config, tmp_path)
    re_adopted = _alert(fresh, claimed=True)
    assert re_adopted.stop_warned is False
    asyncio.run(fresh.check_open_alerts(1500.0))
    assert len(fresh.telegram.messages) == 1
    assert alert.stop_warned is True
