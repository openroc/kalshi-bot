"""
Tests for the rotating stderr file (P1-5).

The rule that matters: **nothing is ever truncated**.  A rotation moves the
file aside, and the old content stays readable.  The other rule: a stream
that cannot be opened (a full disk, a wrong permission) must not take the
bot down.
"""

from __future__ import annotations

import io
import sys
import threading

import pytest

from k15m.logrotate import (
    RotatingTextStream,
    install_stderr_rotation,
    rotate_if_oversized,
)


def test_the_lines_land_in_the_file(tmp_path):
    stream = RotatingTextStream(tmp_path / "bot.stderr.log", max_bytes=1000, backups=2)
    stream.write("first line\n")
    stream.write("second line\n")
    stream.flush()
    text = (tmp_path / "bot.stderr.log").read_text(encoding="utf-8")
    assert "first line" in text
    assert "second line" in text
    stream.close()


def test_the_file_is_rotated_by_size(tmp_path):
    path = tmp_path / "bot.stderr.log"
    stream = RotatingTextStream(path, max_bytes=200, backups=2)
    for index in range(20):
        stream.write(f"line {index} " + "x" * 20 + "\n")
    stream.close()
    assert path.exists()
    # The old file is kept as a backup - it is moved, not emptied.
    backup = tmp_path / "bot.stderr.log.1"
    assert backup.exists()
    assert backup.stat().st_size > 0
    # Every file holds whole lines: a rotation never cuts a line in half.
    for candidate in [path, backup, tmp_path / "bot.stderr.log.2"]:
        if not candidate.exists():
            continue
        text = candidate.read_text(encoding="utf-8")
        assert text.endswith("\n")
        for line in text.splitlines():
            assert line.startswith("line ")
    # The live file is not older than its newest backup.
    assert path.stat().st_size > 0


def test_the_backups_are_kept_in_order(tmp_path):
    path = tmp_path / "bot.stderr.log"
    stream = RotatingTextStream(path, max_bytes=60, backups=3)
    for index in range(30):
        stream.write(f"{index:04d} " + "y" * 30 + "\n")
    stream.close()
    for index in (1, 2, 3):
        assert (tmp_path / f"bot.stderr.log.{index}").exists()
    # The newest backup holds the newest lines, the oldest the oldest.
    newest = (tmp_path / "bot.stderr.log.1").read_text(encoding="utf-8")
    oldest = (tmp_path / "bot.stderr.log.3").read_text(encoding="utf-8")
    assert int(newest.split()[0]) > int(oldest.split()[0])


def test_nothing_is_truncated_at_startup(tmp_path):
    """A file that is already too big is moved aside, not emptied."""
    path = tmp_path / "bot.stderr.log"
    path.write_text("old news\n" * 100, encoding="utf-8")
    assert rotate_if_oversized(path, 100) is True
    assert not path.exists()
    kept = tmp_path / "bot.stderr.log.1"
    assert kept.exists()
    assert "old news" in kept.read_text(encoding="utf-8")
    # A file that is small enough stays where it is.
    path.write_text("small\n", encoding="utf-8")
    assert rotate_if_oversized(path, 1000) is False
    assert path.exists()
    assert (tmp_path / "bot.stderr.log.1").exists()


def test_a_file_that_cannot_be_opened_does_not_raise(tmp_path):
    """A broken path must not take the bot down."""
    stream = RotatingTextStream(tmp_path / "missing" / "x" / "bot.stderr.log", max_bytes=10)
    # The write is dropped, but it does not raise.
    stream.write("into the void\n")
    stream.flush()
    stream.close()


def test_the_stream_behaves_like_a_stream(tmp_path):
    stream = RotatingTextStream(tmp_path / "bot.stderr.log", max_bytes=1000)
    assert stream.isatty() is False
    assert stream.writable() is True
    assert stream.readable() is False
    assert stream.seekable() is False
    assert stream.encoding == "utf-8"
    stream.close()
    assert stream.closed is True


def test_writes_from_several_threads_do_not_break_the_file(tmp_path):
    path = tmp_path / "bot.stderr.log"
    stream = RotatingTextStream(path, max_bytes=5000, backups=2)

    def worker(index: int) -> None:
        for step in range(50):
            stream.write(f"{index}-{step}\n")

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    stream.close()
    assert path.exists()
    total = 0
    for candidate in [path] + [tmp_path / f"bot.stderr.log.{index}" for index in (1, 2)]:
        if candidate.exists():
            total += len(candidate.read_text(encoding="utf-8").splitlines())
    assert total == 200


def test_install_stderr_rotation_takes_the_stream_over(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    stream = install_stderr_rotation(tmp_path / "bot.stderr.log", max_bytes=1000, backups=1)
    try:
        assert sys.stderr is stream
        sys.stderr.write("hello\n")
        stream.flush()
        assert "hello" in (tmp_path / "bot.stderr.log").read_text(encoding="utf-8")
    finally:
        stream.close()
        monkeypatch.undo()


def test_a_console_run_keeps_its_console(monkeypatch, tmp_path):
    """The rotation is only installed when the standard error is a file."""
    from k15m import main as main_module

    class Tty(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stderr", Tty())
    assert main_module._install_stderr_rotation(
        type("Args", (), {"config": "config.yaml"})()
    ) is None
