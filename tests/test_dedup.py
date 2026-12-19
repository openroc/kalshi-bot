"""
Tests for the de-duplication of the two boxes (P1-6).

The rules that matter:

* it is **off by default**,
* the **first** machine wins and the second one stays quiet,
* it **fails open**: an unreachable shared place never silences a signal,
* the claim is per **contract**, and it **expires**.
"""

from __future__ import annotations

import os
import threading
import time

import pytest

from k15m.dedup import (
    DedupResult,
    FileClaimStore,
    SshClaimStore,
    build_dedup,
    claim_key,
)


class FakeConfig:
    def __init__(self, **values):
        self.values = values

    def get(self, path, default=None):
        if path in self.values:
            return self.values[path]
        node = self.values
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node


# ------------------------------------------------------------- the defaults
def test_it_is_off_by_default():
    assert build_dedup(FakeConfig()) is None
    assert build_dedup(None) is None
    assert build_dedup(FakeConfig(**{"dedup.enabled": False})) is None
    assert build_dedup(FakeConfig(**{"dedup.enabled": "false"})) is None


def test_a_broken_configuration_keeps_it_off():
    assert build_dedup(FakeConfig(**{"dedup.enabled": True})) is None          # no directory
    assert build_dedup(FakeConfig(**{"dedup.enabled": True,
                                     "dedup.directory": "/tmp/x",
                                     "dedup.backend": "carrier-pigeon"})) is None


def test_the_file_backend_is_built():
    store = build_dedup(FakeConfig(**{"dedup.enabled": True,
                                       "dedup.directory": "/tmp/k15m-dedup",
                                       "dedup.backend": "file"}))
    assert isinstance(store, FileClaimStore)


def test_the_ssh_backend_is_built():
    store = build_dedup(FakeConfig(**{"dedup.enabled": True,
                                       "dedup.directory": "/tmp/k15m-dedup",
                                       "dedup.backend": "ssh",
                                       "dedup.host": "mac13"}))
    assert isinstance(store, SshClaimStore)
    assert store.host == "mac13"


# ---------------------------------------------------------- the file backend
def test_the_first_machine_wins(tmp_path):
    store = FileClaimStore(tmp_path / "claims", ttl_s=900, node_id="win")
    first = store.claim("KXETH15M-26DEC191200-00")
    assert first.claimed is True
    second = FileClaimStore(tmp_path / "claims", ttl_s=900, node_id="mac13").claim(
        "KXETH15M-26DEC191200-00"
    )
    assert second.claimed is False
    assert "already alerted" in second.reason


def test_the_claim_is_per_contract_not_per_setup(tmp_path):
    """Two setups of one contract are one signal."""
    store = FileClaimStore(tmp_path / "claims", ttl_s=900)
    assert store.claim("KXETH15M-26DEC191200-00").claimed is True
    assert store.claim("KXETH15M-26DEC191200-00").claimed is False


def test_another_contract_is_not_blocked(tmp_path):
    store = FileClaimStore(tmp_path / "claims", ttl_s=900)
    assert store.claim("KXETH15M-26DEC191200-00").claimed is True
    assert store.claim("KXETH15M-26DEC191300-00").claimed is True


def test_an_old_claim_does_not_silence_any_more(tmp_path):
    store = FileClaimStore(tmp_path / "claims", ttl_s=1)
    assert store.claim("KXETH15M-26DEC191200-00").claimed is True
    time.sleep(1.1)
    assert store.claim("KXETH15M-26DEC191200-00").claimed is True


