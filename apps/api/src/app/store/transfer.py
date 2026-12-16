"""Copies the store from one database to another and compares the two, for the switch to Postgres
and the way back. Everything is read from one snapshot of the source, which is never written.
Packs, reports and receipts are append-only, so the destination gets the rows it lacks and a
second run copies only what is new; the other tables are replaced, together in one transaction.
A destination holding packs, reports, receipts or contributions that the source lacks has served
since the source was taken, and the copy is refused. Nothing else may write to the destination
meanwhile.

    python -m app.store.transfer --from SOURCE --to DESTINATION [--compare-only]

Each is a SQLite file or a postgresql:// URL. Keep the password out of the URL (PGPASSWORD or
~/.pgpass), since other users of the host can read a command line, and run it as the server's
user, since reading a SQLite file can leave its WAL's side files beside it. Exit 0: the
destination matches the source; 1: it does not; 2: refused or failed."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Callable

from . import _TABLES as _APPEND_ONLY, MIGRATIONS
from .db import Adapter, Postgres, Sqlite, StoreError, Tx

ROWS_PER_READ = 100                                     # one pack can hold several MB
_NEVER_DELETED = (*_APPEND_ONLY, "contributions")       # no statement in the store deletes these


class CopyRefused(StoreError):
    """The copy would lose rows or mix up two databases; nothing was copied."""


@dataclass
class Comparison:
    table: str
    rows: int                   # at the source
    missing: int                # at the source, not at the destination
    extra: int                  # at the destination, not at the source
    different: int              # on both sides, with other values

    @property
    def same(self) -> bool:
        return not (self.missing or self.extra or self.different)


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _tables(adapter: Adapter) -> dict[str, list[tuple[str, bool]]]:
    """{table: [(column, in the primary key)]}; schema_migrations is each database's own."""
    names = sorted(r[0] for r in adapter.run(adapter.list_tables) if r[0] != "schema_migrations")
    return {t: [(c, bool(k)) for c, k in adapter.run(adapter.list_columns, (t,))] for t in names}


def _layout(source: Adapter, destination: Adapter) -> dict[str, tuple[list[str], str]]:
    """{table: (columns, key)}, when both hold the same tables, columns and one-column keys."""
    source_tables, destination_tables = _tables(source), _tables(destination)
    if source_tables.keys() != destination_tables.keys():
        raise CopyRefused(f"the tables differ: {sorted(source_tables.keys() - destination_tables.keys())} only at "
                          f"the source, {sorted(destination_tables.keys() - source_tables.keys())} only at the "
                          "destination")
    layout = {}
    for table, columns in source_tables.items():
        keys = [c for c, k in columns if k]
        if sorted(columns) != sorted(destination_tables[table]) or len(keys) != 1:
            raise CopyRefused(f"{table}: the columns or the primary key differ, or the key is not one column")
        layout[table] = ([c for c, _ in columns], keys[0])
    return layout


def _pages(reader: Tx, table: str, columns: list[str], key: str):
    """The table's rows, ROWS_PER_READ at a time, in key order."""
    select, at = f"SELECT {', '.join(map(_quoted, columns))} FROM {_quoted(table)}", columns.index(key)
    rows = reader.run(f"{select} ORDER BY {_quoted(key)} LIMIT ?", (ROWS_PER_READ,))
    while rows:
        yield rows
        if len(rows) < ROWS_PER_READ:
            return
        rows = reader.run(f"{select} WHERE {_quoted(key)} > ? ORDER BY {_quoted(key)} LIMIT ?",
                          (rows[-1][at], ROWS_PER_READ))


def _keys(reader: Tx, table: str, key: str) -> set:
    return {r[0] for r in reader.run(f"SELECT {_quoted(key)} FROM {_quoted(table)}")}


def _insert(table: str, columns: list[str]) -> str:
    return (f"INSERT INTO {_quoted(table)} ({', '.join(map(_quoted, columns))}) "
            f"VALUES ({', '.join('?' * len(columns))})")


def _copy(view: Tx, destination: Adapter, layout, print_line: Callable[[str], None]) -> dict[str, int]:
    present = {t: _keys(destination, t, layout[t][1]) for t in _NEVER_DELETED if t in layout}
    if newer := [t for t, keys in present.items() if keys - _keys(view, t, layout[t][1])]:
        raise CopyRefused(f"the destination holds {', '.join(newer)} that the source lacks: it has served since "
                          "the source was taken, or the two are swapped")
    written = {}
    for table in (t for t in layout if t in _APPEND_ONLY):
        (columns, key), start, written[table] = layout[table], time.monotonic(), 0
        at = columns.index(key)
        for page in _pages(view, table, columns, key):
            if new := [row for row in page if row[at] not in present[table]]:
                with destination.transaction("copy") as tx:
                    for row in new:
                        tx.run(f"{_insert(table, columns)} ON CONFLICT ({_quoted(key)}) DO NOTHING", row)
                written[table] += len(new)
        print_line(f"{table}: {written[table]:,} rows copied in {time.monotonic() - start:.1f} s")
    start, replaced = time.monotonic(), [t for t in layout if t not in _APPEND_ONLY]
    with destination.transaction("copy") as tx:
        for table in replaced:
            columns, key = layout[table]
            tx.run(f"DELETE FROM {_quoted(table)}")
            written[table] = 0
            for page in _pages(view, table, columns, key):
                for row in page:
                    tx.run(_insert(table, columns), row)
                written[table] += len(page)
    print_line(f"{', '.join(replaced)}: replaced, {sum(written[t] for t in replaced):,} rows "
               f"in {time.monotonic() - start:.1f} s")
    return written


