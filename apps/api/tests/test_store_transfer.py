"""Copying the store between databases (app.store.transfer): every table comes across as it was, from
one moment of the source; a second run copies only what is new and replaces what changed; a
destination newer than the source is refused; and the comparison finds every difference."""
import os
import re
import sqlite3
import subprocess
import sys

import pytest

from app import store
from app.store import db, transfer

SINCE, AT = "2026-01-01T00:00:00+00:00", "2026-01-01T00:30:00+00:00"
postgres_only = pytest.mark.skipif(not os.environ.get("GRP_TEST_STORE_URL"),
                                   reason="the suite runs on SQLite")


def _sqlite(path, read_only=False):
    return db.Sqlite(lambda: path, store.MIGRATIONS / "sqlite", read_only=read_only)


def _fill(adapter, monkeypatch):
    """Rows in all seven tables, written through the store's own calls; the store stays on `adapter`."""
    monkeypatch.setattr(store, "_db", lambda: adapter)
    adapter.ensure_schema()
    for n in range(3):
        pack_id = store.save_pack({"pack": "risk", "n": n, "nan": float("nan"), "é": "ü", "big": "x" * 300_000})
        store.save_report({"pack_id": pack_id, "passed": True})
        store.save_receipt({"pack_id": pack_id, "question": f"question {n}"})
    contribution = store.save_contribution({"status": "pending", "kind": "layer", "contributor_id": "u1"})
    store.update_contribution(contribution, {"status": "approved"})
    store.save_person("u1", "u1@example.org", "Ana", "token")
    store.add_job({"id": "j1", "owner_id": "u1", "lane": "vector", "state": "queued",
                   "created": 1765800000.123456, "pid": 4242})
    assert store.take_slot("u1", SINCE, AT, lambda *held: [])[1]
    return contribution


def _rows(adapter):
    return {t: adapter.run(f"SELECT * FROM {t} ORDER BY 1") for t in store._ALL_TABLES}


def _copy(source, destination):
    written, comparisons = transfer.copy_store(source, destination)
    assert all(c.same for c in comparisons), comparisons
    return written


def test_every_table_comes_across_as_it_was(tmp_path, monkeypatch):
    monkeypatch.setattr(transfer, "ROWS_PER_READ", 2)
    source = _sqlite(tmp_path / "from.db")
    _fill(source, monkeypatch)
    before = (tmp_path / "from.db").read_bytes()
    destination = _sqlite(tmp_path / "to.db")
    assert _copy(_sqlite(tmp_path / "from.db", read_only=True), destination) == {
        "packs": 3, "reports": 3, "receipts": 3, "contributions": 1, "people": 1,
        "contribution_jobs": 1, "contribution_slots": 1}
    assert (tmp_path / "from.db").read_bytes() == before and _rows(destination) == _rows(source)


def test_a_second_run_copies_only_what_is_new_and_replaces_what_changed(tmp_path, monkeypatch):
    monkeypatch.setattr(transfer, "ROWS_PER_READ", 2)
    source, destination = _sqlite(tmp_path / "from.db"), _sqlite(tmp_path / "to.db")
    contribution = _fill(source, monkeypatch)
    _copy(source, destination)
    store.save_receipt({"question": "after the first run"})
    store.update_contribution(contribution, {"status": "withdrawn"})
    store.forget_person("u1")
    store.set_job("j1", state="done", finished=1765800100.5)
    store.release_slot(source.run("SELECT id FROM contribution_slots")[0][0])
    assert _copy(source, destination) == {"packs": 0, "reports": 0, "receipts": 1, "contributions": 1,
                                          "people": 0, "contribution_jobs": 1, "contribution_slots": 0}
    assert _rows(destination) == _rows(source)


def test_a_source_written_during_the_copy_is_copied_as_of_one_moment(tmp_path, monkeypatch):
    monkeypatch.setattr(transfer, "ROWS_PER_READ", 2)
    source, destination = _sqlite(tmp_path / "from.db"), _sqlite(tmp_path / "to.db")
    _fill(source, monkeypatch)
    pages, late = transfer._pages, []

    def pages_while_the_server_writes(reader, table, columns, key):
        for page in pages(reader, table, columns, key):
            if table == "packs" and not late:                       # a pack and its receipt land mid-copy
                late.append(store.save_pack({"pack": "risk"}))
                store.save_receipt({"pack_id": late[0], "question": "late"})
            yield page
    monkeypatch.setattr(transfer, "_pages", pages_while_the_server_writes)
    written = _copy(_sqlite(tmp_path / "from.db", read_only=True), destination)
    assert (written["packs"], written["receipts"]) == (3, 3)
    later = _copy(source, destination)                               # the next run takes them
    assert (later["packs"], later["receipts"]) == (1, 1)


