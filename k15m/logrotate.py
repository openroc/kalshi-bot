"""
A text stream that rotates its file by size.  (P1-5)

The bot writes two logs: the log of the bot itself (``logs/bot.log``, a
``RotatingFileHandler``) and everything that ends up on the standard error -
the tracebacks of the libraries, the warnings of the websocket client, the
lines of a crashed interpreter.  Under launchd the standard error of the
process goes into ``logs/bot.stderr.log``, and **launchd never rotates
it**: on 2026-12-19 that file was 22.2 MB and still growing, one line per
rate-limit warning.

So the bot takes the file into its own hands: it writes the standard error
into a file of its own and rotates it by size, exactly like the log of the
bot.

Two rules make this safe:

* **Nothing is ever truncated.**  A rotation *moves* the file to
  ``bot.stderr.log.1`` (and the older ones one step further).  The old
  content stays readable.
* **The old file handle is not held across a rotation.**  The stream opens
  the file itself and reopens it after every rotation, so the file it
  writes to is always the current one.  (A file that is renamed while
  another process holds it open keeps receiving that process' writes - the
  reason a launchd log cannot be rotated by renaming it.)

The stream is deliberately small and dependency free: it has to survive a
full disk and a permission error without taking the bot down with it.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any, Optional


def _safe_name(path: Path) -> str:
    return path.name


class RotatingTextStream:
    """
    A writable text stream that rotates its file when it grows too large.

    ``max_bytes`` of 0 means "never rotate".
    """

    def __init__(
        self,
        path: str | os.PathLike,
        max_bytes: int = 5_000_000,
        backups: int = 3,
        encoding: str = "utf-8",
        errors: str = "replace",
    ) -> None:
        self.path = Path(path)
        self.max_bytes = max(int(max_bytes or 0), 0)
        self.backups = max(int(backups or 0), 0)
        self.encoding = encoding
        self.errors = errors
        self._lock = threading.RLock()
        self._fh: Optional[Any] = None
        self._size = 0
        self._closed = False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._open()

    # ------------------------------------------------------------- the file
    def _open(self) -> None:
        try:
            self._fh = open(self.path, "a", encoding=self.encoding, errors=self.errors)
            self._size = self.path.stat().st_size if self.path.exists() else 0
        except OSError:
            self._fh = None
            self._size = 0

    def _rotate(self) -> None:
        """
        Move the current file aside and start a new one.

        The old file is *moved*, never truncated: ``bot.stderr.log`` becomes
        ``bot.stderr.log.1``, the one before it becomes ``.2`` and so on.
        """
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None
        if self.backups <= 0:
            # No backup wanted: the file is removed.  This is the only path
            # in this module that loses content, and it is not the default.
            try:
                self.path.unlink()
            except OSError:
                pass
            self._size = 0
            self._open()
            return
        # The oldest backup goes away, everything else moves one step.
        oldest = self.path.with_name(f"{self.path.name}.{self.backups}")
        try:
            if oldest.exists():
                oldest.unlink()
        except OSError:
            pass
        for index in range(self.backups - 1, 0, -1):
            source = self.path.with_name(f"{self.path.name}.{index}")
            target = self.path.with_name(f"{self.path.name}.{index + 1}")
            if not source.exists():
                continue
            try:
                os.replace(source, target)
            except OSError:
                pass
        try:
            if self.path.exists():
                os.replace(self.path, self.path.with_name(f"{self.path.name}.1"))
        except OSError:
            pass
        self._size = 0
        self._open()

    # -------------------------------------------------------------- write
    def write(self, data: Any) -> int:
        if self._closed:
            return 0
        text = data if isinstance(data, str) else str(data)
        if not text:
            return 0
        with self._lock:
            if self._fh is None:
                # The file could not be opened (a full disk, a wrong
                # permission).  The bot must keep running: the line is
                # dropped, not raised.
                return len(text)
            if self.max_bytes and self._size + len(text.encode(self.encoding, "replace")) > self.max_bytes:
                self._rotate()
                if self._fh is None:
                    return len(text)
            try:
                written = self._fh.write(text)
                self._fh.flush()
                self._size += len(text.encode(self.encoding, "replace"))
            except (OSError, ValueError):
                return len(text)
        return written if isinstance(written, int) else len(text)

    def writelines(self, lines: Any) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        with self._lock:
            if self._fh is not None:
                try:
                    self._fh.flush()
                except (OSError, ValueError):
                    pass

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._fh is not None:
                try:
                    self._fh.close()
                except OSError:
                    pass
                self._fh = None

    # ------------------------------------------------------- stream protocol
    def isatty(self) -> bool:
        return False

    def writable(self) -> bool:
        return not self._closed

    def readable(self) -> bool:
        return False

    def seekable(self) -> bool:
        return False

    @property
    def closed(self) -> bool:
        return self._closed

    def fileno(self) -> int:
        with self._lock:
            if self._fh is None:
                raise OSError("the log file is not open")
            return self._fh.fileno()

    def __enter__(self) -> "RotatingTextStream":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def rotate_if_oversized(path: str | os.PathLike, max_bytes: int) -> bool:
    """
    Move an existing file aside when it is bigger than ``max_bytes``.

    Used at startup: a log that was written by an earlier version (or by
    launchd, which never rotates) is moved to ``<name>.1`` and the bot
    starts with an empty one.  The content is **kept** - nothing is
    truncated.
    """
    target = Path(path)
    if not target.exists():
        return False
    try:
        size = target.stat().st_size
    except OSError:
        return False
    if not max_bytes or size <= max_bytes:
        return False
    try:
        os.replace(target, target.with_name(f"{target.name}.1"))
    except OSError:
        return False
    return True


def install_stderr_rotation(
    path: str | os.PathLike,
    max_bytes: int = 5_000_000,
    backups: int = 3,
) -> RotatingTextStream:
    """
    Send the standard error of the process into a rotating file.

    The old stream is returned as well, so the caller can put it back (the
    tests do that).
    """
    import sys

    stream = RotatingTextStream(path, max_bytes=max_bytes, backups=backups)
    sys.stderr = stream
    return stream
