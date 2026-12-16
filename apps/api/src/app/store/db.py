"""The database behind the store: the store (__init__.py) writes every statement and keeps every
rule; an adapter opens connections, runs one statement or one transaction, applies the schema
migrations, and turns the driver's errors into the store's own, so callers never see the driver."""

from __future__ import annotations

import atexit
import hashlib
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Callable, ContextManager, Iterator, Protocol, Sequence

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg_pool import ConnectionPool, PoolTimeout

BUSY_S = 5.0                    # how long a statement waits for a lock before StoreBusy
POOL_SIZE = 8                   # Postgres connections per worker process
MIGRATE_S = 300.0               # how long a starting process waits while another migrates


class StoreError(Exception):
    """The store could not do it."""


class StoreBusy(StoreError):
    """A lock did not free in time, or the database was too busy to take the call; the same call
    may work in a moment."""


class Tx(Protocol):
    def run(self, sql: str, args: Sequence = ()) -> list[tuple]: ...
    def rowcount(self, sql: str, args: Sequence = ()) -> int: ...


class Adapter(Tx, Protocol):
    engine: str
    list_tables: str        # SQL: the database's tables, one name per row
    list_columns: str       # SQL, one ? for a table: (column, in the primary key or not), in order
    def transaction(self, lock: str) -> ContextManager[Tx]: ...
    def snapshot(self) -> ContextManager[Tx]: ...
    def ensure_schema(self) -> None: ...
    def location(self) -> str: ...  # which database, never its password


# --- migrations ----------------------------------------------------------------------------

def read_migrations(folder: Path) -> list[tuple[int, str, list[str]]]:
    """The numbered migrations in `folder`, oldest first: (version, name, statements). A file is
    NNNN_name.sql; comments start with --, and each statement ends with a semicolon, so neither
    may appear inside a statement."""
    steps = []
    for f in sorted(folder.glob("[0-9]*.sql")):
        text = "\n".join(line.split("--", 1)[0] for line in f.read_text(encoding="utf-8").splitlines())
        steps.append((int(f.name.split("_", 1)[0]), f.stem,
                      [s.strip() for s in text.split(";") if s.strip()]))
    return steps


def _migrate(tx: Tx, steps, has_table: str) -> None:
    """Apply the steps `schema_migrations` does not list yet, in order, in the caller's locked
    transaction, so two processes starting at once apply each step once. A start with nothing to
    apply runs no DDL, so the server's database user needs no right to create tables."""
    if not tx.run(has_table):
        tx.run("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, "
               "name TEXT NOT NULL, applied_at TEXT NOT NULL)")
    done = {row[0] for row in tx.run("SELECT version FROM schema_migrations")}
    for version, name, statements in steps:
        if version in done:
            continue
        for statement in statements:
            tx.run(statement)
        tx.run("INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
               (version, name, datetime.now(timezone.utc).isoformat()))


# --- SQLite: the way back during the switch -------------------------------------------------

@contextmanager
def _sqlite_errors() -> Iterator[None]:
    try:
        yield
    except sqlite3.Error as exc:
        busy = getattr(exc, "sqlite_errorname", "").startswith(("SQLITE_BUSY", "SQLITE_LOCKED"))
        raise (StoreBusy if busy else StoreError)(str(exc)) from exc


class _SqliteTx:
    def __init__(self, con: sqlite3.Connection):
        self._con = con

    def run(self, sql: str, args: Sequence = ()) -> list[tuple]:
        with _sqlite_errors():
            return self._con.execute(sql, args).fetchall()

    def rowcount(self, sql: str, args: Sequence = ()) -> int:
        with _sqlite_errors():
            return self._con.execute(sql, args).rowcount


