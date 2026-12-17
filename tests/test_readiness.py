"""The readiness gate (P0-5).

The gate fails closed: while any P0 item is open, ``python -m k15m.readiness``
exits non-zero.  The status of the items that can be checked against the
repository is derived from the repository, not asserted in a test.
"""

from __future__ import annotations

from pathlib import Path

from k15m import readiness
from k15m.readiness import CLOSED, OPEN


def test_the_bot_is_not_ready_for_real_orders():
    report = readiness.evaluate()
    assert report["ready"] is False
    assert report["open"] >= 1


def test_the_open_items_are_named():
    report = readiness.evaluate()
    assert "P0-1" in report["open_ids"]
    assert "P0-5" in report["open_ids"]


def test_the_take_profit_is_still_a_model_fill():
    # P0-1 can only be closed when the recorder writes the depth of the
    # book.  It does not, so the item is open.
    item = _item("P0-1")
    assert item["status"] == OPEN
    assert readiness.recorder_writes_depth() is False
    assert readiness.journal_has_depth_column() is False


def test_the_fee_model_is_implemented():
    item = _item("P0-3")
    assert item["status"] == CLOSED
    assert readiness.fee_model_exists() is True


def test_taking_it_live_needs_an_order_path():
    # P0-5 is not a defect that can be fixed, it is a project.
    item = _item("P0-5")
    assert item["status"] == OPEN
    names = [req.name for req in readiness.LIVE_TRADING_REQUIREMENTS]
    assert "order placement" in names
    assert "fill confirmation" in names
    assert "funds and margin" in names
    assert "a sandbox run" in names


def test_the_client_still_refuses_every_trading_endpoint():
    assert readiness.trading_endpoints_are_refused() is True


def test_the_shipped_configuration_has_the_decided_limits():
    """
    P0-4 was decided on 2026-12-17: the numbers are in config.yaml.

    They were measured on 366 closed alerts over 6 trading days - that is
    what the README and the plan document say, and this test keeps the
    configuration from drifting away from that decision.
    """
    limits = readiness.risk_limits()
    assert limits["max_trade_cents"] == 40
    assert limits["max_open_exposure_cents"] == 40
    assert limits["max_total_exposure_cents"] == 100
    assert limits["max_daily_loss_cents"] == 150
    assert limits["max_daily_alerts"] == 100


def test_the_risk_item_is_closed_once_the_limits_have_numbers():
    item = _item("P0-4")
    assert item["status"] == CLOSED
    assert "the limits that are on" in item["evidence"]
    assert "IN-SAMPLE" in item["caveat"]


def test_a_partially_configured_risk_item_stays_open(tmp_path):
    """
    One number is not a risk control.

    The item is only closed when every limit that was decided has a number,
    so a configuration that lost one of them must not be reported as done.
    """
    import yaml

    from k15m.config import Config

    source = Path(__file__).resolve().parents[1] / "config.yaml"
    raw = yaml.safe_load(source.read_text(encoding="utf-8"))
    raw["risk"] = dict(raw.get("risk", {}) or {})
    raw["risk"].pop("max_daily_loss_cents", None)
    partial = tmp_path / "config.yaml"
    partial.write_text(yaml.safe_dump(raw), encoding="utf-8")

    report = readiness.evaluate(config_path=partial)
    item = next(item for item in report["items"] if item["id"] == "P0-4")

    assert item["status"] == OPEN
    assert "max_daily_loss_cents" in item["evidence"]
    assert "P0-4" in report["open_ids"]

    # The shipped configuration is complete, so it is closed.
    shipped = readiness.evaluate()
    shipped_item = next(item for item in shipped["items"] if item["id"] == "P0-4")
    assert shipped_item["status"] == CLOSED
    assert Config is not None


def test_the_report_names_the_open_items():
    report = readiness.evaluate()
    lines = readiness.format_report(report)
    assert any("P0-1" in line for line in lines)
    assert any("VERDICT: not ready" in line for line in lines)


def test_the_cli_fails_while_an_item_is_open(capsys):
    code = readiness.main([])
    assert code == 1
    assert "VERDICT: not ready" in capsys.readouterr().out


def test_the_cli_can_print_json(capsys):
    import json

    assert readiness.main(["--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ready"] is False
    assert payload["items"]


def _item(item_id: str):
    report = readiness.evaluate()
    for item in report["items"]:
        if item["id"] == item_id:
            return item
    raise AssertionError(f"{item_id} is not in the report")
