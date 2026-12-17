"""
The fee-aware block of the measurement layer.

The plain report of ``setup_stats`` must not change: it is what the machine
compares from one run to the next and from one machine to the other.  The fee
block is therefore opt in (``--fees``) and appended at the end of the report.

The numbers in here are taken from the official Kalshi fee schedule:

    fees = M x 0.07 x C x P x (1-P)        # taker, page 2 of the PDF

and from the rounding rules of "Fee Rounding": the balance change is put on
the user's grid ($0.0001 for a direct member, $0.01 for a non-direct member)
and the fee is what is left of it.
"""

from __future__ import annotations

import csv
from decimal import Decimal

from k15m.setup_stats import (
    closed_rows,
    fee_stats,
    format_fee_block,
    format_stats,
    main,
    setup_stats,
)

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


def _journal(tmp_path, rows):
    path = tmp_path / "alerts.csv"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=HEADERS)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in HEADERS})
    return path


def _row(ticker, setup, entry, outcome, pnl, ts, **extra):
    row = {
        "alert_ts": str(ts),
        "alert_ts_iso": "2026-12-16T12:00:00",
        "asset": "btc",
        "setup": setup,
        "ticker": ticker,
        "direction": "YES",
        "entry_ask_cents": str(entry),
        "outcome": outcome,
        "pnl_cents": "" if pnl is None else str(pnl),
    }
    row.update(extra)
    return row


def test_the_plain_report_does_not_mention_the_fee():
    """The default output is the old output - the fee block is opt in."""
    rows = [_row("T1", "momentum", 50, "tp", 10, 1000.0)]
    text = "\n".join(format_stats(setup_stats(rows)))
    assert "fee" not in text.lower()


def test_the_fee_block_is_only_printed_when_it_is_asked_for(tmp_path, capsys):
    """The flag decides: the same journal, two outputs."""
    path = _journal(
        tmp_path,
        [_row("T1", "momentum", 50, "tp", 10, 1000.0,
              tp_target_cents="60", odds_at_tp="60")],
    )
    main([str(path)])
    plain = capsys.readouterr().out
    main([str(path), "--fees"])
    with_fee = capsys.readouterr().out

    assert "the same measurement with the official fee in it" not in plain
    assert "the same measurement with the official fee in it" in with_fee
    # the fee block is appended, not woven into the report
    assert with_fee.startswith(plain)


def test_the_fee_of_a_buy_and_a_sell_is_the_official_one():
    """
    One take profit alert: 50c in, 60c out.

    The model fee of the entry is 0.07 x 0.5 x 0.5 = 0.0175 dollars, the
    exit 0.07 x 0.6 x 0.4 = 0.0168 dollars.  On a direct member both prices
    sit on the $0.0001 grid, so the fee is the model fee itself: 1.75c and
    1.68c.
    """
    row = _row("T1", "momentum", 50, "tp", 10, 1000.0,
               tp_target_cents="60", odds_at_tp="60")
    stats = fee_stats([row])
    direct = stats["direct"]
    assert direct["legs"] == 2
    assert direct["entry_fee_cents"].quantize(Decimal("0.01")) == Decimal("1.75")
    assert direct["exit_fee_cents"].quantize(Decimal("0.01")) == Decimal("1.68")
    assert direct["fee_cents"].quantize(Decimal("0.01")) == Decimal("3.43")
    assert direct["booked_pnl_cents"] == Decimal("10")
    assert direct["net_pnl_cents"].quantize(Decimal("0.01")) == Decimal("6.57")


def test_the_non_direct_member_pays_the_fee_of_the_official_table():
    """
    On a cent account the balance change is a whole cent: 50c + 1.75c is
    51.75c, which leaves the account at 52c - so the fee is 2c.  The same on
    the exit: 60c - 1.68c is 58.32c, which leaves 58c - so the fee is 2c.
    """
    row = _row("T1", "momentum", 50, "tp", 10, 1000.0,
               tp_target_cents="60", odds_at_tp="60")
    non_direct = fee_stats([row])["non_direct"]
    assert non_direct["entry_fee_cents"] == Decimal("2.00")
    assert non_direct["exit_fee_cents"] == Decimal("2.00")
    assert non_direct["fee_cents"] == Decimal("4.00")


def test_the_maker_exit_is_free_on_the_fifteen_minute_series():
    """
    The KX*15M series are not in the "Non-Standard Fees" table, so the maker
    multiplier is 0 and a resting take profit exit costs nothing.
    """
    row = _row("T1", "momentum", 50, "tp", 10, 1000.0,
               tp_target_cents="60", odds_at_tp="60")
    stats = fee_stats([row])
    assert stats["direct_maker_exit"]["exit_fee_cents"] == Decimal("0")
    assert stats["direct_maker_exit"]["fee_cents"] == stats["direct"]["entry_fee_cents"]


def test_the_observed_price_is_used_when_it_is_asked_for():
    """
    The target price is the optimistic bound of the journal; the ask the bot
    saw is the price a taker would have paid.
    """
    row = _row("T1", "momentum", 50, "tp", 10, 1000.0,
               tp_target_cents="60", odds_at_tp="58")
    target = fee_stats([row], source="target")["direct"]
    observed = fee_stats([row], source="observed")["direct"]
    assert target["exit_fee_cents"] != observed["exit_fee_cents"]
    # 58c: the model fee is 0.07 x 0.58 x 0.42 = 0.017052 dollars, but the
    # proceeds are floored onto the $0.0001 grid, so the fee is 0.0171.
    assert observed["exit_fee_cents"].quantize(Decimal("0.0001")) == Decimal("1.71")


def test_an_open_alert_has_no_fee():
    """An alert that is still open has not been traded yet."""
    rows = [
        _row("T1", "momentum", 50, "", None, 1000.0),
        _row("T2", "momentum", 50, "loss", -50, 1001.0),
    ]
    assert len(closed_rows(rows)) == 1
    stats = fee_stats(rows)["direct"]
    assert stats["closed"] == 1
    assert stats["legs"] == 1


def test_the_block_names_the_models_and_the_caveats():
    """The block has to say what it is measuring."""
    rows = [_row("T1", "momentum", 50, "tp", 10, 1000.0,
                 tp_target_cents="60", odds_at_tp="60")]
    text = "\n".join(format_fee_block(rows))
    assert "direct member" in text
    assert "non-direct member" in text
    assert "slippage" in text
    assert "order book depth" in text


def test_the_json_output_carries_the_fees_only_when_asked_for(tmp_path, capsys):
    """The JSON stays the same without the flag."""
    import json

    path = _journal(
        tmp_path,
        [_row("T1", "momentum", 50, "tp", 10, 1000.0,
              tp_target_cents="60", odds_at_tp="60")],
    )
    main([str(path), "--json"])
    plain = json.loads(capsys.readouterr().out)
    assert "fees" not in plain
    main([str(path), "--json", "--fees"])
    with_fee = json.loads(capsys.readouterr().out)
    assert with_fee["fees"]["direct"]["fee_cents"] == "3.4300"
