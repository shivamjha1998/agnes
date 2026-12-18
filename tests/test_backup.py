import os
import sqlite3
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agnes import backup
from agnes.backup import (
    BEFORE_UPGRADE,
    CHANGED_NOTHING,
    KEEP_LABELLED,
    BackupError,
    Backups,
    Snapshot,
    check,
    due,
    keep,
    prune,
    restore,
    snapshots,
    surplus,
    take,
)
from agnes.store import MIGRATIONS, Store

UTC = timezone.utc
JST = timezone(timedelta(hours=9))


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def routine(*times: str) -> list[Snapshot]:
    return [Snapshot(Path(f"agnes-{at(t).strftime(backup.STAMP)}.db"), at(t)) for t in times]


def names(found) -> list[str]:
    return [snapshot.path.name for snapshot in found]


def listing(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir())


def facts_in(path: Path) -> list[str]:
    db = sqlite3.connect(path)
    try:
        return [row[0] for row in db.execute("SELECT text FROM facts ORDER BY id")]
    finally:
        db.close()


@pytest.fixture
def live(tmp_path):
    """Agnes's database while she is running: open, and with something in it."""
    path = tmp_path / "data" / "agnes.db"
    store = Store(path)
    conversation = store.create_conversation()
    store.add_message(conversation, "user", "remember me")
    store.add_message(conversation, "assistant", "Always.")
    store.add_fact("Has a cat called Miso")
    yield SimpleNamespace(store=store, path=path, kept=tmp_path / "kept")
    store.close()


# --- taking one ----------------------------------------------------------------


def test_a_snapshot_holds_everything_even_what_has_not_reached_the_main_file_yet(live):
    # The store writes to a log beside the database first; a plain file copy would miss it.
    assert Path(f"{live.path}-wal").stat().st_size > 0

    snapshot = take(live.path, live.kept, now=at("2026-12-18T05:00:00"))

    assert snapshot.path == live.kept / "agnes-20261218T050000Z.db"
    assert (snapshot.taken_at, snapshot.label) == (at("2026-12-18T05:00:00"), "")
    assert check(snapshot.path) == {"conversations": 1, "messages": 2, "facts": 1}
    assert facts_in(snapshot.path) == ["Has a cat called Miso"]


