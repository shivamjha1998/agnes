"""Copies of Agnes's memory, taken while she is running, and the way back from one.

A snapshot is one self-contained SQLite file: everything the database held at a
single moment, with no -wal or -shm file beside it. Its name carries the UTC time it
was taken and nothing else records that, so renaming a snapshot changes its age.

The terminal client uses this module on machines that have only the client's
dependencies installed, so it sticks to the standard library.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Callable
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from pathlib import Path

log = logging.getLogger("agnes")

STAMP = "%Y%m%dT%H%M%SZ"
NAME = re.compile(r"agnes-(\d{8}T\d{6}Z)(?:-([a-z][a-z-]*))?\.db")
TABLES = ("conversations", "messages", "facts")

KEEP_DAILY = 14
KEEP_MONTHLY = 12
KEEP_LABELLED = 5  # of each label
BEFORE_UPGRADE = "before-upgrade"
CHANGED_NOTHING = 3  # exit status of a restore that failed without touching the database


class BackupError(Exception):
    pass


@dataclass(frozen=True)
class Snapshot:
    path: Path
    taken_at: datetime  # UTC
    label: str = ""  # empty for the routine ones; otherwise the occasion it was taken for


def _open(path: Path, mode: str) -> sqlite3.Connection:
    # By URI, because a plain connect() quietly creates a file that isn't there.
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True)


def _private(path: Path) -> None:
    """Create or empty a file that only its owner can read, before anything is put in it."""
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600))


def _discard(path: Path) -> None:
    # Clearing up after a failure must not raise over the failure being reported.
    with suppress(OSError):
        path.unlink()


def check(path: Path) -> dict[str, int]:
    """How many rows each table holds, once the file is known to be an undamaged Agnes database.

    Raises BackupError if it is damaged or is something else.
    """
    try:
        with closing(_open(path, "ro")) as db:
            verdict = db.execute("PRAGMA integrity_check").fetchone()[0]
            if verdict != "ok":
                raise BackupError(f"{path.name} is damaged ({verdict}).")
            if db.execute("PRAGMA user_version").fetchone()[0] < 1:
                raise BackupError(f"{path.name} is not a copy of Agnes's memory.")
            return {table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in TABLES}
    except sqlite3.Error as exc:
        raise BackupError(f"{path.name} can't be read as a copy of Agnes's memory ({exc}).") from exc


def _copy(database: Path, dest: Path) -> None:
    _private(dest)
    with closing(_open(database, "rw")) as source, closing(sqlite3.connect(dest)) as copy:
        source.backup(copy)
        # The copy inherits the original's write-ahead-log mode, and would then grow
        # -wal and -shm files of its own whenever it was opened.
        copy.execute("PRAGMA journal_mode = DELETE")


def _file(directory: Path, label: str, now: datetime | None, write: Callable[[Path], None]) -> Snapshot:
    """Add a snapshot to a directory. It appears under its name only once written and checked."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    name = f"agnes-{now.strftime(STAMP)}{'-' + label if label else ''}.db"
    partial = directory / f"{name}.partial"
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        write(partial)
        check(partial)
        os.replace(partial, directory / name)
    except (OSError, sqlite3.Error) as exc:
        raise BackupError(f"Could not save a copy of Agnes's memory in {directory} ({exc}).") from exc
    finally:
        _discard(partial)
    return Snapshot(directory / name, now, label)


def take(database: Path, directory: Path, label: str = "", now: datetime | None = None) -> Snapshot:
    """Snapshot a database that may be in use; whoever is using it is not held up."""
    return _file(directory, label, now, lambda partial: _copy(database, partial))


def keep(content: bytes, directory: Path, now: datetime | None = None) -> Snapshot:
    """File a snapshot that arrived as bytes, as one taken at ``now``."""

    def write(partial: Path) -> None:
        _private(partial)
        partial.write_bytes(content)

    return _file(directory, "", now, write)