def test_two_machines_at_the_same_time_only_one_wins(tmp_path):
    """The claim is atomic: one of them gets it, the other one does not."""
    directory = tmp_path / "claims"
    results = []
    barrier = threading.Barrier(6)

    def claim(index: int) -> None:
        store = FileClaimStore(directory, ttl_s=900, node_id=f"node{index}")
        barrier.wait()
        results.append(store.claim("KXETH15M-26DEC191200-00").claimed)

    threads = [threading.Thread(target=claim, args=(index,)) for index in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count(True) == 1
    assert results.count(False) == 5


def test_a_directory_that_cannot_be_used_fails_open(tmp_path):
    """A broken shared place must never silence the trader."""
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    store = FileClaimStore(blocker / "claims", ttl_s=900)
    result = store.claim("KXETH15M-26DEC191200-00")
    assert result.claimed is True
    assert "goes through" in result.reason


def test_the_claim_key_is_safe():
    key = claim_key("KXETH15M-26DEC191200-00; rm -rf /")
    assert "/" not in key
    assert ";" not in key
    assert key == claim_key("KXETH15M-26DEC191200-00; rm -rf /")


# ---------------------------------------------------------- the ssh backend
def test_the_ssh_backend_asks_the_other_machine(tmp_path):
    seen = {}

    def runner(command):
        seen["command"] = list(command)
        return 0, "claimed\n", ""

    store = SshClaimStore("mac13", "/tmp/k15m-dedup", ttl_s=900,
                          node_id="win", script="/repo/scripts/claim_alert.py",
                          runner=runner)
    result = store.claim("KXETH15M-26DEC191200-00")
    assert result.claimed is True
    command = seen["command"]
    assert command[0] == "ssh"
    assert "mac13" in command
    # The key travels in the remote command, quoted.
    assert "claim_alert.py" in command[-1]
    # The **raw** key travels: the machine that holds the directory builds
    # the claim name itself.  A key that is hashed here as well would be
    # hashed twice and the two machines would never see each other.
    assert "KXETH15M-26DEC191200-00" in command[-1]
    assert claim_key("KXETH15M-26DEC191200-00") not in command[-1]


def test_the_ssh_backend_runs_the_script_in_the_remote_directory():
    """A relative script path only resolves when the remote directory is named."""
    seen = {}

    def runner(command):
        seen["command"] = list(command)
        return 0, "claimed\n", ""

    store = SshClaimStore("mac13", "/tmp/k15m-dedup", runner=runner,
                          script="scripts/claim_alert.py",
                          remote_cwd="/Users/roc/code/kalshi-alerts")
    result = store.claim("KXETH15M-26DEC191200-00")
    assert result.claimed is True
    remote = seen["command"][-1]
    assert remote.startswith("cd ")
    assert "/Users/roc/code/kalshi-alerts" in remote
    assert "scripts/claim_alert.py" in remote


def test_the_ssh_backend_uses_its_own_timeout(monkeypatch):
    """The configured timeout reaches ssh instead of a fixed one."""
    from k15m import dedup

    seen = {}

    class FakeCompleted:
        returncode = 0
        stdout = "claimed\n"
        stderr = ""

    def fake_run(command, **kwargs):
        seen.update(kwargs)
        return FakeCompleted()

    monkeypatch.setattr(dedup.subprocess, "run", fake_run)
    store = SshClaimStore("mac13", "/tmp/k15m-dedup", timeout_s=7)
    result = store.claim("KXETH15M-26DEC191200-00")
    assert result.claimed is True
    assert seen["timeout"] == 7


def test_the_ssh_backend_honours_a_duplicate(tmp_path):
    def runner(command):
        return 0, "duplicate\n", ""

    store = SshClaimStore("mac13", "/tmp/k15m-dedup", runner=runner)
    result = store.claim("KXETH15M-26DEC191200-00")
    assert result.claimed is False
    assert "already alerted" in result.reason


def test_the_ssh_backend_fails_open_when_the_host_is_gone():
    def runner(command):
        raise OSError("no route to host")

    store = SshClaimStore("mac13", "/tmp/k15m-dedup", runner=runner)
    result = store.claim("KXETH15M-26DEC191200-00")
    assert result.claimed is True
    assert "goes through" in result.reason


def test_the_ssh_backend_fails_open_on_a_broken_answer():
    def runner(command):
        return 255, "", "ssh: connect to host mac13 port 22: No route to host"

    store = SshClaimStore("mac13", "/tmp/k15m-dedup", runner=runner)
    result = store.claim("KXETH15M-26DEC191200-00")
    assert result.claimed is True
    assert "goes through" in result.reason


# --------------------------------------- the two backends against each other
def _local_runner(command):
    """Run the "remote" command on this machine - the same script, for real."""
    import subprocess
    import shlex
    import sys

    parts = shlex.split(command[-1])
    completed = subprocess.run(parts, capture_output=True, text=True, check=False)
    return completed.returncode, completed.stdout or "", completed.stderr or ""


def test_the_two_backends_write_the_same_claim_file(tmp_path):
    """
    The ssh backend and the file backend must land on the same claim.

    A key that is hashed on the way to the other machine *and* hashed again
    there gives two different file names: the two machines would never see
    each other's claim and every signal would be alerted twice.
    """
    from pathlib import Path
    import sys

    repo = Path(__file__).resolve().parent.parent
    directory = tmp_path / "claims"
    script = str(repo / "scripts" / "claim_alert.py")

    ssh_store = SshClaimStore("mac13", str(directory), ttl_s=900, node_id="win",
                               python=sys.executable, script=script,
                               runner=_local_runner)
    assert ssh_store.claim("KXETH15M-26DEC191200-00").claimed is True

    # The machine that holds the directory sees the claim of the other one.
    local = FileClaimStore(directory, ttl_s=900, node_id="mac13")
    assert local.claim("KXETH15M-26DEC191200-00").claimed is False

    # Exactly one claim file, named after the key.
    names = sorted(p.name for p in directory.iterdir())
    assert names == [claim_key("KXETH15M-26DEC191200-00") + ".claim"]


def test_the_file_backend_sees_the_claim_of_the_ssh_backend(tmp_path):
    """The other way round: the file backend claims, the ssh one stays quiet."""
    from pathlib import Path
    import sys

    repo = Path(__file__).resolve().parent.parent
    directory = tmp_path / "claims"
    script = str(repo / "scripts" / "claim_alert.py")

    local = FileClaimStore(directory, ttl_s=900, node_id="mac13")
    assert local.claim("KXETH15M-26DEC191200-00").claimed is True

    ssh_store = SshClaimStore("mac13", str(directory), ttl_s=900, node_id="win",
                               python=sys.executable, script=script,
                               runner=_local_runner)
    result = ssh_store.claim("KXETH15M-26DEC191200-00")
    assert result.claimed is False
    assert "already alerted" in result.reason


# ---------------------------------------------------------------- the engine
class FakeTelegram:
    def __init__(self) -> None:
        self.messages = []

    async def send(self, text: str, chat_id=None) -> bool:
        self.messages.append(text)
        return True


def _engine(config, tmp_path, dedup):
    from conftest import series_from
    from k15m.engine import Engine
    from k15m.kalshi import Contract
    from k15m.logbook import Logbook
    from k15m.settings_store import SettingsStore

    now, close_time = 1500.0, 1900.0
    contract = Contract(
        ticker="KXGOLD15M-26DEC091200-15",
        event_ticker="KXGOLD15M-26DEC091200",
        series_ticker="KXGOLD15M",
        target_price=2651.0,
        open_time=close_time - 900.0,
        close_time=close_time,
        yes_bid=8,
        yes_ask=10,
        no_bid=90,
        no_ask=92,
        volume=500,
    )
    telegram = FakeTelegram()
    engine = Engine(
        config=config,
        settings=SettingsStore(tmp_path / "settings.json"),
        telegram=telegram,
        logbook=Logbook(tmp_path / "alerts.csv"),
        contracts={"gold": contract},
        series={"gold": series_from([(now - 120, 2645.0), (now - 30, 2646.0), (now, 2650.0)])},
        clock=lambda: now,
        dedup=dedup,
    )
    return engine, telegram


def _only_gold_dip(config):
    for name in list(config.raw["assets"]):
        config.raw["assets"][name]["enabled"] = name == "gold"
        for setup in ("dip", "momentum", "fade"):
            config.raw["assets"][name]["setups"].setdefault(setup, {})["enabled"] = (
                setup == "dip" and name == "gold"
            )


def test_the_second_box_stays_quiet(config, tmp_path, monkeypatch):
    """The alert of a contract that the other box already took is not sent."""
    import asyncio

    from k15m.setups import Candidate

    def evaluate(ctx):
        return Candidate(
            asset=ctx.asset,
            setup=ctx.setup,
            direction="YES",
            entry_ask=10,
            max_entry=15,
            take_profit_cents=0,
            target_price=ctx.contract.target_price,
            price_at_alert=ctx.price,
            minutes_left=ctx.minutes_left,
            reasons=["fake"],
        )

    monkeypatch.setattr("k15m.engine.EVALUATORS", {"dip": evaluate})
    _only_gold_dip(config)

    store = FileClaimStore(tmp_path / "claims", ttl_s=900, node_id="mac13")
    # The other box already claimed this contract.
    assert store.claim("KXGOLD15M-26DEC091200-15").claimed is True

    engine, telegram = _engine(config, tmp_path, dedup=store)
    asyncio.run(engine.tick(1500.0))
    assert telegram.messages == []
    # Nothing was journalled either - the signal exists once, on the other box.
    with engine.logbook.path.open("r", newline="", encoding="utf-8") as fh:
        import csv

        assert list(csv.DictReader(fh)) == []


def test_the_first_box_sends_the_alert(config, tmp_path, monkeypatch):
    """The machine that wins the claim sends the alert."""
    import asyncio

    from k15m.setups import Candidate

    def evaluate(ctx):
        return Candidate(
            asset=ctx.asset,
            setup=ctx.setup,
            direction="YES",
            entry_ask=10,
            max_entry=15,
            take_profit_cents=0,
            target_price=ctx.contract.target_price,
            price_at_alert=ctx.price,
            minutes_left=ctx.minutes_left,
            reasons=["fake"],
        )

    monkeypatch.setattr("k15m.engine.EVALUATORS", {"dip": evaluate})
    _only_gold_dip(config)

    store = FileClaimStore(tmp_path / "claims", ttl_s=900, node_id="win")
    engine, telegram = _engine(config, tmp_path, dedup=store)
    asyncio.run(engine.tick(1500.0))
    assert len(telegram.messages) == 1
    with engine.logbook.path.open("r", newline="", encoding="utf-8") as fh:
        import csv

        assert len(list(csv.DictReader(fh))) == 1


def test_without_a_shared_place_nothing_changes(config, tmp_path, monkeypatch):
    """No de-duplication = the bot behaves exactly as before."""
    import asyncio

    from k15m.setups import Candidate

    def evaluate(ctx):
        return Candidate(
            asset=ctx.asset,
            setup=ctx.setup,
            direction="YES",
            entry_ask=10,
            max_entry=15,
            take_profit_cents=0,
            target_price=ctx.contract.target_price,
            price_at_alert=ctx.price,
            minutes_left=ctx.minutes_left,
            reasons=["fake"],
        )

    monkeypatch.setattr("k15m.engine.EVALUATORS", {"dip": evaluate})
    _only_gold_dip(config)

    engine, telegram = _engine(config, tmp_path, dedup=None)
    asyncio.run(engine.tick(1500.0))
    assert len(telegram.messages) == 1