def test_the_comparison_finds_each_kind_of_difference(tmp_path, monkeypatch):
    source, destination = _sqlite(tmp_path / "from.db"), _sqlite(tmp_path / "to.db")
    _fill(source, monkeypatch)
    _copy(source, destination)
    destination.run("DELETE FROM receipts WHERE id = (SELECT MIN(id) FROM receipts)")
    destination.run("INSERT INTO packs VALUES ('ffffffffffffffff', 't', '{}')")
    destination.run("UPDATE contributions SET status = 'rejected'")
    _, comparisons = transfer.copy_store(source, destination, compare_only=True)
    assert {c.table: (c.missing, c.extra, c.different) for c in comparisons if not c.same} == {
        "receipts": (1, 0, 0), "packs": (0, 1, 0), "contributions": (0, 0, 1)}


def test_a_copy_adds_what_is_missing_and_never_overwrites_a_record(tmp_path, monkeypatch):
    source, destination = _sqlite(tmp_path / "from.db"), _sqlite(tmp_path / "to.db")
    _fill(source, monkeypatch)
    _copy(source, destination)
    destination.run("DELETE FROM receipts WHERE id = (SELECT MIN(id) FROM receipts)")
    destination.run("UPDATE receipts SET body = '{}' WHERE id = (SELECT MAX(id) FROM receipts)")
    written, comparisons = transfer.copy_store(source, destination)
    receipts = next(c for c in comparisons if c.table == "receipts")
    assert written["receipts"] == 1 and (receipts.missing, receipts.extra, receipts.different) == (0, 0, 1)


def test_a_destination_newer_than_the_source_is_refused_before_anything_is_written(tmp_path, monkeypatch):
    source, destination = _sqlite(tmp_path / "from.db"), _sqlite(tmp_path / "to.db")
    contribution = _fill(source, monkeypatch)
    _copy(source, destination)
    monkeypatch.setattr(store, "_db", lambda: destination)            # the destination serves a while
    store.update_contribution(contribution, {"status": "withdrawn"})
    store.save_contribution({"status": "pending", "kind": "layer", "contributor_id": "u2"})
    before = _rows(destination)
    with pytest.raises(transfer.CopyRefused, match="holds contributions that the source lacks"):
        transfer.copy_store(source, destination)
    assert _rows(destination) == before
    _copy(destination, source)                                       # the right way round
    assert _rows(source) == before


def test_the_replace_is_one_transaction(tmp_path, monkeypatch):
    source, destination = _sqlite(tmp_path / "from.db"), _sqlite(tmp_path / "to.db")
    contribution = _fill(source, monkeypatch)
    _copy(source, destination)
    store.update_contribution(contribution, {"status": "withdrawn"})
    pages = transfer._pages

    def pages_until_people(reader, table, columns, key):
        if table == "people":                                        # read after contributions
            raise store.StoreError("the source went away")
        yield from pages(reader, table, columns, key)
    monkeypatch.setattr(transfer, "_pages", pages_until_people)
    with pytest.raises(store.StoreError, match="went away"):
        transfer.copy_store(source, destination)
    assert destination.run("SELECT status FROM contributions") == [("approved",)]


def test_databases_whose_tables_differ_are_refused(tmp_path, monkeypatch):
    source = _sqlite(tmp_path / "from.db")
    _fill(source, monkeypatch)
    keyless, extra, older = (_sqlite(tmp_path / f"{name}.db") for name in ("keyless", "extra", "older"))
    for adapter in (keyless, extra, older):
        adapter.ensure_schema()
    keyless.run("DROP TABLE packs")
    keyless.run("CREATE TABLE packs (id TEXT, created_at TEXT NOT NULL, body TEXT NOT NULL)")
    extra.run("CREATE TABLE notes (id TEXT PRIMARY KEY)")
    older.run("DROP TABLE contribution_slots")                       # a file from before the cap's slots
    for copy_from, copy_to, says in (
            (source, keyless, "packs: the columns or the primary key differ"),
            (source, extra, "['notes'] only at the destination"),
            (_sqlite(tmp_path / "older.db", read_only=True), _sqlite(tmp_path / "to.db"),
             "['contribution_slots'] only at the destination")):
        with pytest.raises(transfer.CopyRefused, match=re.escape(says)):
            transfer.copy_store(copy_from, copy_to)
        assert copy_to.run("SELECT COUNT(*) FROM receipts") == [(0,)]


