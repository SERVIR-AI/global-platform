"""The database behind the store: the store (__init__.py) writes every statement and keeps every
rule; an adapter opens connections, runs one statement or one transaction, creates the schema,
and turns the driver's errors into the store's own, so callers never see the driver."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, ContextManager, Iterator, Protocol, Sequence

BUSY_S = 5.0                    # how long a statement waits for a lock before StoreBusy


class StoreError(Exception):
    """The store could not do it."""


class StoreBusy(StoreError):
    """The database was busy or could not be opened; the same call may work in a moment."""


class Tx(Protocol):
    def run(self, sql: str, args: Sequence = ()) -> list[tuple]: ...
    def count(self, sql: str, args: Sequence = ()) -> int: ...


class Adapter(Protocol):
    def run(self, sql: str, args: Sequence = ()) -> list[tuple]: ...
    def count(self, sql: str, args: Sequence = ()) -> int: ...
    def transaction(self, lock: str) -> ContextManager[Tx]: ...
    def ensure_schema(self) -> None: ...


@contextmanager
def _sqlite_errors() -> Iterator[None]:
    try:
        yield
    except sqlite3.OperationalError as exc:            # locked, busy, the file will not open
        raise StoreBusy(str(exc)) from exc
    except sqlite3.Error as exc:
        raise StoreError(str(exc)) from exc


class _SqliteTx:
    def __init__(self, con: sqlite3.Connection):
        self._con = con

    def run(self, sql: str, args: Sequence = ()) -> list[tuple]:
        with _sqlite_errors():
            return self._con.execute(sql, args).fetchall()

    def count(self, sql: str, args: Sequence = ()) -> int:
        with _sqlite_errors():
            return self._con.execute(sql, args).rowcount


class Sqlite:
    """One file and a fresh connection per call, in WAL mode, which keeps concurrent requests
    and processes safe; the schema is made on every connection. `path` is asked on every call."""

    def __init__(self, path: Callable[[], Path], schema: Sequence[str]):
        self._path, self._schema = path, tuple(schema)

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self._path(), timeout=BUSY_S)
        con.execute("PRAGMA journal_mode=WAL")
        for ddl in self._schema:
            con.execute(ddl)
        return con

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

    def count(self, sql: str, args: Sequence = ()) -> int:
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
