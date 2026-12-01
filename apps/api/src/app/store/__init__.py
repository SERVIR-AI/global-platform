"""Durable id->object persistence — one SQLite file shipped with the server
(cache/mcp/grp.db). Holds runtime RECORD-state only: packs, groundedness reports,
receipts. Human-facing config/registries stay diff-able files, not in here.

This is the state that makes rule 3 (replayable) real. It is NOT the rule-7
retention institution: immutability (append-only) and an open self-hostable
resolver are separate disciplines layered on top later.

Ids are 16 hex, validated on load. Every statement is written here once; the database
behind it is an adapter (db.py), so callers never talk to the database themselves.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from ..config import get_settings
from ..geo.namekey import name_key
from . import db
from .db import StoreBusy, StoreError  # noqa: F401  (callers catch store.StoreBusy)

_ID = re.compile(r"[0-9a-f]{16}")
_TABLES = ("packs", "reports", "receipts")


def _db_path() -> Path:
    d = Path(get_settings().cache_dir) / "mcp"
    d.mkdir(parents=True, exist_ok=True)
    return d / "grp.db"


_SHAPES = {
    **{t: "(id TEXT PRIMARY KEY, created_at TEXT NOT NULL, body TEXT NOT NULL)" for t in _TABLES},
    # Contributions are the one MUTABLE row type (pending -> approved/rejected/
    # withdrawn), so they get their own shape with the columns a review queue
    # filters on; the full record still rides `body` like everything else.
    "contributions": "(id TEXT PRIMARY KEY, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
                     "status TEXT NOT NULL, kind TEXT NOT NULL, contributor_id TEXT NOT NULL, "
                     "body TEXT NOT NULL)",
    # Who an account id is (contrib/people.py): kept for people who contribute, shown to reviewers.
    "people": "(user_id TEXT PRIMARY KEY, email TEXT, name TEXT, source TEXT NOT NULL, "
              "updated_at TEXT NOT NULL)",
    # Submissions prepared in the background (contrib/jobs.py); times are epoch seconds.
    "contribution_jobs": "(id TEXT PRIMARY KEY, "
                         "owner_id TEXT NOT NULL, kind TEXT, lane TEXT NOT NULL, digest TEXT, "
                         "state TEXT NOT NULL, step TEXT, created REAL NOT NULL, started REAL, "
                         "finished REAL, beat REAL, instance TEXT, pid INTEGER, result TEXT)",
    # The hourly cap's slots, one per submission in flight (contrib/staging.py `_caps`).
    "contribution_slots": "(id TEXT PRIMARY KEY, contributor_id TEXT NOT NULL, at TEXT NOT NULL)",
}
SCHEMA = tuple(f"CREATE TABLE IF NOT EXISTS {t} {cols}" for t, cols in _SHAPES.items())
_SQLITE = db.Sqlite(lambda: _db_path(), SCHEMA)


def _db() -> db.Adapter:
    return _SQLITE


def init() -> None:
    """Create the file + schema before serving, so a replicator has a WAL to
    follow from boot rather than from the first receipt."""
    _db().ensure_schema()


def counts() -> dict[str, int]:
    """Rows in each table."""
    return {t: int(_db().run(f"SELECT COUNT(*) FROM {t}")[0][0]) for t in _SHAPES}


def _save(table: str, obj: dict, id_field: str) -> str:
    assert table in _TABLES
    body = json.dumps(obj, sort_keys=True, default=str)
    ident = hashlib.sha256(body.encode() + os.urandom(8)).hexdigest()[:16]
    stored = json.dumps({**obj, id_field: ident}, default=str)
    _db().run(f"INSERT INTO {table}(id, created_at, body) VALUES (?, ?, ?)",
              (ident, datetime.now(timezone.utc).isoformat(), stored))
    return ident


def _load(table: str, ident: str) -> dict | None:
    assert table in _TABLES
    if not ident or not _ID.fullmatch(ident):
        return None
    rows = _db().run(f"SELECT body FROM {table} WHERE id = ?", (ident,))
    if not rows:
        return None
    body = json.loads(rows[0][0])
    # A PREVIEW object (a pack citing a staged contribution, and the reports and
    # receipts minted from it) resolves only for its contributor and reviewers.
    # To anyone else it does not exist — the same answer as an unknown id, so a
    # guessed id reveals nothing (contrib/identity.py, the visibility rule).
    if body.get("staged_by"):
        from ..contrib import identity
        if not identity.current().may_see(body["staged_by"]):
            return None
    return body


def _inherit_preview(obj: dict) -> dict:
    """Reports and receipts carry their pack's preview tag, whoever minted them."""
    if obj.get("staged_by") or not obj.get("pack_id"):
        return obj
    pack = load_pack(obj["pack_id"])
    if pack and pack.get("staged_by"):
        return {**obj, "staged_by": pack["staged_by"], "staged_note": pack.get("staged_note")}
    return obj