class Sqlite:
    """One file and a fresh connection per call, in WAL mode, which keeps concurrent requests
    and processes safe. `path` is asked on every call; a file gets the migrations it lacks the
    first time this process opens it. Opened `read_only`, the file must exist, and no table or row
    of it is written, not even by a migration."""

    engine = "sqlite"
    has_migrations = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
    list_tables = "SELECT name FROM sqlite_master WHERE type = 'table' AND substr(name, 1, 7) != 'sqlite_'"
    list_columns = "SELECT name, pk > 0 FROM pragma_table_info(?) ORDER BY cid"

    def __init__(self, path: Callable[[], Path], migrations: Path, read_only: bool = False):
        self._path, self._steps, self._read_only = path, read_migrations(migrations), read_only
        self._ready: set[Path] = set()

    def location(self) -> str:
        return f"the SQLite file {self._path()}"

    def _open(self, path: Path) -> sqlite3.Connection:
        if self._read_only:
            return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=BUSY_S)
        con = sqlite3.connect(path, timeout=BUSY_S)
        con.execute("PRAGMA journal_mode=WAL")
        return con

    def _connect(self) -> sqlite3.Connection:
        path = self._path()
        if path not in self._ready and not self._read_only:
            con = self._open(path)
            con.isolation_level = None
            try:
                con.execute("BEGIN IMMEDIATE")
                _migrate(_SqliteTx(con), self._steps, self.has_migrations)
                con.execute("COMMIT")
            finally:
                con.close()
            self._ready.add(path)
        return self._open(path)

    def _call(self, use):
        with _sqlite_errors():
            con = self._connect()
            try:
                with con:
                    return use(con)
            finally:
                con.close()

    def run(self, sql: str, args: Sequence = ()) -> list[tuple]:
        return self._call(lambda con: con.execute(sql, args).fetchall())

    def rowcount(self, sql: str, args: Sequence = ()) -> int:
        return self._call(lambda con: con.execute(sql, args).rowcount)

    @contextmanager
    def transaction(self, lock: str) -> Iterator[_SqliteTx]:
        """BEGIN IMMEDIATE takes the file's one write lock before the first read, across threads
        and processes; `lock` names the lock for an engine that has more than one."""
        with _sqlite_errors():
            con = self._connect()
            con.isolation_level = None
            try:
                con.execute("BEGIN IMMEDIATE")
                yield _SqliteTx(con)
                con.execute("COMMIT")
            finally:
                con.close()                             # without the COMMIT, closing rolls back

    @contextmanager
    def snapshot(self) -> Iterator[_SqliteTx]:
        """Reads that all see the file as it was at the first of them: one read transaction."""
        with _sqlite_errors():
            con = self._connect()
            con.isolation_level = None
            try:
                con.execute("BEGIN")
                yield _SqliteTx(con)
            finally:
                con.close()

    def ensure_schema(self) -> None:
        self._call(lambda con: None)


# --- Postgres ---------------------------------------------------------------------------------

_BUSY_SQLSTATES = {
    "55P03",    # lock_not_available: a lock did not free within lock_timeout
    "40P01",    # deadlock_detected
    "40001",    # serialization_failure
    "53300",    # too_many_connections
    "57P03",    # cannot_connect_now: the server is starting up or shutting down
}


def _mapped(exc: psycopg.Error) -> StoreError:
    return (StoreBusy if exc.sqlstate in _BUSY_SQLSTATES else StoreError)(str(exc))


@contextmanager
def _postgres_errors(url: str) -> Iterator[None]:
    try:
        yield
    except PoolTimeout as exc:
        # No connection came free within BUSY_S: busy if the database still answers a new
        # connection, an error if it does not (down, moved, or the password changed).
        try:
            psycopg.connect(url, connect_timeout=2).close()
        except psycopg.Error as down:
            raise _mapped(down) from exc
        raise StoreBusy(str(exc)) from exc
    except psycopg.Error as exc:
        raise _mapped(exc) from exc


@lru_cache(maxsize=512)
def _pg(sql: str) -> str:
    """The store's statement with psycopg's placeholders: ? becomes %s, a literal % doubles."""
    return sql.replace("%", "%%").replace("?", "%s")


def _ms(seconds: float) -> str:
    return f"{int(seconds * 1000)}ms"


def _configure(con: psycopg.Connection) -> None:
    """Every new connection: a statement gives up on a lock after BUSY_S, as on SQLite, and a
    transaction is READ COMMITTED whatever the server's default, so the cap's read after its
    lock sees the slot the previous holder committed."""
    con.execute("SELECT set_config('lock_timeout', %s, false)", (_ms(BUSY_S),))
    con.isolation_level = psycopg.IsolationLevel.READ_COMMITTED


def _configure_read_only(con: psycopg.Connection) -> None:
    _configure(con)
    con.execute("SELECT set_config('default_transaction_read_only', 'on', false)")


def _lock(con: psycopg.Connection, name: str, wait_s: float | None = None) -> None:
    """Take the transaction's advisory lock for `name`, waiting at most `wait_s` (BUSY_S unless
    given); the statements after it wait at most BUSY_S for their own locks."""
    key = int.from_bytes(hashlib.blake2b(name.encode(), digest_size=8).digest(), "big", signed=True)
    con.execute("SELECT set_config('lock_timeout', %s, true)", (_ms(wait_s or BUSY_S),))
    con.execute("SELECT pg_advisory_xact_lock(%s)", (key,))
    if wait_s:
        con.execute("SELECT set_config('lock_timeout', %s, true)", (_ms(BUSY_S),))