def test_a_snapshot_is_one_private_file_with_nothing_left_beside_it(live):
    snapshot = take(live.path, live.kept)
    facts_in(snapshot.path)  # opening it must not grow -wal or -shm files next to it
    assert listing(live.kept) == [snapshot.path.name]
    assert stat.S_IMODE(snapshot.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(live.kept.stat().st_mode) == 0o700


def test_taking_a_snapshot_leaves_the_database_in_use_and_later_changes_out_of_it(live):
    snapshot = take(live.path, live.kept)
    live.store.add_fact("Moved to Kyoto")
    assert [fact["text"] for fact in live.store.facts()] == ["Has a cat called Miso", "Moved to Kyoto"]
    assert facts_in(snapshot.path) == ["Has a cat called Miso"]


def test_a_database_that_is_not_there_is_an_error_and_is_not_created(tmp_path):
    missing = tmp_path / "data" / "agnes.db"
    with pytest.raises(BackupError, match="Could not save"):
        take(missing, tmp_path / "kept")
    assert not missing.exists()
    assert listing(tmp_path / "kept") == []


def test_something_that_is_not_an_undamaged_copy_is_never_filed(live, tmp_path):
    good = take(live.path, tmp_path / "source").path.read_bytes()
    empty = tmp_path / "empty.db"
    sqlite3.connect(empty).executescript("CREATE TABLE unrelated (x);")

    with pytest.raises(BackupError, match="can't be read"):
        keep(b"this is not a database", live.kept)
    with pytest.raises(BackupError):
        keep(good[: len(good) // 2], live.kept)
    with pytest.raises(BackupError, match="not a copy of Agnes's memory"):
        keep(empty.read_bytes(), live.kept)
    assert listing(live.kept) == []

    assert facts_in(keep(good, live.kept).path) == ["Has a cat called Miso"]


def test_snapshots_are_listed_newest_first_and_other_files_are_not_snapshots(live):
    for moment in ("2026-12-16T05:00:00", "2026-12-18T05:00:00", "2026-12-17T05:00:00"):
        take(live.path, live.kept, now=at(moment))
    take(live.path, live.kept, label=BEFORE_UPGRADE, now=at("2026-12-17T09:00:00"))
    for stray in ("notes.txt", "agnes-20261218T050000Z.db.partial", "agnes-20261399T050000Z.db", "uploaded-agnes-20261218T050000Z.db"):
        (live.kept / stray).write_text("")

    found = snapshots(live.kept)
    assert names(found) == [
        "agnes-20261218T050000Z.db",
        "agnes-20261217T090000Z-before-upgrade.db",
        "agnes-20261217T050000Z.db",
        "agnes-20261216T050000Z.db",
    ]
    assert [snapshot.label for snapshot in found] == ["", BEFORE_UPGRADE, "", ""]
    assert snapshots(live.kept / "nowhere") == []


# --- which ones are kept -----------------------------------------------------------


def test_the_last_snapshot_of_each_recent_day_is_kept():
    found = routine(*(f"2026-12-{day:02d}T05:00:00" for day in range(1, 21)))
    gone = surplus(found, keep_daily=14, keep_monthly=0, tz=UTC)
    assert names(gone) == names(routine(*(f"2026-12-{day:02d}T05:00:00" for day in range(6, 0, -1))))


def test_of_several_in_one_day_only_the_last_is_kept():
    found = routine("2026-12-18T02:00:00", "2026-12-18T09:00:00", "2026-12-18T07:00:00", "2026-12-17T05:00:00")
    gone = surplus(found, keep_daily=14, keep_monthly=12, tz=UTC)
    assert names(gone) == names(routine("2026-12-18T07:00:00", "2026-12-18T02:00:00"))


def test_the_last_snapshot_of_each_recent_month_is_kept_after_its_days_have_gone():
    found = routine(
        "2026-12-18T05:00:00", "2026-12-17T05:00:00", "2026-12-16T05:00:00",
        "2026-11-30T05:00:00", "2026-11-29T05:00:00",
        "2026-10-31T05:00:00", "2026-10-02T05:00:00",
        "2026-09-30T05:00:00",
    )
    gone = surplus(found, keep_daily=2, keep_monthly=3, tz=UTC)
    assert names(gone) == names(
        routine("2026-12-16T05:00:00", "2026-11-29T05:00:00", "2026-10-02T05:00:00", "2026-09-30T05:00:00")
    )


def test_a_day_is_a_day_where_the_machine_is_not_in_utc():
    # 23:30 on the 1st and 00:30 on the 2nd in Japan; both on the 1st in UTC.
    found = routine("2026-12-01T14:30:00", "2026-12-01T15:30:00")
    assert surplus(found, keep_daily=14, keep_monthly=0, tz=JST) == []
    assert names(surplus(found, keep_daily=14, keep_monthly=0, tz=UTC)) == names(routine("2026-12-01T14:30:00"))


def test_the_newest_is_kept_whatever_the_numbers_say():
    found = routine("2026-12-18T05:00:00", "2026-12-17T05:00:00")
    assert names(surplus(found, keep_daily=0, keep_monthly=0, tz=UTC)) == names(routine("2026-12-17T05:00:00"))
    assert surplus([], keep_daily=14, keep_monthly=12) == []


def test_snapshots_taken_before_upgrades_are_counted_on_their_own():
    upgrades = [
        Snapshot(Path(f"agnes-202612{day:02d}T050000Z-{BEFORE_UPGRADE}.db"), at(f"2026-12-{day:02d}T05:00:00"), BEFORE_UPGRADE)
        for day in range(1, KEEP_LABELLED + 3)
    ]
    same_day = routine("2026-12-01T04:00:00")
    gone = surplus(upgrades + same_day, keep_daily=14, keep_monthly=12, tz=UTC)
    # The two oldest upgrade snapshots go. The routine one of the 1st stays, although
    # an upgrade snapshot was taken later that same day.
    assert names(gone) == ["agnes-20261202T050000Z-before-upgrade.db", "agnes-20261201T050000Z-before-upgrade.db"]


def test_pruning_deletes_the_surplus_files_and_nothing_else(live):
    for day in (14, 15, 16, 17, 18):
        take(live.path, live.kept, now=at(f"2026-12-{day:02d}T05:00:00"))
    (live.kept / "notes.txt").write_text("mine")

    assert prune(live.kept, keep_daily=2, keep_monthly=0, tz=UTC) == 3
    assert listing(live.kept) == ["agnes-20261217T050000Z.db", "agnes-20261218T050000Z.db", "notes.txt"]
    assert prune(live.kept, keep_daily=2, keep_monthly=0, tz=UTC) == 0


# --- when the next one is due ------------------------------------------------------


def test_a_snapshot_is_due_when_today_has_none():
    now = at("2026-12-18T05:00:00")
    assert due([], now, tz=UTC)
    assert due(routine("2026-12-17T23:59:59"), now, tz=UTC)
    assert not due(routine("2026-12-18T00:00:01", "2026-12-17T05:00:00"), now, tz=UTC)


def test_today_is_the_machines_today_not_utcs():
    # 00:10 on the 19th in Japan. The last snapshot was at 23:50 on the 18th there.
    assert due(routine("2026-12-18T14:50:00"), at("2026-12-18T15:10:00"), tz=JST)
    assert not due(routine("2026-12-18T14:50:00"), at("2026-12-18T15:10:00"), tz=UTC)


def test_a_snapshot_taken_before_an_upgrade_does_not_count_as_todays():
    upgrade = Snapshot(Path("agnes-20261218T040000Z-before-upgrade.db"), at("2026-12-18T04:00:00"), BEFORE_UPGRADE)
    assert due([upgrade], at("2026-12-18T05:00:00"), tz=UTC)


# --- the server's routine -----------------------------------------------------------


def test_the_routine_takes_one_snapshot_a_day(live):
    backups = Backups(live.path, live.kept)
    morning = datetime(2026, 12, 18, 9, 0).astimezone()

    first = backups.run_if_due(morning)
    assert first is not None and check(first.path)["facts"] == 1
    assert backups.run_if_due(morning + timedelta(hours=3)) is None
    assert backups.run_if_due(morning + timedelta(days=1)) is not None
    assert len(snapshots(live.kept)) == 2


def test_the_routine_keeps_only_what_its_settings_say(live):
    backups = Backups(live.path, live.kept, keep_daily=2, keep_monthly=0)
    start = datetime(2026, 12, 14, 9, 0).astimezone()
    for day in range(5):
        backups.run_if_due(start + timedelta(days=day))
    assert len(snapshots(live.kept)) == 2
    assert backups.status()["kept"] == 2


def test_a_failed_attempt_is_reported_until_one_succeeds(live, tmp_path):
    in_the_way = tmp_path / "in-the-way"
    in_the_way.write_text("a file where the directory should be")
    backups = Backups(live.path, in_the_way)

    assert backups.run_if_due() is None
    assert "Could not save" in backups.status()["error"]
    assert backups.status()["last"] is None

    backups.directory = live.kept
    now = at("2026-12-18T05:00:00")
    assert backups.run_if_due(now) is not None
    assert backups.status() == {"last": "2026-12-18T05:00:00+00:00", "kept": 1, "error": None}


def test_status_counts_the_routine_snapshots_only(live):
    backups = Backups(live.path, live.kept)
    assert backups.status() == {"last": None, "kept": 0, "error": None}
    take(live.path, live.kept, now=at("2026-12-17T05:00:00"))
    take(live.path, live.kept, label=BEFORE_UPGRADE, now=at("2026-12-18T05:00:00"))
    assert backups.status() == {"last": "2026-12-17T05:00:00+00:00", "kept": 1, "error": None}


def test_a_fresh_copy_is_handed_over_without_being_added_to_the_kept_ones(live):
    backups = Backups(live.path, live.kept)
    content = backups.fresh()
    assert snapshots(live.kept) == []
    live.store.add_fact("Added after the copy")
    assert facts_in(keep(content, live.kept).path) == ["Has a cat called Miso"]


# --- before an upgrade ---------------------------------------------------------------


def test_a_database_about_to_be_upgraded_is_snapshotted_first(live):
    backups = Backups(live.path, live.kept)
    snapshot = backups.before_upgrade(len(MIGRATIONS) + 1)
    assert snapshot.label == BEFORE_UPGRADE
    assert names(snapshots(live.kept)) == [snapshot.path.name]
    assert facts_in(snapshot.path) == ["Has a cat called Miso"]


def test_no_snapshot_when_there_is_nothing_to_upgrade(live, tmp_path):
    assert Backups(live.path, live.kept).before_upgrade(len(MIGRATIONS)) is None

    not_yet = tmp_path / "new" / "agnes.db"
    assert Backups(not_yet, live.kept).before_upgrade(len(MIGRATIONS)) is None
    assert not not_yet.exists()

    blank = tmp_path / "blank.db"  # created, but the store has never set it up
    sqlite3.connect(blank).close()
    assert Backups(blank, live.kept).before_upgrade(len(MIGRATIONS)) is None
    assert snapshots(live.kept) == []


def test_if_the_snapshot_before_an_upgrade_cannot_be_made_that_is_an_error(live, tmp_path):
    in_the_way = tmp_path / "in-the-way"
    in_the_way.write_text("a file where the directory should be")
    with pytest.raises(BackupError, match="Could not save"):
        Backups(live.path, in_the_way).before_upgrade(len(MIGRATIONS) + 1)

    garbage = tmp_path / "garbage.db"
    garbage.write_bytes(b"not a database at all, but it is in the database's place")
    with pytest.raises(BackupError, match="before upgrading"):
        Backups(garbage, live.kept).before_upgrade(len(MIGRATIONS) + 1)


# --- the way back ---------------------------------------------------------------------


def test_restoring_brings_back_the_snapshot_and_sets_the_current_memory_aside(live):
    snapshot = take(live.path, live.kept)
    live.store.add_fact("Learned after the snapshot")
    live.store.close()
    Path(f"{live.path}-wal").write_bytes(b"left behind by a crash")

    aside = restore(snapshot.path, live.path, now=at("2026-12-18T06:00:00"))

    assert aside == live.path.parent / "replaced-20261218T060000Z"
    assert listing(aside) == ["agnes.db", "agnes.db-wal"]
    assert listing(live.path.parent) == ["agnes.db", "replaced-20261218T060000Z"]
    assert stat.S_IMODE(live.path.stat().st_mode) == 0o600
    assert snapshot.path.exists()  # restoring from a snapshot does not use it up

    restored = Store(live.path)  # and she can carry on from it
    assert [fact["text"] for fact in restored.facts()] == ["Has a cat called Miso"]
    restored.add_fact("Learned after the restore")
    restored.close()

    (aside / "agnes.db-wal").unlink()
    assert facts_in(aside / "agnes.db") == ["Has a cat called Miso", "Learned after the snapshot"]


def test_restoring_where_there_is_no_database_just_puts_the_snapshot_there(live, tmp_path):
    snapshot = take(live.path, live.kept)
    target = tmp_path / "new-machine" / "agnes.db"
    assert restore(snapshot.path, target) is None
    assert listing(target.parent) == ["agnes.db"]
    assert facts_in(target) == ["Has a cat called Miso"]


def test_a_damaged_snapshot_is_refused_and_the_memory_is_left_alone(live, tmp_path):
    damaged = tmp_path / "agnes-20261218T050000Z.db"
    damaged.write_bytes(take(live.path, live.kept).path.read_bytes()[:5000])
    live.store.close()
    before = live.path.read_bytes()

    with pytest.raises(BackupError):
        restore(damaged, live.path)
    with pytest.raises(BackupError):
        restore(tmp_path / "no-such-file.db", live.path)

    assert live.path.read_bytes() == before
    assert listing(live.path.parent) == ["agnes.db"]


def test_a_restore_that_fails_half_way_puts_the_memory_back(live, monkeypatch):
    snapshot = take(live.path, live.kept)
    live.store.add_fact("Learned after the snapshot")
    live.store.close()
    real_replace = os.replace

    def failing_at_the_last_step(source, dest):
        if Path(source).name == "agnes.db.partial":
            raise OSError("disk full")
        real_replace(source, dest)

    monkeypatch.setattr(backup.os, "replace", failing_at_the_last_step)
    with pytest.raises(BackupError, match="disk full"):
        restore(snapshot.path, live.path)

    assert listing(live.path.parent) == ["agnes.db"]
    assert facts_in(live.path) == ["Has a cat called Miso", "Learned after the snapshot"]


# --- python -m agnes.backup, as run on the server ---------------------------------------


@pytest.fixture
def server(live, tmp_path, monkeypatch):
    """The settings and environment the server runs with, pointing at the live database."""
    (tmp_path / "persona.md").write_text("You are Agnes.\n")
    (tmp_path / "agnes.toml").write_text('[models.chat]\nbase_url = "http://fake/v1"\nmodel = "fake-model"\n')
    monkeypatch.setenv("AGNES_CONFIG", str(tmp_path / "agnes.toml"))
    monkeypatch.delenv("AGNES_PERSONA", raising=False)
    monkeypatch.setenv("AGNES_DATA", str(live.path.parent))
    monkeypatch.setenv("AGNES_BACKUPS", str(live.kept))
    return live


def test_the_kept_snapshots_can_be_listed_with_what_each_holds(server, capsys):
    take(server.path, server.kept, now=at("2026-12-17T05:00:00"))
    server.store.add_fact("A second fact")
    take(server.path, server.kept, now=at("2026-12-18T05:00:00"))

    backup.main(["list"])
    lines = capsys.readouterr().out.splitlines()
    assert [line.split()[0] for line in lines] == ["agnes-20261218T050000Z.db", "agnes-20261217T050000Z.db"]
    assert lines[0].endswith("1 conversation(s), 2 message(s), 2 fact(s)")
    assert lines[1].endswith("1 conversation(s), 2 message(s), 1 fact(s)")


def test_a_snapshot_can_be_restored_from_the_command_line(server, capsys):
    snapshot = take(server.path, server.kept)
    server.store.add_fact("Learned after the snapshot")
    server.store.close()

    backup.main(["restore", str(snapshot.path)])
    said = capsys.readouterr().out
    assert f"Agnes's memory is now {snapshot.path.name}: 1 conversation(s), 2 message(s), 1 fact(s)." in said
    assert "was moved to replaced-" in said
    assert facts_in(server.path) == ["Has a cat called Miso"]


def test_a_refused_restore_says_why_and_exits_with_the_status_for_nothing_changed(server, tmp_path, capsys):
    damaged = tmp_path / "agnes-20261218T050000Z.db"
    damaged.write_bytes(b"not a database")
    server.store.close()
    before = server.path.read_bytes()

    with pytest.raises(SystemExit) as stopped:
        backup.main(["restore", str(damaged)])
    assert stopped.value.code == CHANGED_NOTHING
    assert "can't be read" in capsys.readouterr().err
    assert server.path.read_bytes() == before