def _digests(reader: Tx, table: str, columns: list[str], key: str) -> dict[str, bytes]:
    at = columns.index(key)
    return {row[at]: hashlib.sha256(json.dumps(row, ensure_ascii=False).encode("utf-8", "surrogatepass")).digest()
            for page in _pages(reader, table, columns, key) for row in page}


def _compare(view: Tx, destination: Adapter, table: str, columns: list[str], key: str) -> Comparison:
    source_rows, destination_rows = _digests(view, table, columns, key), _digests(destination, table, columns, key)
    shared = source_rows.keys() & destination_rows.keys()
    return Comparison(table, len(source_rows), len(source_rows.keys() - shared), len(destination_rows.keys() - shared),
                      sum(source_rows[k] != destination_rows[k] for k in shared))


def copy_store(source: Adapter, destination: Adapter, *, compare_only: bool = False,
               print_line: Callable[[str], None] = lambda line: None) -> tuple[dict[str, int], list[Comparison]]:
    """Copy every table from one snapshot of the source, unless `compare_only`, then compare the
    destination with that same snapshot: ({table: rows written}, the comparisons). The destination
    gets its migrations before anything is copied."""
    if not compare_only:
        destination.ensure_schema()
    layout = _layout(source, destination)
    with source.snapshot() as view:
        written = {} if compare_only else _copy(view, destination, layout, print_line)
        return written, [_compare(view, destination, table, *layout[table]) for table in layout]


_POSTGRES_URL = ("postgresql://", "postgres://")


def _open(name: str, read_only: bool) -> Adapter:
    if name.startswith(_POSTGRES_URL):
        return Postgres(name, MIGRATIONS / "postgres", read_only=read_only)
    if "://" in name:                           # not echoed: a URL can hold a password
        raise CopyRefused("a database is a SQLite file or a postgresql:// URL")
    path = Path(name).expanduser().resolve()
    return Sqlite(lambda: path, MIGRATIONS / "sqlite", read_only=read_only)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.store.transfer",
                                     description="Copy the store to another database, then compare the two.")
    parser.add_argument("--from", dest="source", required=True, help="a SQLite file or a postgresql:// URL, only read")
    parser.add_argument("--to", dest="destination", required=True, help="a SQLite file or a postgresql:// URL")
    parser.add_argument("--compare-only", action="store_true", help="compare the two and write nothing")
    args = parser.parse_args(argv)
    print_line, start = partial(print, flush=True), time.monotonic()
    try:
        source, destination = _open(args.source, read_only=True), _open(args.destination, read_only=True)
        if source.location() == destination.location():
            raise CopyRefused(f"--from and --to name the same database, {source.location()}")
        if not args.compare_only:
            new_file = not args.destination.startswith(_POSTGRES_URL) and not Path(args.destination).expanduser().exists()
            if not new_file and (foreign := set(_tables(destination)) - set(_tables(source))):
                raise CopyRefused(f"{destination.location()} holds tables that are not the store's: {sorted(foreign)}")
            if new_file:
                Path(args.destination).expanduser().touch(mode=0o600)   # it will hold contributors' e-mail addresses
            destination = _open(args.destination, read_only=False)
        print_line(f"from {source.location()} to {destination.location()}"
                   + (", comparing only" if args.compare_only else ""))
        _, comparisons = copy_store(source, destination, compare_only=args.compare_only, print_line=print_line)
    except Exception as exc:
        print(f"{'refused' if isinstance(exc, CopyRefused) else 'failed'}: {exc}", file=sys.stderr)
        return 2
    for c in comparisons:
        print_line(f"{c.table}: {c.rows:,} rows, " + ("the same on both sides" if c.same else
                   f"{c.missing:,} missing at the destination, {c.extra:,} extra there, {c.different:,} different"))
    mismatched = [c.table for c in comparisons if not c.same]
    print_line(f"done in {time.monotonic() - start:.1f} s: "
               + (f"MISMATCH in {', '.join(mismatched)}" if mismatched else "the destination matches the source"))
    return 1 if mismatched else 0


if __name__ == "__main__":
    sys.exit(main())
