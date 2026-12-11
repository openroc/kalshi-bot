"""The rotating log file (used when Telegram is not configured yet)."""

from __future__ import annotations

import logging

from k15m.main import _setup_logging


def test_log_file_receives_the_records(tmp_path):
    target = tmp_path / "nested" / "bot.log"

    _setup_logging("INFO", str(target), max_bytes=1024, backups=1)

    logging.getLogger("k15m.test").info("hello from the bot")

    for handler in list(logging.getLogger().handlers):
        if isinstance(handler, logging.FileHandler):
            handler.flush()

    assert target.exists()
    assert "hello from the bot" in target.read_text(encoding="utf-8")

    # Leave the root logger as we found it.
    for handler in list(logging.getLogger().handlers):
        if isinstance(handler, logging.FileHandler):
            logging.getLogger().removeHandler(handler)
            handler.close()


def test_without_a_log_file_only_the_console_is_used(tmp_path):
    before = len(logging.getLogger().handlers)

    _setup_logging("INFO", None)

    assert len(logging.getLogger().handlers) == before
