"""The database behind the store: the store (__init__.py) writes every statement and keeps every
rule; an adapter opens connections, runs one statement or one transaction, applies the schema
migrations, and turns the driver's errors into the store's own, so callers never see the driver."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, ContextManager, Iterator, Protocol, Sequence

BUSY_S = 5.0                    # how long a statement waits for a lock before StoreBusy


class StoreError(Exception):
    """The store could not do it."""


class StoreBusy(StoreError):
    """A lock did not free in time, or the database was too busy to take the call; the same call
    may work in a moment."""


class Tx(Protocol):
    def run(self, sql: str, args: Sequence = ()) -> list[tuple]: ...
    def rowcount(self, sql: str, args: Sequence = ()) -> int: ...


class Adapter(Tx, Protocol):
    def transaction(self, lock: str) -> ContextManager[Tx]: ...
    def ensure_schema(self) -> None: ...


def read_migrations(folder: Path) -> list[tuple[int, str, list[str]]]:
    """The numbered migrations in `folder`, oldest first: (version, name, statements). A file is
    NNNN_name.sql; comments start with --, and each statement ends with a semicolon."""
    steps = []
    for f in sorted(folder.glob("[0-9]*.sql")):
        text = "\n".join(line.split("--", 1)[0] for line in f.read_text(encoding="utf-8").splitlines())
        steps.append((int(f.name.split("_", 1)[0]), f.stem,
                      [s.strip() for s in text.split(";") if s.strip()]))
    return steps


def _migrate(tx: Tx, steps) -> None:
    """Apply the steps `schema_migrations` does not list yet, in order, in the caller's locked
    transaction, so two processes starting at once apply each step once."""
    tx.run("CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, "
           "name TEXT NOT NULL, applied_at TEXT NOT NULL)")
    done = {row[0] for row in tx.run("SELECT version FROM schema_migrations")}
    for version, name, statements in steps:
        if version in done:
            continue
        for statement in statements:
            tx.run(statement)
        tx.run("INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
               (version, name, datetime.now(timezone.utc).isoformat()))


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
    first time this process opens it."""

    def __init__(self, path: Callable[[], Path], migrations: Path):
        self._path, self._steps = path, read_migrations(migrations)
        self._ready: set[Path] = set()

    def _open(self, path: Path) -> sqlite3.Connection:
        con = sqlite3.connect(path, timeout=BUSY_S)
        con.execute("PRAGMA journal_mode=WAL")
        return con

    def _connect(self) -> sqlite3.Connection:
        path = self._path()
        if path not in self._ready:
            con = self._open(path)
            con.isolation_level = None
            try:
                con.execute("BEGIN IMMEDIATE")
                _migrate(_SqliteTx(con), self._steps)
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

    def ensure_schema(self) -> None:
        self._call(lambda con: None)