def save_pack(pack: dict) -> str:
    # Safety net for every assembly path: a pack citing a staged contribution
    # is a preview owned by whoever assembled it (assemble.py sets this too).
    if not pack.get("staged_by") and any(
            isinstance(c, dict) and c.get("staged_by") for c in pack.get("citations") or []):
        from ..contrib import identity
        pack = {**pack, "staged_by": identity.current().id,
                "staged_note": ("PREVIEW — this pack cites a staged contribution awaiting "
                                "review; visible only to its contributor and to reviewers")}
    return _save("packs", pack, "pack_id")


def load_pack(pack_id: str) -> dict | None:
    return _load("packs", pack_id)


def save_report(report: dict) -> str:
    return _save("reports", _inherit_preview(report), "report_id")


def load_report(report_id: str) -> dict | None:
    return _load("reports", report_id)


def latest_receipt_id(pack: str | None = None) -> str | None:
    """Most recent receipt — the pack manifest points at it as a REAL worked example
    (so a builder resolves a genuine receipt instead of faking a payload). With
    `pack`, only a receipt minted on that pack: a land-cover receipt is no worked
    example of a food-security answer."""
    rows = _db().run("SELECT id, body FROM receipts ORDER BY created_at DESC LIMIT 200")
    for ident, body in rows:                    # never advertise someone's preview
        rec = json.loads(body)
        if rec.get("staged_by"):
            continue
        if pack is not None:
            pk = rec.get("pack")
            if pk is None and rec.get("pack_id"):
                p = load_pack(rec["pack_id"]) or {}
                pk = p.get("pack")
            if pk != pack:
                continue
        return ident
    return None


def list_receipts(place: str | None = None, pack: str | None = None, limit: int = 20) -> list[dict]:
    """Receipts already minted for an area, newest first — what a living page shows
    instead of computing anything: the question, the pack, the target and whether it
    passed. `place` matches the target's place by name (case and accents ignored);
    `pack` narrows to one domain pack. Previews (a pack citing a staged contribution)
    are never listed, the same rule as a direct load."""
    want = name_key(place, split_apostrophes=True) if place else None
    rows = _db().run("SELECT id, created_at, body FROM receipts ORDER BY created_at DESC LIMIT 500")
    out = []
    for ident, created, body in rows:
        rec = json.loads(body)
        if rec.get("staged_by"):
            continue
        if pack is not None and rec.get("pack") != pack:
            continue
        target = rec.get("target") or {}
        if want is not None and name_key(target.get("place"), split_apostrophes=True) != want:
            continue
        out.append({"receipt_id": ident, "question": rec.get("question"), "pack": rec.get("pack"),
                    "target": target, "passed": rec.get("passed"),
                    "evidence_tier": rec.get("evidence_tier"),
                    "minted_at": rec.get("minted_at") or created,
                    "pack_id": rec.get("pack_id"), "report_id": rec.get("report_id")})
        if len(out) >= max(1, min(int(limit or 20), 100)):
            break
    return out


def save_receipt(receipt: dict) -> str:
    return _save("receipts", _inherit_preview(receipt), "receipt_id")


def load_receipt(receipt_id: str) -> dict | None:
    return _load("receipts", receipt_id)


# --- contributions (contrib/staging.py) ---------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def save_contribution(obj: dict) -> str:
    """Insert a new contribution record; returns its id (also written into body)."""
    body = json.dumps(obj, sort_keys=True, default=str)
    ident = hashlib.sha256(body.encode() + os.urandom(8)).hexdigest()[:16]
    now = _now()
    stored = {**obj, "contribution_id": ident, "created_at": now, "updated_at": now}
    _db().run("INSERT INTO contributions(id, created_at, updated_at, status, kind, "
              "contributor_id, body) VALUES (?, ?, ?, ?, ?, ?, ?)",
              (ident, now, now, obj["status"], obj["kind"], obj["contributor_id"],
               json.dumps(stored, default=str)))
    return ident


