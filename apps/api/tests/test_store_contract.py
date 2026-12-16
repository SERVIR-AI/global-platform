"""What the store promises its callers, whatever database is behind it: each operation's result,
its order and its precision, the merge rules, the cap's one locked transaction, the migrations,
and which errors are busy. The suite runs these on Postgres when GRP_TEST_STORE_URL is set."""
import math
import os
import sqlite3
import threading

import pytest
from types import SimpleNamespace
from fastapi.testclient import TestClient

from app.store import db
from app import store

SINCE, AT = "2026-01-01T00:00:00+00:00", "2026-01-01T00:30:00+00:00"
sqlite_only = pytest.mark.skipif(bool(os.environ.get("GRP_TEST_STORE_URL")),
                                 reason="the suite runs on Postgres")
postgres_only = pytest.mark.skipif(not os.environ.get("GRP_TEST_STORE_URL"),
                                   reason="the suite runs on SQLite")


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "_db_path", lambda: tmp_path / "grp.db")
    store.init()


def test_records_come_back_as_they_went_in(fresh):
    big = "x" * 4_000_000
    pid = store.save_pack({"pack": "risk", "value": float("nan"), "big": big, "é": "ü"})
    got = store.load_pack(pid)
    assert got["pack_id"] == pid and got["big"] == big and got["é"] == "ü"
    assert math.isnan(got["value"])
    rid = store.save_report({"pack_id": pid, "passed": True})
    assert store.load_report(rid) == {"pack_id": pid, "passed": True, "report_id": rid}
    assert store.load_pack("0" * 16) is None and store.load_pack("not an id") is None
    assert store.counts() == {"packs": 1, "reports": 1, "receipts": 0, "contributions": 0,
                              "people": 0, "contribution_jobs": 0, "contribution_slots": 0}


def test_receipts_newest_first_by_pack_and_place(fresh):
    a = store.save_receipt({"pack": "risk", "target": {"place": "São Paulo"}, "question": "a"})
    b = store.save_receipt({"pack": "land_cover", "target": {"place": "Sao Paulo"}, "question": "b"})
    assert store.load_receipt(a)["question"] == "a"
    assert store.latest_receipt_id() == b and store.latest_receipt_id("risk") == a
    assert [r["receipt_id"] for r in store.list_receipts(place="sao paulo")] == [b, a]
    assert [r["receipt_id"] for r in store.list_receipts(pack="risk")] == [a]
    assert [r["receipt_id"] for r in store.list_receipts(limit=1)] == [b]


def test_contributions_filter_order_merge_and_count(fresh):
    ids = [store.save_contribution({"status": "pending", "kind": k, "contributor_id": c})
           for k, c in (("raster", "bob"), ("vector", "Zed"), ("raster", "bob"), ("table", "alice"))]
    assert [r["contribution_id"] for r in store.list_contributions()] == ids[::-1]
    assert [r["contribution_id"] for r in
            store.list_contributions(kind="raster", contributor_id="bob")] == [ids[2], ids[0]]
    since = store.load_contribution(ids[2])["created_at"]
    assert [r["contribution_id"] for r in store.list_contributions(since=since)] == [ids[3], ids[2]]
    merged = store.update_contribution(ids[0], {"status": "approved", "note": "ok"})
    assert store.load_contribution(ids[0]) == merged and merged["status"] == "approved"
    assert ids[0] not in [r["contribution_id"] for r in store.list_contributions(status="pending")]
    assert store.update_contribution("0" * 16, {"status": "approved"}) is None
    # most first, then by id compared byte for byte: "Zed" before "alice"
    assert list(store.contributor_counts().items()) == [("bob", 2), ("Zed", 1), ("alice", 1)]


def test_people_merge_rules(fresh):
    store.save_person("u1", "a@x.org", None, "token")
    store.save_person("u1", None, "Ana", "operator")
    store.save_person("u1", None, None, "token")         # no name in the token: the operator's stays
    assert store.load_people(["u1", "u2", "u1"]) == {"u1": {"email": "a@x.org", "name": "Ana"}}
    store.save_person("u1", None, "Ana B", "token")      # a name in the token replaces it
    assert store.load_people(["u1"])["u1"] == {"email": "a@x.org", "name": "Ana B"}
    assert store.forget_person("u1") is True and store.forget_person("u1") is False
    assert store.load_people([]) == {}