def snapshots(directory: Path) -> list[Snapshot]:
    """The snapshots in a directory, newest first."""
    found = []
    for path in directory.iterdir() if directory.is_dir() else ():
        match = NAME.fullmatch(path.name)
        if not match:
            continue
        try:
            taken_at = datetime.strptime(match[1], STAMP).replace(tzinfo=timezone.utc)
        except ValueError:  # the right shape but no such date
            continue
        found.append(Snapshot(path, taken_at, match[2] or ""))
    return sorted(found, key=lambda snapshot: snapshot.taken_at, reverse=True)


def surplus(
    found: list[Snapshot], keep_daily: int, keep_monthly: int, tz: tzinfo | None = None
) -> list[Snapshot]:
    """The snapshots the keeping rule has no more use for.

    Of the routine ones, the last of each day is kept for the most recent
    ``keep_daily`` days that have any, and the last of each month for the most recent
    ``keep_monthly`` months. Days and months are those of ``tz``, or of local time
    when it is None. The newest is kept whatever the numbers say. Labelled snapshots
    are counted apart: the newest KEEP_LABELLED of each label stay.
    """
    newest_first = sorted(found, key=lambda snapshot: snapshot.taken_at, reverse=True)
    keeping: set[Path] = set()
    days: set = set()
    months: set = set()
    labelled: dict[str, int] = {}
    for snapshot in newest_first:
        if snapshot.label:
            labelled[snapshot.label] = labelled.get(snapshot.label, 0) + 1
            if labelled[snapshot.label] <= KEEP_LABELLED:
                keeping.add(snapshot.path)
            continue
        local = snapshot.taken_at.astimezone(tz)
        day, month = local.date(), (local.year, local.month)
        if not days:
            keeping.add(snapshot.path)
        if day not in days and len(days) < keep_daily:
            keeping.add(snapshot.path)
        if month not in months and len(months) < keep_monthly:
            keeping.add(snapshot.path)
        days.add(day)
        months.add(month)
    return [snapshot for snapshot in newest_first if snapshot.path not in keeping]


def prune(directory: Path, keep_daily: int, keep_monthly: int, tz: tzinfo | None = None) -> int:
    """Delete the surplus snapshots in a directory; returns how many went."""
    gone = surplus(snapshots(directory), keep_daily, keep_monthly, tz)
    for snapshot in gone:
        snapshot.path.unlink(missing_ok=True)
    return len(gone)


def due(found: list[Snapshot], now: datetime, tz: tzinfo | None = None) -> bool:
    """Whether today, in ``tz`` or local time, has no routine snapshot yet."""
    today = now.astimezone(tz).date()
    return all(snapshot.label or snapshot.taken_at.astimezone(tz).date() != today for snapshot in found)


def restore(snapshot: Path, database: Path, now: datetime | None = None) -> Path | None:
    """Put a snapshot in the database's place; returns where the previous database went.

    Nothing may have the database open, so the server has to be stopped first. The
    previous database is moved, with its -wal and -shm files, into a new
    ``replaced-<UTC time>`` directory beside it, and is never deleted. Returns None
    when there was no database to move. Raises BackupError, leaving the database as
    it was, if the snapshot is damaged or can't be copied into place.
    """
    check(snapshot)
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime(STAMP)
    partial = database.with_name(f"{database.name}.partial")
    aside = database.with_name(f"replaced-{stamp}")
    moved: list[Path] = []
    try:
        database.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _private(partial)
        shutil.copyfile(snapshot, partial)
        check(partial)
        previous = [path for path in (database, Path(f"{database}-wal"), Path(f"{database}-shm")) if path.exists()]
        if previous:
            aside.mkdir(mode=0o700)
        try:
            for path in previous:
                os.replace(path, aside / path.name)
                moved.append(path)
            os.replace(partial, database)
        except OSError:
            # Half a swap would leave her with no memory at all, so undo it.
            for path in moved:
                os.replace(aside / path.name, path)
            if previous:
                aside.rmdir()
            raise
    except OSError as exc:
        raise BackupError(f"Could not put {snapshot.name} in place of {database} ({exc}).") from exc
    finally:
        _discard(partial)
    return aside if moved else None