def update_contribution(ident: str, changes: dict) -> dict | None:
    """Merge `changes` into the record (status/kind/contributor_id columns follow)."""
    cur = load_contribution(ident)
    if cur is None:
        return None
    merged = {**cur, **changes, "updated_at": _now()}
    _db().run("UPDATE contributions SET updated_at = ?, status = ?, kind = ?, "
              "contributor_id = ?, body = ? WHERE id = ?",
              (merged["updated_at"], merged["status"], merged["kind"],
               merged["contributor_id"], json.dumps(merged, default=str), ident))
    return merged


def load_contribution(ident: str) -> dict | None:
    if not ident or not _ID.fullmatch(ident):
        return None
    rows = _db().run("SELECT body FROM contributions WHERE id = ?", (ident,))
    return json.loads(rows[0][0]) if rows else None


def save_person(user_id: str, email: str | None, name: str | None, source: str) -> None:
    """Keep what is known about an account id. A token's name replaces the stored one, so a
    cleared name clears, except that a token without a name leaves a name the operator
    recorded; an e-mail, and anything the operator leaves out, keeps the stored value."""
    keeps = "excluded.name IS NULL AND people.source = 'operator'"
    name_sql = (f"CASE WHEN {keeps} THEN people.name ELSE excluded.name END" if source == "token"
                else "COALESCE(excluded.name, people.name)")
    source_sql = f"CASE WHEN {keeps} THEN people.source ELSE excluded.source END"
    _db().run("INSERT INTO people(user_id, email, name, source, updated_at) VALUES (?, ?, ?, ?, ?) "
              "ON CONFLICT(user_id) DO UPDATE SET email = COALESCE(excluded.email, people.email), "
              f"name = {name_sql}, source = {source_sql}, updated_at = excluded.updated_at",
              (user_id, email, name, source, _now()))


def forget_person(user_id: str) -> bool:
    return _db().rowcount("DELETE FROM people WHERE user_id = ?", (user_id,)) > 0


def contributor_counts() -> dict[str, int]:
    """{contributor id: how many contributions} over every record, most first."""
    rows = _db().run("SELECT contributor_id, COUNT(*) FROM contributions GROUP BY contributor_id "
                     "ORDER BY COUNT(*) DESC, contributor_id")
    return dict(rows)


def load_people(user_ids) -> dict[str, dict]:
    """{user id: {email, name}} for the ids that are known."""
    ids = [u for u in dict.fromkeys(user_ids) if u]
    if not ids:
        return {}
    rows = _db().run(f"SELECT user_id, email, name FROM people WHERE user_id IN "
                     f"({', '.join('?' * len(ids))})", ids)
    return {u: {"email": e, "name": n} for u, e, n in rows}


def list_contributions(status: str | None = None, contributor_id: str | None = None,
                       kind: str | None = None, since: str | None = None) -> list[dict]:
    """Newest first. Filters are AND-ed; None means any."""
    where, args = [], []
    for col, val in (("status", status), ("contributor_id", contributor_id), ("kind", kind)):
        if val:
            where.append(f"{col} = ?")
            args.append(val)
    if since:
        where.append("created_at >= ?")
        args.append(since)
    sql = "SELECT body FROM contributions"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY created_at DESC"
    return [json.loads(r[0]) for r in _db().run(sql, args)]


# --- submission jobs (contrib/jobs.py) ------------------------------------------

JOB_COLUMNS = ("id", "owner_id", "kind", "lane", "digest", "state", "step", "created",
               "started", "finished", "beat", "instance", "pid", "result")
_JOBS = f"SELECT {', '.join(JOB_COLUMNS)} FROM contribution_jobs"


def _job_rows(rows) -> list[dict]:
    return [dict(zip(JOB_COLUMNS, r)) for r in rows]


def add_job(row: dict) -> None:
    cols = [c for c in JOB_COLUMNS if c in row]
    assert len(cols) == len(row), row
    _db().run(f"INSERT INTO contribution_jobs ({', '.join(cols)}) "
              f"VALUES ({', '.join('?' * len(cols))})", [row[c] for c in cols])