@postgres_only
def test_sqlite_to_postgres_and_back_keeps_every_row(tmp_path, monkeypatch):
    monkeypatch.setattr(transfer, "ROWS_PER_READ", 2)
    monkeypatch.setattr(store, "_db_path", lambda: tmp_path / "postgres")
    postgres = store._db()                                           # an empty schema of the suite's database
    source = _sqlite(tmp_path / "from.db")
    contribution = _fill(source, monkeypatch)
    for user in ("B", "a", "a b", " x", "é", "é", "ß", "ss", "Z|9", "李"):   # orders differ by collation
        store.save_person(user, None, user, "token")
        store.add_job({"id": f"job {user}", "owner_id": user, "lane": "vector", "state": "done", "created": 1.5})
    _copy(_sqlite(tmp_path / "from.db", read_only=True), postgres)
    back = _sqlite(tmp_path / "back.db")
    reader = db.Postgres(postgres._url, store.MIGRATIONS / "postgres", read_only=True)
    try:
        _copy(reader, back)
    finally:
        reader.close()
    assert _rows(back) == _rows(source)
    monkeypatch.setattr(store, "_db", lambda: postgres)
    assert store.load_contribution(contribution)["status"] == "approved"
    assert store.job("j1")["created"] == 1765800000.123456


def test_the_command_line_copies_compares_and_says_so(tmp_path, monkeypatch, capsys):
    _fill(_sqlite(tmp_path / "from.db"), monkeypatch)
    source, to = str(tmp_path / "from.db"), tmp_path / "to.db"
    assert transfer.main(["--from", source, "--to", str(to)]) == 0
    assert "the destination matches the source" in capsys.readouterr().out
    assert to.stat().st_mode & 0o777 == 0o600
    _sqlite(to).run("DELETE FROM people")
    before = to.read_bytes()
    assert transfer.main(["--from", source, "--to", str(to), "--compare-only"]) == 1
    assert "people: 1 rows, 1 missing at the destination" in capsys.readouterr().out and to.read_bytes() == before
    command = subprocess.run([sys.executable, "-m", "app.store.transfer", "--from", source, "--to", str(to)],
                             capture_output=True, text=True, timeout=120)
    assert command.returncode == 0 and "people: 1 rows, the same on both sides" in command.stdout


def test_the_command_line_refuses_without_writing_or_printing_a_password(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(db, "BUSY_S", 0.2)
    _fill(_sqlite(tmp_path / "from.db"), monkeypatch)
    source, notes = str(tmp_path / "from.db"), tmp_path / "notes.db"
    con = sqlite3.connect(notes)
    con.execute("CREATE TABLE notes (id TEXT PRIMARY KEY)")
    con.commit()
    con.close()
    for to, says in ((str(tmp_path / ".." / tmp_path.name / "from.db"), "refused: --from and --to name the same"),
                     (str(notes), "holds tables that are not the store's: ['notes']"),
                     (str(tmp_path / "no folder" / "to.db"), "failed: [Errno 2]"),
                     ("postgresql://grp:secret@127.0.0.1:1/grp", "could not connect to the Postgres database grp on "
                                                                "127.0.0.1:1"),
                     ("postgresql://grp:p@ssw0rd@127.0.0.1:1/grp", "the database URL does not parse"),
                     ("postgresql://grp:pa%zzss@127.0.0.1:1/grp", "the database URL does not parse"),
                     ("PostgreSQL://grp:s3cret@127.0.0.1:1/grp", "a SQLite file or a postgresql:// URL")):
        assert transfer.main(["--from", source, "--to", to]) == 2
        printed = capsys.readouterr()
        assert says in printed.err, printed.err
        assert not any(word in printed.out + printed.err for word in ("secret", "ssw0rd", "zzss", "s3cret"))
    assert _sqlite(notes, read_only=True).run("SELECT name FROM sqlite_master WHERE type = 'table'") == [("notes",)]
    assert transfer.main(["--from", str(tmp_path / "none.db"), "--to", str(tmp_path / "to.db")]) == 2
    assert transfer.main(["--from", source, "--to", str(tmp_path / "unmade.db"), "--compare-only"]) == 2
    assert not (tmp_path / "none.db").exists() and not (tmp_path / "unmade.db").exists()
