"""
The machine-local overlay of config.yaml (P1-6).

config.yaml is shared by every box, so the things that are only true on
one machine - its name, the shared directory of the de-duplication -
cannot live in it.  A file ``config.local.yaml`` next to it is merged on
top.  It is in .gitignore and stays on the machine.
"""

from __future__ import annotations

from pathlib import Path

from k15m.config import Config


def _write(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


def test_without_the_overlay_the_config_is_the_plain_file(tmp_path):
    base = tmp_path / "config.yaml"
    _write(base, "node:\n  id: ''\ndedup:\n  enabled: false\n")
    config = Config.load(str(base))
    assert config.get("node.id") == ""
    assert config.get("dedup.enabled") is False


def test_the_overlay_wins_over_the_shared_file(tmp_path):
    base = tmp_path / "config.yaml"
    _write(base, "node:\n  id: ''\ndedup:\n  enabled: false\n  directory: ''\n")
    _write(tmp_path / "config.local.yaml",
           "node:\n  id: 'mac-13'\ndedup:\n  enabled: true\n  directory: '/tmp/k15m-dedup'\n")
    config = Config.load(str(base))
    assert config.get("node.id") == "mac-13"
    assert config.get("dedup.enabled") is True
    assert config.get("dedup.directory") == "/tmp/k15m-dedup"


def test_the_overlay_keeps_the_keys_it_does_not_mention(tmp_path):
    base = tmp_path / "config.yaml"
    _write(base, "logging:\n  log_max_mb: 5\n  log_backups: 3\n")
    _write(tmp_path / "config.local.yaml", "logging:\n  log_max_mb: 9\n")
    config = Config.load(str(base))
    assert config.get("logging.log_max_mb") == 9
    assert config.get("logging.log_backups") == 3


def test_a_broken_overlay_is_reported(tmp_path):
    base = tmp_path / "config.yaml"
    _write(base, "logging: {}\n")
    _write(tmp_path / "config.local.yaml", "logging: [this is not a mapping\n")
    try:
        Config.load(str(base))
    except ValueError as exc:
        assert "config.local.yaml" in str(exc)
    else:  # pragma: no cover - the overlay must not be ignored silently
        raise AssertionError("a broken overlay must be reported")


def test_the_shared_file_can_be_read_without_the_overlay(tmp_path):
    """
    The tests describe the shipped configuration.

    A box that wrote a ``config.local.yaml`` next to it must not change
    what the shared file says - otherwise the test suite would answer a
    different question on every machine.
    """
    base = tmp_path / "config.yaml"
    _write(base, "node:\n  id: ''\ndedup:\n  enabled: false\n")
    _write(tmp_path / "config.local.yaml",
           "node:\n  id: 'mac-13'\ndedup:\n  enabled: true\n")
    config = Config.load(str(base), use_local_overlay=False)
    assert config.get("node.id") == ""
    assert config.get("dedup.enabled") is False
    # The overlay itself still works when it is asked for.
    overlaid = Config.load(str(base))
    assert overlaid.get("node.id") == "mac-13"
    assert overlaid.get("dedup.enabled") is True