def test_jobs_keep_their_times_exactly(fresh):
    t = 1764090000.123456
    for ident, created in (("a" * 16, t), ("b" * 16, t + 1)):
        store.add_job({"id": ident, "owner_id": "o", "kind": "raster", "lane": "prepare",
                       "digest": "d", "state": "queued", "step": "s", "created": created,
                       "beat": created, "instance": "i", "pid": 7})
    first = store.job("a" * 16)
    assert first["created"] == t and first["pid"] == 7 and first["result"] is None
    assert store.jobs_ahead("prepare", "i", t + 1) == 1 and store.jobs_ahead("prepare", "i", t) == 0
    assert store.same_job("o", "d", "i") == "b" * 16 and store.same_job("o", "d", "j") is None
    store.set_job("a" * 16, state="done", finished=t + 5, result='{"status": "approved"}')
    store.set_job("a" * 16, only_unfinished=True, state="interrupted")
    assert store.job("a" * 16)["state"] == "done"
    assert [j["id"] for j in store.unfinished_jobs()] == ["b" * 16]
    store.beat_jobs("i", t + 9)
    assert store.job("b" * 16)["beat"] == t + 9 and store.job("a" * 16)["beat"] == t
    store.add_job({"id": "c" * 16, "owner_id": "o", "lane": "plain", "state": "interrupted",
                   "created": t + 2})
    assert [j["id"] for j in store.owners_jobs("o", 20)] == ["c" * 16, "b" * 16]
    store.forget_jobs(t + 6)
    assert store.job("a" * 16) is None and store.counts()["contribution_jobs"] == 1


def test_the_cap_sees_the_contributors_slots_and_records(fresh):
    store.save_contribution({"status": "pending", "kind": "raster", "contributor_id": "c"})
    seen = []
    assert store.take_slot("c", SINCE, AT, lambda *got: seen.append(got) or [])[0] == []
    store.take_slot("c", SINCE, AT, lambda *got: seen.append(got) or ["no"])
    (held1, pending1, recent1), (held2, pending2, recent2) = seen
    assert (held1, pending1, len(recent1)) == ([], 1, 1) and (held2, pending2) == ([AT], 1)
    assert store.counts()["contribution_slots"] == 1               # the refused one wrote nothing
    assert store.take_slot("c", "2026-01-01T00:31:00+00:00", AT, lambda h, p, r: [str(len(h))]) \
        == (["0"], None)                                            # older slots go first