class Backups:
    """The server's own routine: a snapshot a day, and one before any change of schema."""

    def __init__(self, database: Path, directory: Path, keep_daily: int = KEEP_DAILY, keep_monthly: int = KEEP_MONTHLY):
        self.database = database
        self.directory = directory
        self.keep_daily = keep_daily
        self.keep_monthly = keep_monthly
        self.error: str | None = None  # why the latest attempt failed; None once one succeeds

    def run_if_due(self, now: datetime | None = None) -> Snapshot | None:
        """Take today's snapshot unless there is one already. A failure is recorded, not raised."""
        now = now or datetime.now(timezone.utc)
        try:
            if not due(snapshots(self.directory), now):
                return None
            snapshot = take(self.database, self.directory, now=now)
            prune(self.directory, self.keep_daily, self.keep_monthly)
        except (BackupError, OSError) as exc:
            self.error = str(exc)
            log.error("backup failed: %s", exc)
            return None
        self.error = None
        log.info("backed up to %s", snapshot.path.name)
        return snapshot

    def before_upgrade(self, target: int) -> Snapshot | None:
        """Snapshot a database whose schema is older than version ``target``.

        Returns None when there is nothing to protect: no database yet, or one already
        at ``target``. Raises BackupError if the copy is needed and can't be made.
        """
        if not self.database.exists():
            return None
        try:
            with closing(_open(self.database, "rw")) as db:
                version = db.execute("PRAGMA user_version").fetchone()[0]
        except sqlite3.Error as exc:
            raise BackupError(f"Could not read {self.database} before upgrading it ({exc}).") from exc
        if not 0 < version < target:
            return None
        snapshot = take(self.database, self.directory, label=BEFORE_UPGRADE)
        prune(self.directory, self.keep_daily, self.keep_monthly)
        log.info("schema %s is being upgraded to %s; the memory as it was is in %s", version, target, snapshot.path.name)
        return snapshot

    def fresh(self) -> bytes:
        """A snapshot of the database as it is this moment. Nothing is added to the directory."""
        with tempfile.TemporaryDirectory() as scratch:
            return take(self.database, Path(scratch)).path.read_bytes()

    def status(self) -> dict:
        routine = [snapshot for snapshot in snapshots(self.directory) if not snapshot.label]
        return {
            "last": routine[0].taken_at.isoformat() if routine else None,
            "kept": len(routine),
            "error": self.error,
        }


def summary(counts: dict[str, int]) -> str:
    return f"{counts['conversations']} conversation(s), {counts['messages']} message(s), {counts['facts']} fact(s)"


def main(argv: list[str] | None = None) -> None:
    """``python -m agnes.backup list`` and ``... restore FILE``, run on the server.

    Both read the same settings and environment as the server does. ``restore``
    needs the server stopped; deploy/restore.sh sees to that, and reads the exit
    status: 0 restored, CHANGED_NOTHING the database is exactly as it was, anything
    else unknown.
    """
    from .config import load_config  # not at the top: the terminal client never needs it

    parser = argparse.ArgumentParser(prog="python -m agnes.backup")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="the snapshots kept on this machine")
    put_back = commands.add_parser("restore", help="replace Agnes's memory with a snapshot")
    put_back.add_argument("snapshot", type=Path)
    args = parser.parse_args(argv)
    cfg = load_config()
    try:
        if args.command == "list":
            for snapshot in snapshots(cfg.backup_dir):
                print(f"{snapshot.path.name}  {snapshot.taken_at.astimezone():%Y-%m-%d %H:%M}  {summary(check(snapshot.path))}")
            return
        aside = restore(args.snapshot, cfg.database)
    except BackupError as exc:
        print(exc, file=sys.stderr)
        sys.exit(CHANGED_NOTHING)
    print(f"Agnes's memory is now {args.snapshot.name}: {summary(check(cfg.database))}.")
    if aside:
        print(f"What it replaced was moved to {aside.name}/ in her data directory.")


if __name__ == "__main__":
    main()
