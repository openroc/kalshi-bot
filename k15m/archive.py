"""
Archive the alert journal: split it into an old era and a new one.

Why
---
The bot's behaviour changes over time (a new take profit, new filters, new
assets).  Once the rules change, the P/L of the alerts recorded *before* the
change is no longer comparable with the P/L after it - the dip alerts of the
old era had no take profit at all, so their -47c says nothing about the new
5c rule.

The journal format itself must not change (21 columns, one row per alert),
so the separation happens in the *files*:

* the rows before the cut-off go into ``logs/archive/alerts-<label>.csv`` -
  a normal journal file with the same columns, so every tool that reads a
  journal (report, reconciliation, dip tuner) can read it as well;
* the live journal keeps the rows from the new era only and the bot appends
  to it from then on;
* a small ``.meta.txt`` sidecar next to the archive records what was moved
  and when, so the file explains itself later.

Safety
------
* the archive file is written **before** the live journal is touched, so a
  crash can never lose rows;
* the live journal is replaced atomically (write a copy, then ``os.replace``)
  and only after its content is re-checked - if the bot appended a row in
  between, the archive is aborted and nothing is moved;
* rows that are still open (no outcome booked yet) are kept in the live
  journal unless ``keep_open`` is asked for explicitly, because the running
  bot still owns their state;
* this tool never talks to Kalshi and never trades - it only moves text
  between two local CSV files.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from k15m.logbook import HEADERS  # noqa: E402


# ----------------------------------------------------------------- helpers
def parse_ts(value: Any) -> Optional[float]:
    """
    Parse a timestamp: epoch seconds (as in the journal) or an ISO string.

    "2026-12-12T17:50", "2026-12-12 17:50:00" and "1797067800" all work.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    from datetime import datetime

    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).timestamp()
        except ValueError:
            continue
        except (OSError, OverflowError):
            # Windows cannot turn pre-1970 dates into a timestamp.
            return None
    return None


def row_ts(row: Dict[str, str]) -> Optional[float]:
    """The alert timestamp of a journal row."""
    ts = parse_ts(row.get("alert_ts"))
    if ts is not None:
        return ts
    return parse_ts(row.get("alert_ts_iso"))


def read_rows(path: str | os.PathLike) -> List[Dict[str, str]]:
    """All rows of a journal (empty list when the file does not exist)."""
    file_path = Path(path)
    if not file_path.exists():
        return []
    with file_path.open("r", newline="", encoding="utf-8-sig") as fh:
        return [dict(row) for row in csv.DictReader(fh)]


def file_digest(path: Path) -> str:
    """SHA-256 of a file - used to detect a journal that changed meanwhile."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_closed(row: Dict[str, str]) -> bool:
    """A row with a booked outcome (tp / win / loss)."""
    return str(row.get("outcome", "") or "").strip().lower() in ("tp", "win", "loss")


def split_rows(
    rows: List[Dict[str, str]],
    before_ts: float,
    keep_open: bool = False,
) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
    """
    Split the rows into (old, kept).

    ``old``  - the rows of the previous era (alert before the cut-off).
    ``kept`` - the rows that stay in the live journal.

    With ``keep_open`` the still-open rows stay in the live journal, because
    the running bot owns their state and will book them later.
    """
    old: List[Dict[str, str]] = []
    kept: List[Dict[str, str]] = []
    for row in rows:
        ts = row_ts(row)
        is_old = ts is not None and ts < before_ts
        if is_old and (keep_open or is_closed(row)):
            old.append(row)
        else:
            kept.append(row)
    return old, kept


def _atomic_write(path: Path, content: str) -> None:
    """Write a file atomically (retry - Windows can hold a sharing lock)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as fh:
        fh.write(content)
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.05 * (attempt + 1))


def write_journal(path: Path, rows: List[Dict[str, str]]) -> None:
    """Write rows in the standard journal format (same 21 columns)."""
    buffer = []
    writer = csv.DictWriter(_Sink(buffer), fieldnames=HEADERS, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({key: row.get(key, "") for key in HEADERS})
    _atomic_write(path, "".join(buffer))


class _Sink:
    """Minimal file-like object that collects csv output in memory."""

    def __init__(self, buffer: List[str]) -> None:
        self._buffer = buffer

    def write(self, text: str) -> int:
        self._buffer.append(text)
        return len(text)


def _fmt_pnl(rows: List[Dict[str, str]]) -> str:
    total = 0.0
    closed = 0
    for row in rows:
        outcome = str(row.get("outcome", "") or "").strip().lower()
        if outcome not in ("tp", "win", "loss"):
            continue
        try:
            total += float(row.get("pnl_cents") or 0)
            closed += 1
        except ValueError:
            continue
    return f"{total:+.0f}c over {closed} closed alerts"


def _meta_text(
    source: Path,
    archive: Path,
    before_ts: float,
    old: List[Dict[str, str]],
    kept: List[Dict[str, str]],
) -> str:
    from datetime import datetime

    stamp = datetime.fromtimestamp(before_ts).strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        "Archive of the Kalshi 15-minute alert journal",
        "",
        f"source journal : {source}",
        f"archived to    : {archive}",
        f"cut-off        : alerts before {stamp} (epoch {before_ts:.3f})",
        f"archived rows  : {len(old)}",
        f"kept in place  : {len(kept)}",
        f"archived P/L   : {_fmt_pnl(old)}",
        "",
        "The archive has the same 21 columns as the live journal, so every",
        "read-only tool (report, reconciliation, dip tuner) can read it:",
        "",
        "    python scripts/report_pnl.py logs/archive/" + archive.name,
        "",
        "The rows are copied verbatim - the journal format never changed.",
        "P/L is paper P/L of one contract per alert, without fees or slippage.",
    ]
    return "\n".join(lines) + "\n"