def test_one_slot_each_across_threads(fresh):
    full = lambda held, pending, recent: ["full"] if len(held) >= 3 else []    # noqa: E731
    got = []
    threads = [threading.Thread(target=lambda: got.append(store.take_slot("c", SINCE, AT, full)))
               for _ in range(10)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    slots = [slot for _, slot in got if slot]
    assert len(slots) == 3 and [p for p, slot in got if not slot] == [["full"]] * 7
    store.release_slot(slots[0])
    assert store.take_slot("c", SINCE, AT, full)[1] is not None


def test_a_contributor_held_by_another_call_is_busy_not_a_driver_error(fresh, monkeypatch):
    monkeypatch.setattr(db, "BUSY_S", 0.2)
    entered, release = threading.Event(), threading.Event()

    def slow(held, pending, recent):
        entered.set()
        release.wait(5)
        return []
    holder = threading.Thread(target=lambda: store.take_slot("c", SINCE, AT, slow))
    holder.start()
    assert entered.wait(5)
    try:
        with pytest.raises(store.StoreBusy):
            store.take_slot("c", SINCE, AT, lambda *got: [])
    finally:
        release.set()
        holder.join()


@sqlite_only
def test_sqlite_runs_in_wal_mode(fresh, tmp_path):
    """SQLite only: the four worker processes read while one writes, and the replicator follows the
    WAL."""
    import sqlite3
    con = sqlite3.connect(tmp_path / "grp.db")
    try:
        assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        con.close()


def test_migrations_are_applied_once_and_recorded(fresh):
    adapter, ran = store._db(), []

    class Recording:
        def __init__(self, tx):
            self.tx = tx

        def run(self, sql, args=()):
            ran.append(sql)
            return self.tx.run(sql, args)

        def rowcount(self, sql, args=()):
            ran.append(sql)
            return self.tx.rowcount(sql, args)
    with adapter.transaction("schema") as tx:                      # what the next start does
        db._migrate(Recording(tx), db.read_migrations(store.MIGRATIONS / adapter.engine),
                    adapter.has_migrations)
    assert adapter.run("SELECT version, name FROM schema_migrations") == [(1, "0001_tables")]
    assert ran and not [s for s in ran if s.split()[0].upper() in ("CREATE", "ALTER", "DROP", "INSERT")]


@sqlite_only
def test_a_store_file_from_before_the_migrations_keeps_its_rows(tmp_path, monkeypatch):
    con = sqlite3.connect(tmp_path / "grp.db")
    con.execute("CREATE TABLE receipts (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, "
                "body TEXT NOT NULL)")
    con.execute("INSERT INTO receipts VALUES (?, ?, ?)",
                ("a" * 16, AT, '{"question": "q", "receipt_id": "' + "a" * 16 + '"}'))
    con.commit()
    con.close()
    monkeypatch.setattr(store, "_db_path", lambda: tmp_path / "grp.db")
    store.init()
    assert store.load_receipt("a" * 16)["question"] == "q" and store.counts()["receipts"] == 1
    assert store._db().run("SELECT version FROM schema_migrations") == [(1,)]


def test_the_database_lists_its_tables_and_their_columns(fresh):
    adapter = store._db()
    adapter.run("ALTER TABLE contribution_slots ADD COLUMN gone TEXT")
    adapter.run("ALTER TABLE contribution_slots DROP COLUMN gone")
    adapter.run("CREATE UNIQUE INDEX slots_by_time ON contribution_slots (contributor_id, at)")
    adapter.run("ANALYZE")                                          # SQLite keeps statistics in a table
    assert sorted(r[0] for r in adapter.run(adapter.list_tables)) == sorted(
        [*store._ALL_TABLES, "schema_migrations"])
    assert [(c, bool(k)) for c, k in adapter.run(adapter.list_columns, ("contribution_slots",))] == [
        ("id", True), ("contributor_id", False), ("at", False)]
    assert adapter.run(adapter.list_columns, ("no_such_table",)) == []


def test_a_snapshot_reads_the_database_as_it_was_at_its_first_read(fresh):
    store.save_pack({"pack": "risk"})
    with store._db().snapshot() as view:
        assert view.run("SELECT COUNT(*) FROM packs") == [(1,)]
        store.save_pack({"pack": "risk"})                             # written meanwhile, and committed
        assert view.run("SELECT COUNT(*) FROM packs") == [(1,)]
    assert store.counts()["packs"] == 2


def test_a_bad_statement_is_an_error_not_busy(fresh):
    with pytest.raises(store.StoreError) as raised:
        store._db().run("SELECT no_such_column FROM packs")
    assert not isinstance(raised.value, store.StoreBusy)


@sqlite_only
def test_a_sqlite_file_that_will_not_open_is_an_error_not_busy(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "_db_path", lambda: tmp_path)        # a folder, not a file
    with pytest.raises(store.StoreError) as raised:
        store.load_pack("0" * 16)
    assert not isinstance(raised.value, store.StoreBusy)


def test_a_sqlite_file_opened_read_only_is_never_written(tmp_path):
    path = tmp_path / "grp.db"
    writer = sqlite3.connect(path)                                   # a file from before the migrations
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE packs (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, body TEXT NOT NULL)")
    writer.execute("INSERT INTO packs VALUES ('a', 't', 'b')")
    writer.commit()                                                  # still open: the row is in the WAL
    reader = db.Sqlite(lambda: path, store.MIGRATIONS / "sqlite", read_only=True)
    assert reader.run("SELECT body FROM packs") == [("b",)]
    with pytest.raises(store.StoreError):
        reader.run("DELETE FROM packs")
    writer.close()
    for side in ("-wal", "-shm"):                                    # as a stopped server leaves it
        path.with_name(path.name + side).unlink(missing_ok=True)
    before = path.read_bytes()
    assert reader.run("SELECT body FROM packs") == [("b",)] and reader.run(reader.has_migrations) == []
    assert path.read_bytes() == before
    with pytest.raises(store.StoreError):
        db.Sqlite(lambda: tmp_path / "none.db", store.MIGRATIONS / "sqlite", read_only=True).run("SELECT 1")
    assert not (tmp_path / "none.db").exists()


@postgres_only
def test_a_postgres_database_opened_read_only_is_never_written(fresh):
    import psycopg
    from psycopg.conninfo import make_conninfo
    store.save_pack({"pack": "risk"})
    url = store._db()._url
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute('CREATE SCHEMA "never_migrated"')
    reader = db.Postgres(url, store.MIGRATIONS / "postgres", read_only=True)
    empty = db.Postgres(make_conninfo(url, options="-c search_path=never_migrated"),
                        store.MIGRATIONS / "postgres", read_only=True)
    try:
        assert reader.run("SELECT COUNT(*) FROM packs") == [(1,)]
        with pytest.raises(store.StoreError) as raised:
            reader.run("DELETE FROM packs")
        assert not isinstance(raised.value, store.StoreBusy)
        with pytest.raises(store.StoreError), reader.transaction("a lock") as tx:
            tx.run("DELETE FROM packs")
        assert empty.run(empty.has_migrations) == []
    finally:
        reader.close()
        empty.close()
    assert store.counts()["packs"] == 1


def test_a_database_that_does_not_answer_stops_the_start(monkeypatch):
    monkeypatch.setattr(db, "BUSY_S", 0.5)
    dead = db.Postgres("postgresql://grp:secret@127.0.0.1:1/grp", store.MIGRATIONS / "postgres")
    monkeypatch.setattr(store, "_db", lambda: dead)
    from app.main import create_app
    with pytest.raises(store.StoreError) as raised:
        with TestClient(create_app()):
            pass
    assert "127.0.0.1:1" in str(raised.value) and "secret" not in str(raised.value)


@sqlite_only
def test_grp_store_url_picks_the_database(monkeypatch):
    monkeypatch.setattr(db, "BUSY_S", 0.2)
    monkeypatch.setattr(store, "_POSTGRES", {})
    settings = SimpleNamespace(grp_store_url="")
    monkeypatch.setattr(store, "get_settings", lambda: settings)
    assert store._db() is store._SQLITE
    settings.grp_store_url = "postgresql://grp@127.0.0.1:1/grp"
    assert store._db().engine == "postgres" and store._db() is store._db()
    assert store.health() == {"engine": "postgres", "status": "unreachable"}
    settings.grp_store_url = "mysql://grp@127.0.0.1/grp"
    with pytest.raises(store.StoreError):
        store._db()


def test_health_says_which_database_answers(fresh):
    assert store.health() == {"engine": store._db().engine, "status": "ok"}


def test_a_statement_that_waits_on_a_lock_gives_up_busy(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "BUSY_S", 0.5)
    monkeypatch.setattr(store, "_db_path", lambda: tmp_path / "grp.db")
    ident = store.save_contribution({"status": "pending", "kind": "raster", "contributor_id": "c"})
    entered, release = threading.Event(), threading.Event()

    def hold():
        with store._db().transaction("another call") as tx:
            tx.run("UPDATE contributions SET status = 'held' WHERE id = ?", (ident,))
            entered.set()
            release.wait(10)
    holder = threading.Thread(target=hold)
    holder.start()
    assert entered.wait(5)
    try:
        with pytest.raises(store.StoreBusy):
            store.update_contribution(ident, {"status": "approved"})
    finally:
        release.set()
        holder.join()


@postgres_only
def test_a_connection_the_server_closed_is_replaced_not_an_error(fresh):
    import psycopg
    pid = store._db().run("SELECT pg_backend_pid()")[0][0]
    with psycopg.connect(os.environ["GRP_TEST_STORE_URL"], autocommit=True) as admin:
        assert admin.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,)).fetchone()[0]
    assert store.load_pack(store.save_pack({"pack": "risk"}))["pack"] == "risk"