class _PostgresTx:
    def __init__(self, con: psycopg.Connection):
        self._con = con

    def run(self, sql: str, args: Sequence = ()) -> list[tuple]:
        cur = self._con.execute(_pg(sql), args)
        return cur.fetchall() if cur.description else []

    def rowcount(self, sql: str, args: Sequence = ()) -> int:
        return self._con.execute(_pg(sql), args).rowcount


class Postgres:
    """Postgres through psycopg 3, with a pool of up to POOL_SIZE connections per process, opened
    on first use, so each worker process opens its own; a connection the server has closed is
    replaced when it is handed out. A statement runs on its own in autocommit; a transaction
    first takes the advisory lock named by `lock`, the way BEGIN IMMEDIATE holds SQLite's one
    write lock, but per name, so one contributor's calls queue and others' do not. Opened
    `read_only`, every statement runs read-only and no migration runs."""

    engine = "postgres"
    has_migrations = ("SELECT 1 FROM pg_catalog.pg_tables WHERE schemaname = current_schema() "
                      "AND tablename = 'schema_migrations'")
    list_tables = "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = current_schema()"
    list_columns = ("SELECT a.attname, COALESCE(i.indisprimary, false) FROM pg_catalog.pg_attribute a "
                    "LEFT JOIN pg_catalog.pg_index i ON i.indrelid = a.attrelid AND i.indisprimary "
                    "AND a.attnum = ANY(i.indkey) WHERE a.attrelid = to_regclass(quote_ident(current_schema()) "
                    "|| '.' || quote_ident(?)) AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum")

    def __init__(self, url: str, migrations: Path, read_only: bool = False):
        try:
            parts = conninfo_to_dict(url)
        except psycopg.Error:
            parts = {}
        host, port = parts.get("host", "localhost"), str(parts.get("port", 5432))
        if not parts or "@" in host + parts.get("dbname", "") or not port.isdigit():
            # said without the URL, which may hold a password the parse split in the wrong place
            raise StoreError("the database URL does not parse; percent-encode its password, or keep it out of the URL")
        self._location = f"the Postgres database {parts.get('dbname', '')} on {host}:{port}"
        self._url, self._steps, self._read_only = url, read_migrations(migrations), read_only
        self._pool: ConnectionPool | None = None
        self._opening = threading.Lock()

    def location(self) -> str:
        return self._location

    def _open(self) -> ConnectionPool:
        with self._opening:
            if self._pool is None:
                pool = ConnectionPool(self._url, min_size=1, max_size=POOL_SIZE, open=False,
                                      timeout=BUSY_S, kwargs={"autocommit": True},
                                      configure=_configure_read_only if self._read_only else _configure,
                                      check=ConnectionPool.check_connection, name="store")
                try:
                    try:
                        pool.open(wait=True, timeout=BUSY_S)
                    except PoolTimeout as exc:
                        raise StoreError(f"could not connect to {self.location()} within {BUSY_S:g} s; "
                                         "the psycopg.pool warnings say why") from exc
                    if not self._read_only:
                        with pool.connection() as con, con.transaction():
                            _lock(con, "schema", wait_s=MIGRATE_S)
                            _migrate(_PostgresTx(con), self._steps, self.has_migrations)
                except BaseException:
                    pool.close()
                    raise
                atexit.register(pool.close)
                self._pool = pool
            return self._pool

    def close(self) -> None:
        """Close the connections; the next call opens them again."""
        with self._opening:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.close()

    def run(self, sql: str, args: Sequence = ()) -> list[tuple]:
        with _postgres_errors(self._url), self._open().connection() as con:
            return _PostgresTx(con).run(sql, args)

    def rowcount(self, sql: str, args: Sequence = ()) -> int:
        with _postgres_errors(self._url), self._open().connection() as con:
            return _PostgresTx(con).rowcount(sql, args)

    @contextmanager
    def transaction(self, lock: str) -> Iterator[_PostgresTx]:
        with _postgres_errors(self._url), self._open().connection() as con, con.transaction():
            _lock(con, lock)
            yield _PostgresTx(con)

    @contextmanager
    def snapshot(self) -> Iterator[_PostgresTx]:
        """Reads that all see the database as it was at the first of them: one REPEATABLE READ,
        READ ONLY transaction."""
        with _postgres_errors(self._url), self._open().connection() as con, con.transaction():
            con.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            yield _PostgresTx(con)

    def ensure_schema(self) -> None:
        with _postgres_errors(self._url):
            self._open()