def archive_journal(
    logbook: str | os.PathLike,
    before_ts: float,
    archive_dir: Optional[str | os.PathLike] = None,
    label: Optional[str] = None,
    keep_open: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    Move the old rows of the journal into an archive file.

    Returns a summary dict: what was archived, what was kept and where.
    """
    source = Path(logbook)
    if not source.exists():
        raise FileNotFoundError(f"journal not found: {source}")

    rows = read_rows(source)
    old, kept = split_rows(rows, before_ts, keep_open=keep_open)
    if not old:
        return {
            "archived": 0, "kept": len(kept), "archive": None, "meta": None,
            "skipped": True,
        }

    stamp = time.strftime("%Y%m%d-%H%M", time.localtime(before_ts))
    name = label or f"alerts-legacy-through-{stamp}"
    archive_dir = Path(archive_dir) if archive_dir else source.parent / "archive"
    archive_path = archive_dir / f"{name}.csv"
    meta_path = archive_dir / f"{name}.csv.meta.txt"

    if archive_path.exists():
        raise FileExistsError(f"archive already exists: {archive_path}")

    if dry_run:
        return {
            "archived": len(old), "kept": len(kept), "archive": archive_path,
            "meta": meta_path, "skipped": False, "dry_run": True,
        }

    digest_before = file_digest(source)

    # 1) the archive first - if this fails, nothing is lost.
    write_journal(archive_path, old)
    _atomic_write(meta_path, _meta_text(source, archive_path, before_ts, old, kept))

    # 2) only now the live journal is replaced.  If the bot appended a row
    #    in the meantime the content changed and we bail out.
    if file_digest(source) != digest_before:
        raise RuntimeError(
            f"the journal changed while archiving ({source}) - nothing was "
            f"moved, the archive copy is in {archive_path}"
        )
    write_journal(source, kept)

    return {
        "archived": len(old), "kept": len(kept), "archive": archive_path,
        "meta": meta_path, "skipped": False, "dry_run": False,
    }


# --------------------------------------------------------------------- cli
def archive_previous_run(
    logbook: str | os.PathLike,
    archive_dir: Optional[str | os.PathLike] = None,
    label: Optional[str] = None,
    include_open: bool = True,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Archive everything the previous run left in the journal.

    This is what the bot does when it starts: the rows of the last run move
    into ``logs/archive/`` and the live journal begins again with an empty
    header.  The report of the running bot then shows the alerts of *this*
    run only - the older rows live in their own archive file, which has the
    same 21 columns and can be read by every read-only tool.

    ``include_open`` decides what happens to the alerts that were still open
    when the bot stopped:

    * ``True``  - they move into the archive as well.  The report stays
      completely free of the previous run, but those contracts are never
      settled by the bot.
    * ``False`` - they stay in the live journal and the bot re-adopts them
      after the restart (see ``k15m.reclaim``), so they are settled as usual.

    Returns the summary of ``archive_journal`` plus the number of rows that
    were still open.
    """
    source = Path(logbook)
    if not source.exists():
        return {
            "archived": 0, "kept": 0, "open": 0, "archive": None, "meta": None,
            "skipped": True,
        }

    before_ts = now if now is not None else time.time()
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(before_ts))
    name = label or f"alerts-through-{stamp}"

    rows = read_rows(source)
    open_rows = [row for row in rows if not is_closed(row)]

    result = archive_journal(
        source,
        before_ts,
        archive_dir=archive_dir,
        label=name,
        keep_open=include_open,
    )
    result["open"] = len(open_rows)
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Split the alert journal: old rows to an archive, new rows stay.")
    parser.add_argument("--logbook", default="logs/alerts.csv", help="journal to split")
    parser.add_argument("--before", required=True,
                        help="cut-off: alerts before this timestamp are archived "
                             "(ISO like 2026-12-12T17:50 or epoch seconds)")
    parser.add_argument("--archive-dir", default=None,
                        help="where to put the archive (default: <journal dir>/archive)")
    parser.add_argument("--label", default=None, help="file name stem of the archive")
    parser.add_argument("--keep-open", action="store_true",
                        help="move the still-open alerts into the archive as well "
                             "(by default they stay in the live journal)")
    parser.add_argument("--dry-run", action="store_true", help="only show what would happen")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    before_ts = parse_ts(args.before)
    if before_ts is None:
        print(f"cannot parse the cut-off {args.before!r}", file=sys.stderr)
        return 2
    try:
        result = archive_journal(
            args.logbook, before_ts, archive_dir=args.archive_dir,
            label=args.label, keep_open=args.keep_open, dry_run=args.dry_run,
        )
    except (FileNotFoundError, FileExistsError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if result.get("skipped"):
        print("no rows before the cut-off - nothing to archive")
        return 0
    verb = "would archive" if result.get("dry_run") else "archived"
    print(f"{verb} {result['archived']} rows -> {result['archive']}")
    print(f"kept {result['kept']} rows in {args.logbook}")
    if result.get("meta"):
        print(f"wrote {result['meta']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