def job(ident: str) -> dict | None:
    rows = _job_rows(_db().run(f"{_JOBS} WHERE id = ?", (ident,)))
    return rows[0] if rows else None


def set_job(ident: str, *, only_unfinished: bool = False, **cols) -> None:
    """Set columns of job `ident`; with `only_unfinished`, only while it is queued or running."""
    assert cols and set(cols) <= set(JOB_COLUMNS), cols
    _db().run(f"UPDATE contribution_jobs SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?"
              + (" AND state IN ('queued', 'running')" if only_unfinished else ""),
              [*cols.values(), ident])


def unfinished_jobs() -> list[dict]:
    return _job_rows(_db().run(f"{_JOBS} WHERE state IN ('queued', 'running')"))


def forget_jobs(finished_before: float) -> None:
    """Remove the finished jobs that ended (or were created, if they never ran) before then."""
    _db().run("DELETE FROM contribution_jobs WHERE state NOT IN ('queued', 'running') "
              "AND COALESCE(finished, created) < ?", (finished_before,))


def beat_jobs(instance: str, now: float) -> None:
    _db().run("UPDATE contribution_jobs SET beat = ? WHERE instance = ? "
              "AND state IN ('queued', 'running')", (now, instance))


def jobs_ahead(lane: str, instance: str, created: float) -> int:
    """How many jobs `instance` queued in `lane` before `created`."""
    return int(_db().run("SELECT COUNT(*) FROM contribution_jobs WHERE lane = ? AND "
                         "instance = ? AND state = 'queued' AND created < ?",
                         (lane, instance, created))[0][0])


def same_job(owner_id: str, digest: str, instance: str) -> str | None:
    """The newest unfinished job `owner_id` queued on `instance` with this `digest`."""
    rows = _db().run("SELECT id FROM contribution_jobs WHERE owner_id = ? AND "
                     "digest = ? AND state IN ('queued', 'running') AND instance = ? "
                     "ORDER BY created DESC LIMIT 1", (owner_id, digest, instance))
    return rows[0][0] if rows else None


def owners_jobs(owner_id: str, limit: int) -> list[dict]:
    """The owner's jobs still preparing, or interrupted before they finished, newest first."""
    return _job_rows(_db().run(f"{_JOBS} WHERE owner_id = ? AND "
                               "state IN ('queued', 'running', 'interrupted') "
                               "ORDER BY created DESC LIMIT ?", (owner_id, limit)))


# --- the hourly cap's slots (contrib/staging.py `_caps`) ----------------------------

class _Refused(Exception):
    def __init__(self, problems: list[str]):
        self.problems = problems


def take_slot(contributor_id: str, since: str, at: str, refuse) -> tuple[list[str], str | None]:
    """Check the caps and take a slot in one locked transaction: (problems, slot id). Slots
    older than `since` go first; `refuse(held, pending, recent)` is given the contributor's
    slot times, pending count and record times since `since`, and returns the problems that
    decline the submission, in which case nothing is written."""
    try:
        with _db().transaction(f"slots:{contributor_id}") as tx:
            tx.run("DELETE FROM contribution_slots WHERE at < ?", (since,))
            held = [r[0] for r in tx.run(
                "SELECT at FROM contribution_slots WHERE contributor_id = ?", (contributor_id,))]
            pending = tx.run("SELECT COUNT(*) FROM contributions WHERE status = 'pending' "
                             "AND contributor_id = ?", (contributor_id,))[0][0]
            recent = [r[0] for r in tx.run(
                "SELECT created_at FROM contributions WHERE contributor_id = ? AND created_at >= ?",
                (contributor_id, since))]
            problems = refuse(held, pending, recent)
            if problems:
                raise _Refused(problems)
            slot = os.urandom(8).hex()
            tx.run("INSERT INTO contribution_slots(id, contributor_id, at) VALUES (?, ?, ?)",
                   (slot, contributor_id, at))
    except _Refused as no:
        return no.problems, None
    return [], slot


def release_slot(slot: str | None) -> None:
    if slot:
        _db().run("DELETE FROM contribution_slots WHERE id = ?", (slot,))