@postgres_only
def test_transactions_are_read_committed_whatever_the_server_default(fresh):
    adapter = store._db()
    name = adapter.run("SELECT current_database()")[0][0]
    adapter.run(f"ALTER DATABASE \"{name}\" SET default_transaction_isolation = 'serializable'")
    try:
        adapter.close()                                 # new connections take the new default
        with adapter.transaction("a contributor") as tx:
            assert tx.run("SHOW transaction_isolation") == [("read committed",)]
    finally:
        adapter.run(f"ALTER DATABASE \"{name}\" RESET default_transaction_isolation")
        adapter.close()


@postgres_only
def test_a_starting_process_waits_while_another_applies_the_migrations(fresh, monkeypatch):
    monkeypatch.setattr(db, "BUSY_S", 0.2)
    adapter = store._db()
    entered, release = threading.Event(), threading.Event()

    def migrating():
        with adapter.transaction("schema"):
            entered.set()
            release.wait(5)
    other = threading.Thread(target=migrating)
    other.start()
    assert entered.wait(5)
    threading.Timer(0.6, release.set).start()
    try:
        adapter.close()                                 # the next call opens it again, as a new process would
        adapter.ensure_schema()
    finally:
        release.set()
        other.join()


def test_a_database_that_stops_answering_is_an_error_and_a_full_pool_is_busy(monkeypatch):
    adapter = db.Postgres("postgresql://grp@127.0.0.1:1/grp", store.MIGRATIONS / "postgres")

    class FullPool:
        def connection(self):
            raise db.PoolTimeout("couldn't get a connection after 5.00 sec")
    monkeypatch.setattr(adapter, "_open", lambda: FullPool())

    def refused(*args, **kwargs):
        raise db.psycopg.OperationalError("connection refused")
    monkeypatch.setattr(db.psycopg, "connect", refused)
    with pytest.raises(store.StoreError) as raised:
        adapter.run("SELECT 1")
    assert not isinstance(raised.value, store.StoreBusy)
    monkeypatch.setattr(db.psycopg, "connect", lambda *args, **kwargs: SimpleNamespace(close=lambda: None))
    with pytest.raises(store.StoreBusy):
        adapter.run("SELECT 1")
