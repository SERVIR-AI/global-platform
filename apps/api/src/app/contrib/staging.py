"""Contributions over the MCP: staged, previewable by their contributor, live only
after a reviewer says so.

The gate is the same one the CLI runs (sources/tables/rasters validators) — a
submission with problems is refused with every problem named and nothing is
stored. A clean submission is stored as `pending` AND staged for preview: the
artefact is really there, tagged `staged_by`, and the visibility rule
(contrib/identity.py) shows it to its contributor and to reviewers only. So a
contributor tests exactly what an analyst will see, and nobody else sees it
until approval lands it through the same gate without the tag.

Removal semantics follow contrib/removal.py: rejecting or withdrawing stops
future use; a document's raw archive is kept so any receipt the contributor
minted while previewing stays replayable.
"""

from __future__ import annotations

import re

import hashlib
import logging
import math
import os
from datetime import datetime, timedelta, timezone

from .. import store
from . import catalog_io, fetch_policy, identity, people, prepare, sources
from . import methods as _methods

log = logging.getLogger(__name__)

_ATTESTED = ("title", "description", "source", "license", "vintage", "countries")


def _missing(k: str) -> str:
    """A missing field named in the decline. The provenance fields are the contributor's
    attestation, so the decline says to ask for them rather than compose them."""
    base = f"missing required field '{k}'"
    if k in _ATTESTED:
        return base + " — the contributor's own words: ASK them for it; never compose it on their behalf"
    return base



KINDS = ("document", "table", "feed", "raster", "vector", "weights", "amend", "method")
FORM_CALL = ("contribute_submit(kind=<kind>) with no manifest returns that kind's form and "
             "stores nothing")


def _unknown_kind(kind: str) -> str:
    return (f"unknown kind {kind!r} — over the MCP you can contribute: " + ", ".join(KINDS)
            + " (packs stay on the developer path)")
STATUSES = ("pending", "approved", "rejected", "withdrawn", "failed")
# Contributions waiting for review per contributor: GRP_CONTRIB_PENDING_CAP; submissions
# per contributor per rolling hour: GRP_CONTRIB_HOURLY_CAP (config.py).

_HISTORY = ("removal stops future use, it does not rewrite history — packs and "
            "receipts minted while the preview was live stay replayable")

PREVIEW = "UNREVIEWED PREVIEW"


def _preview_review(rec: dict) -> str:
    """The `review` every staged artefact carries — the field each reader already
    puts into a citation ("Review: …") — so a citation of a staged source says it is
    an unreviewed preview, not only the pack around it. A source held for a human
    (a licence, personal data) was usable by its contributor at once and cited like
    an approved one."""
    hold = rec.get("held_for_review")
    return (f"{PREVIEW} — staged contribution {rec.get('contribution_id')}, not yet approved "
            "by a reviewer; served only to its contributor and to reviewers"
            + (f"; held for a human reviewer because {hold}" if hold else ""))


def _as_preview(row: dict) -> dict:
    """A staged row as a reader gets it: marked, including rows staged before the
    marker existed (they are rebuilt from their records after a restart)."""
    if str(row.get("review") or "").startswith(PREVIEW):
        return row
    return {**row, "review": _preview_review({"contribution_id": row.get("contribution_id")})}


def cited_review(meta: dict) -> str | None:
    """The review a citation states for a source (a document's metadata, a feed row): a
    staged one says UNREVIEWED PREVIEW in these words — including one staged before
    the marker existed — and a landed one its own review, if any."""
    meta = meta or {}
    if meta.get("staged_by"):
        return _as_preview(meta)["review"]
    return meta.get("review") or None


def _landed_preview(preview: dict | None) -> dict:
    """The record's preview once it has landed: the staged row it shows no longer
    says "not yet approved" beside status approved."""
    out = dict(preview or {})
    for k in ("row", "entry", "passport"):
        part = out.get(k)
        if isinstance(part, dict) and str(part.get("review") or "").startswith(PREVIEW):
            out[k] = {kk: vv for kk, vv in part.items() if kk != "review"}
    return out


class Declined(Exception):
    """A submission the platform will not stage; the message says why."""


# --------------------------------------------------------------------------- kinds

DOCUMENT_FIELDS = {
    "required": {
        "pack": "the domain pack whose library receives it (e.g. food-security)",
        "url": "where the platform can fetch the original — the PDF/DOCX/TXT file itself, not "
               "the page about it (http/https, public host; a Google Drive share link works "
               "when the file is shared with Anyone with the link, and so does a Google Docs "
               "document link shared that way — it is fetched as an export)",
        "source": "publisher, e.g. NOAA CPC",
        "title": "the document's title",
        "pub_date": "publication date as YYYY-MM or YYYY-MM-DD, quoted as text — or 'unstated' "
                    "when the document does not say (an honest 'unstated' beats a guessed date)",
        "temporal": "forecast | retrospective — gates what may be cited as an outlook",
        "validation": "multi-agency-consensus | peer-reviewed | single-agency | "
                      "official-statistic | unvalidated (say unvalidated rather than invent one)",
    },
    "optional": {
        "usage_notes": "a few lines the consuming analyst reads when citing it (max 500 chars)",
        "doc_type": "free tag, e.g. enso-status, bulletin, assessment",
        "event": "event window tag, e.g. elnino-2023-24",
        "countries": "list of country names the document covers",
        "crops": "list of crops the document covers",
        "filename": "override for the archived filename (extension decides the parser)",
    },
}


def _validate_document(manifest) -> list[str]:
    if not isinstance(manifest, dict):
        return ["manifest must be a mapping of provenance fields"]
    m = dict(manifest)
    problems = []
    if m.pop("file", None):
        problems.append("'file' is not accepted over the MCP — the platform cannot read "
                        "your disk; give a 'url' it can fetch instead")
    problems += sources.validate_entry(m)
    if m.get("url") and not any("'url'" in p for p in problems):
        problems += fetch_policy.check_url(m["url"])
    return problems


def _document_meta(m: dict) -> dict:
    meta = {k: m[k] for k in ("source", "title", "pub_date", "temporal", "validation", "url")}
    meta |= {k: m[k] for k in ("event", "countries", "crops", "doc_type", "usage_notes", "review")
             if m.get(k)}
    return meta


def _prepare_document(m: dict) -> dict:
    """Fetch, extract, duplicate-check — BEFORE anything is stored. Raises Declined."""
    from ..rag import docloader
    corpus, why = sources._corpus_for(m["pack"])
    if corpus is None:
        raise Declined(why)
    try:
        raw, fname = fetch_policy.fetch(m["url"], max_bytes=_other_cap())
    except fetch_policy.FetchRefused as exc:
        raise Declined(str(exc)) from None
    except Exception as exc:
        raise Declined(f"could not fetch {m['url']}: {type(exc).__name__}: {exc}") from None
    fname = m.get("filename") or fname
    # Checked on the bytes before a parser is chosen by the name: a landing page, or
    # a challenge page served at a .pdf URL, read as "unreadable PDF ... Stream has
    # ended unexpectedly", which told the contributor nothing.
    if docloader.is_web_page(raw):
        raise Declined(f"{m['url']} returned a web page, not a document — give the PDF's own "
                       "link (the file, not the page about it), or download it and share it "
                       "from Google Drive (Anyone with the link). A web page whose text IS the "
                       "document is not accepted: save it as PDF or text and share that")
    try:
        text = docloader.extract_text(raw, fname)
    except Exception as exc:
        raise Declined(f"could not extract text from {fname!r}: "
                       f"{type(exc).__name__}: {exc}") from None
    doc_id = hashlib.sha1(text.encode()).hexdigest()[:16]
    existing = corpus.find(doc_id)
    if existing:
        owner = existing["metadata"].get("staged_by")
        if not owner:
            raise Declined(f"this document is already in the {corpus.name} library as "
                           f"doc_id {doc_id} — nothing to contribute")
        if owner != identity.current().id:
            raise Declined("this document is already staged by another contributor")
        raise Declined(f"you already staged this document as contribution "
                       f"{existing['metadata'].get('contribution_id')} — withdraw it "
                       "first, or wait for the review")
    return {"raw": raw, "fname": fname, "text": text, "doc_id": doc_id, "corpus": corpus,
            "emails": len(set(_EMAIL.findall(text)))}


# Personal data in a document's text: staff names come with their addresses.
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")


def _stage_document(rec: dict, prepared: dict) -> dict:
    """Ingest with the staged tag; the record exists, so its id rides the metadata."""
    corpus = prepared["corpus"]
    meta = _document_meta(rec["manifest"]) | {"staged_by": rec["contributor_id"],
                                              "contribution_id": rec["contribution_id"],
                                              "review": _preview_review(rec)}
    out = corpus.ingest(prepared["text"], meta, raw=prepared["raw"], filename=prepared["fname"])
    # corpus_document reads one pack's library and defaults to food-security, so the
    # call must name the library this went to or it answers "unknown doc_id".
    return {"doc_id": out["doc_id"], "chunks": out["chunks"], "corpus": corpus.name,
            "passport": meta,
            "how_to_test": (f"ask a question the document should answer, or call "
                            f"corpus_document(doc_id={out['doc_id']!r}, "
                            f"pack={rec['manifest']['pack']!r}); only you and "
                            "reviewers can see it until it is approved")}


def _land_document(rec: dict) -> dict:
    """Approval: the same document, same doc_id, tag removed — visible to all."""
    from ..rag import docloader
    m, preview = rec["manifest"], rec["preview"]
    corpus, why = sources._corpus_for(m["pack"])
    if corpus is None:
        raise Declined(why)
    doc_id = preview["doc_id"]
    raw_path = corpus.raw_path(doc_id)
    if raw_path is not None:
        raw, fname = raw_path.read_bytes(), raw_path.name
    else:  # archive missing (should not happen): re-fetch under the same policy
        raw, fname = fetch_policy.fetch(m["url"], max_bytes=_other_cap())
        fname = m.get("filename") or fname
    text = docloader.extract_text(raw, fname)
    # The landed chunks keep the contribution id, so the corpus can hide a restricted document the
    # way the catalog hides a restricted raster.
    meta = _document_meta(m) | {"contribution_id": rec["contribution_id"], "contributed": True}
    note = _review_note(rec, "document")
    if note:
        meta["review"] = note
    out = corpus.ingest(text, meta, raw=raw, filename=fname, replace_staged=True)
    if out["doc_id"] != doc_id:
        raise Declined(f"re-extraction produced doc_id {out['doc_id']}, not the staged "
                       f"{doc_id} — the archive no longer matches the preview; reject and resubmit")
    return {"doc_id": out["doc_id"], "chunks": out["chunks"], "corpus": corpus.name,
            "passport": meta}


def _retire_document(rec: dict) -> dict:
    """Rejection or withdrawal: drop the staged index rows; never touch a live doc."""
    m, preview = rec["manifest"], rec.get("preview") or {}
    corpus, _ = sources._corpus_for(m["pack"])
    doc_id = preview.get("doc_id")
    if corpus is None or not doc_id:
        return {"removed": False, "note": "nothing was staged"}
    existing = corpus.find(doc_id)
    if not existing or existing["metadata"].get("staged_by") != rec["contributor_id"]:
        return {"removed": False, "note": "no staged copy of this document remains"}
    out = corpus.remove(doc_id)
    return {"removed": out["found"], "removed_chunks": out["removed_chunks"],
            "raw_archive_kept": out.get("raw_archive_kept", False), "note": _HISTORY}


# --------------------------------------------------------------------------- tables

TABLE_FIELDS = {
    "required": {
        "dataset": "snake_case identifier, e.g. sangkae_river_stage (becomes the feed name)",
        "title": "what the table is",
        "description": "what it holds, how it was produced, and any caveat (say SYNTHETIC if it is)",
        "source": "who produced it (agency, station network, or 'hub demonstration series')",
        "validation": "multi-agency-consensus | peer-reviewed | single-agency | "
                      "official-statistic | unvalidated",
        "license": "e.g. CC-BY-4.0, CC0-1.0, or 'unstated' (silence is not accepted)",
        "vintage": "when the data was produced, YYYY-MM",
        "cadence": "monthly | daily | annual | irregular",
        "columns": "mapping output field -> CSV column header, e.g. {month: Month, stage_m: Stage_m}",
        "units": "units of the numeric columns, in words",
    },
    "optional": {
        "csv_text": "the CSV content itself, header row first — for tables pasted into the "
                    "conversation (up to 200 KB); give this OR url",
        "url": "where the platform can fetch the CSV instead of csv_text (the file's own link "
               "on a public host, or a Google Drive share link; UTF-8, Windows-1252 or Mac "
               "Roman text — the preview says which was read)",
        "countries": "which countries the table's rows speak to, e.g. [Costa Rica]. Without it "
                     "the table is treated as global and every answer of its pack reads it — a "
                     "Gulf of Nicoya soil-carbon factor was applied to Ecuador and Brazil before "
                     "this was declarable",
        "bbox": "[minLon, minLat, maxLon, maxLat] (EPSG:4326) of the area the rows were measured "
                "in, e.g. [-85.4, 9.6, -84.6, 10.4] for the Gulf of Nicoya",
        "as_of_field": "the output field holding the row date, so the feed reports as_of",
        "usage_notes": "a few lines the consuming analyst reads on every query (max 500 chars)",
        "pack": "which domain pack may cite it (default food-security): one of the packs that "
                "read tables — the decline text names the live list. A table bound to "
                "land-cover whose columns map `class` (a legend label) and `factor` (a number "
                "per hectare of that class; optional `unit`, `pool`, `basis`, `low`, `high`) "
                "is a FACTOR TABLE: every land-cover answer multiplies its class areas, losses "
                "and gains by it and cites the arithmetic",
    },
}
CSV_TEXT_CAP = 200 * 1024


def _other_cap() -> int:
    """The byte cap for documents, tables and vectors: parsed in memory whole, so the
    lower of config.grp_contrib_max_bytes_other and the raster cap — a deployment that
    lowers the raster cap lowers these with it."""
    from ..config import get_settings
    s = get_settings()
    return int(min(s.grp_contrib_max_bytes_other, s.grp_contrib_max_bytes))

# Staged feed rows live here — never in conf/feeds/ — and are rebuilt from the
# contribution records on first use after a restart. feeds.query and
# capabilities consult them through the visibility rule.
STAGED_FEEDS: dict[str, dict] = {}
_STAGED_LOADED = False


def _staged_dir():
    from ..config import get_settings
    d = get_settings().cache_dir / "tables" / "staged"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _validate_table(manifest) -> list[str]:
    if not isinstance(manifest, dict):
        return ["manifest must be a mapping of provenance fields"]
    m = dict(manifest)
    problems = _pack_binding_problems(m.get("pack"), "table")
    if m.pop("file", None):
        problems.append("'file' is not accepted over the MCP — the platform cannot read "
                        "your disk; paste the table as csv_text or give a url")
    has_text, has_url = bool(str(m.get("csv_text") or "").strip()), bool(m.get("url"))
    if not (has_text or has_url):
        problems.append("give the table as csv_text (header row first) or a url to fetch it")
    if has_text and has_url:
        problems.append("give csv_text OR url, not both")
    if has_text and len(m["csv_text"].encode()) > CSV_TEXT_CAP:
        problems.append(f"csv_text is larger than {CSV_TEXT_CAP // 1024} KB — give a url instead")
    if has_url:
        problems += fetch_policy.check_url(m["url"])
    from . import tables
    base = {k: v for k, v in m.items() if k not in ("csv_text", "url")}
    problems += [f for f in tables.validate_manifest({**base, "file": "-"})
                 if not f.startswith("file ")]        # a fetched file is checked in prepare()
    unknown = (set(base) - set(tables.REQUIRED) - set(tables.SCOPE)
               - {"as_of_field", "usage_notes", "pack"})
    if unknown:
        problems.append(f"unknown fields {sorted(unknown)} — every field is provenance")
    if has_text and isinstance(m.get("columns"), dict):   # pasted: check the header now
        import csv
        import io
        try:
            header = next(csv.reader(io.StringIO(m["csv_text"].lstrip("\ufeff"))))
        except StopIteration:
            header = []
        missing = [c for c in m["columns"].values() if c not in header]
        if missing:
            problems.append(f"CSV header {header} is missing mapped column(s) {missing}")
    return problems


def _table_name_taken(ds: str) -> str | None:
    from ..config import get_settings
    from ..mcp import registry
    _ensure_staged_loaded()
    if ds in registry.FEEDS or (get_settings().feeds_conf_dir / f"{ds}.yml").exists():
        return f"dataset name {ds!r} is already a platform feed — pick another name"
    if ds in STAGED_FEEDS:
        return f"dataset name {ds!r} is already staged — pick another name"
    return None


def _prepare_table(m: dict) -> dict:
    """Get the bytes, check the header against the mapping, check the name."""
    import os
    import tempfile
    from . import tables
    taken = _table_name_taken(m["dataset"])
    if taken:
        raise Declined(taken)
    from ..rag import docloader
    if str(m.get("csv_text") or "").strip():
        raw = m["csv_text"].encode("utf-8")
    else:
        try:
            raw, _ = fetch_policy.fetch(m["url"], max_bytes=_other_cap())
        except fetch_policy.FetchRefused as exc:
            raise Declined(str(exc)) from None
        except Exception as exc:
            raise Declined(f"could not fetch {m['url']}: {type(exc).__name__}: {exc}") from None
        if docloader.is_web_page(raw):
            raise Declined(f"{m['url']} returned a web page, not a CSV file — give the file's own "
                           "download link, or download it and share it from Google Drive "
                           "(Anyone with the link)")
    # Read in the encoding it was written in; a decode error must never escape as a
    # raw tool error ("'utf-8' codec can't decode byte 0x87") — Mac exports are common.
    text, enc = tables.decode(raw)
    fd, tmp = tempfile.mkstemp(prefix="staging-", suffix=".csv", dir=_staged_dir())
    with os.fdopen(fd, "wb") as f:
        f.write(raw)
    base = {k: v for k, v in m.items() if k not in ("csv_text", "url")}
    problems = tables.validate_manifest({**base, "file": tmp})
    if problems:
        os.unlink(tmp)
        raise Declined("; ".join(problems))
    return {"tmp": tmp, "sha256": hashlib.sha256(raw).hexdigest(), "base": base,
            "rows": tables.count_rows(text), "encoding": enc}


def _table_row(rec: dict, path: str, sha256: str, encoding: str = "utf-8") -> dict:
    """The registry row a staged table serves through — the same shape tables.add
    writes, pointed at the staged copy and tagged with its owner."""
    from . import tables
    m = rec["manifest"]
    return {"title": m["title"], "description": m["description"], "source": m["source"],
            "validation": m["validation"], "residency": "platform-hosted copy (staged)",
            "pack": m.get("pack", "food-security"),
            "cadence": m["cadence"], "adapter": "generic_csv", "license": m["license"],
            "vintage": m["vintage"], "status": "available",
            "fetch": {"path": path, "sha256": sha256, "columns": m["columns"],
                      "units": m["units"],
                      **({"encoding": encoding} if encoding != "utf-8" else {}),
                      **({"as_of_field": m["as_of_field"]} if m.get("as_of_field") else {})},
            "params": tables.params_doc(),
            # `countries` / `bbox`: where the rows speak — the packs read them first
            **tables.scope_fields(m),
            **({"usage_notes": m["usage_notes"]} if m.get("usage_notes") else {}),
            "staged_by": rec["contributor_id"], "contribution_id": rec["contribution_id"],
            "contributor_label": rec["contributor_label"], "review": _preview_review(rec)}


def _stage_table(rec: dict, prepared: dict) -> dict:
    import os
    from . import tables
    ds = rec["manifest"]["dataset"]
    dest = _staged_dir() / f"{rec['contribution_id']}.csv"
    os.replace(prepared["tmp"], dest)
    enc = prepared.get("encoding") or "utf-8"
    row = _table_row(rec, str(dest), prepared["sha256"], enc)
    _ensure_staged_loaded()
    STAGED_FEEDS[ds] = row
    hints = ([] if enc == "utf-8" else
             [f"the file is not UTF-8; it was read as {tables.ENCODING_NAMES.get(enc, enc)} "
              f"({enc}) — check that accented names read right in feeds_query, and say so "
              "if they do not"])
    if not tables.scope_fields(rec["manifest"]):
        hints.append("no countries or bbox declared, so every answer of its pack reads this "
                     "table wherever it is asked about — declare where its rows speak if they "
                     "are not global")
    return {"dataset": ds, "rows": prepared["rows"], "sha256": prepared["sha256"],
            "encoding": enc, "staged_copy": str(dest), "row": row,
            **({"hints": hints} if hints else {}),
            "how_to_test": (f"call feeds_query(dataset={ds!r}) — or filter it, e.g. "
                            f"feeds_query(dataset={ds!r}, params={{<column>: <value>, "
                            "limit: 5}}); only you and reviewers get "
                            "it until it is approved; then it is a platform feed for everyone")}


def _land_table(rec: dict) -> dict:
    from ..mcp import registry
    from . import tables
    preview = rec["preview"]
    manifest = {**{k: v for k, v in rec["manifest"].items() if k not in ("csv_text", "url")},
                "file": preview["staged_copy"]}
    out = tables.add(manifest, review=_review_note(rec, "table"),
                     contribution_id=rec["contribution_id"])
    if out["status"] == "declined":
        raise Declined("; ".join(out["failures"]))
    registry.reload_declarative_feeds()
    _ensure_staged_loaded()
    STAGED_FEEDS.pop(preview["dataset"], None)
    try:
        import os
        os.unlink(preview["staged_copy"])            # the landed copy is the archive now
    except OSError:
        pass
    return {k: out[k] for k in ("dataset", "rows", "sha256", "archived", "feed_row", "passport")}


def _retire_table(rec: dict) -> dict:
    from pathlib import Path
    preview = rec.get("preview") or {}
    _ensure_staged_loaded()
    STAGED_FEEDS.pop(preview.get("dataset", ""), None)
    path = Path(preview.get("staged_copy") or "")
    if path.is_file():
        retired = path.with_suffix(".retired")
        path.rename(retired)
        return {"removed": True, "staged_copy": f"moved aside to {retired.name}", "note": _HISTORY}
    return {"removed": False, "note": "no staged copy remains"}


def _ensure_staged_loaded() -> None:
    """Rebuild the staged feed rows from pending records after a restart."""
    global _STAGED_LOADED
    if _STAGED_LOADED:
        return
    _STAGED_LOADED = True
    try:
        pending = (store.list_contributions(status="pending", kind="table")
                   + store.list_contributions(status="pending", kind="feed"))
    except Exception:
        return
    for rec in pending:
        row = (rec.get("preview") or {}).get("row")
        ds = (rec.get("preview") or {}).get("dataset")
        if row and ds and ds not in STAGED_FEEDS:
            STAGED_FEEDS[ds] = row
    try:
        rasters = store.list_contributions(status="pending", kind="raster")
    except Exception:
        return
    for rec in rasters:
        pv = rec.get("preview") or {}
        if pv.get("layer") and pv.get("entry") and pv["layer"] not in STAGED_RASTERS:
            STAGED_RASTERS[pv["layer"]] = {"entry": pv["entry"], "contract": pv.get("contract") or {}}
            if pv["entry"].get("stack"):
                _stage_stack_row(pv["entry"], rec["contributor_id"], rec["contribution_id"])
    try:
        wts = store.list_contributions(status="pending", kind="weights")
    except Exception:
        return
    for rec in wts:
        pv = rec.get("preview") or {}
        if pv.get("hazard") and pv["hazard"] not in STAGED_WEIGHTS:
            STAGED_WEIGHTS[pv["hazard"]] = {
                "weights": pv.get("after") or {}, "staged_by": rec["contributor_id"],
                "contribution_id": rec["contribution_id"],
                "contributor_label": rec.get("contributor_label"),
                "rationale": (rec.get("manifest") or {}).get("rationale"),
                "usage_notes": (rec.get("manifest") or {}).get("usage_notes")}
    try:
        amends = store.list_contributions(status="pending", kind="amend")
    except Exception:
        return
    for rec in amends:
        pv = rec.get("preview") or {}
        if pv.get("layer") and pv["layer"] not in STAGED_AMENDS:
            STAGED_AMENDS[pv["layer"]] = {
                "target_kind": pv.get("target_kind"), "fields": pv.get("after") or {},
                "staged_by": rec["contributor_id"], "contribution_id": rec["contribution_id"],
                "contributor_label": rec.get("contributor_label"),
                "rationale": (rec.get("manifest") or {}).get("rationale")}
    try:
        meths = store.list_contributions(status="pending", kind="method")
    except Exception:
        return
    for rec in meths:
        row = (rec.get("preview") or {}).get("row")
        if row and row.get("method") and row["method"] not in STAGED_METHODS:
            STAGED_METHODS[row["method"]] = row


def visible_staged_feed(dataset: str) -> dict | None:
    """The staged row for `dataset` if the current caller may see it, else None
    (an invisible staged feed is indistinguishable from an unknown one)."""
    _ensure_staged_loaded()
    row = STAGED_FEEDS.get(dataset)
    if row is None or not identity.current().may_see(row.get("staged_by")):
        return None
    return _as_preview(row)


def visible_staged_feeds_for_pack(pack: str) -> dict:
    """Staged feed rows bound to `pack` that the current caller may see — so a
    contributor can preview their own feed inside a real answer before review."""
    _ensure_staged_loaded()
    caller = identity.current()
    return {ds: _as_preview(row) for ds, row in STAGED_FEEDS.items()
            if row.get("pack") == pack and caller.may_see(row.get("staged_by"))}


def staged_feeds_for_caller() -> dict:
    """What capabilities shows: the caller's own staged feeds (reviewers: all)."""
    _ensure_staged_loaded()
    caller = identity.current()
    return {ds: {"title": row.get("title"), "contribution_id": row.get("contribution_id"),
                 "contributor": row.get("contributor_label"), "status": "staged — awaiting review",
                 "usage_notes": row.get("usage_notes")}
            for ds, row in STAGED_FEEDS.items() if caller.may_see(row.get("staged_by"))}


# --------------------------------------------------------------------------- feeds

FEED_FIELDS = {
    "required": {
        "dataset": "snake_case identifier, e.g. nino12_sst (becomes the feed name)",
        "title": "what the feed is, e.g. Nino 1+2 SST anomaly (monthly)",
        "description": "what it measures and where it comes from",
        "source": "publisher, e.g. NOAA PSL",
        "validation": "multi-agency-consensus | peer-reviewed | single-agency | "
                      "official-statistic | unvalidated",
        "residency": "external call-out (the platform reads the upstream at query time)",
        "cadence": "monthly | daily | annual | irregular",
        "adapter": "generic_table (NOAA year-by-12-months text series) | generic_json "
                   "(a JSON API with a record list)",
        "fetch": "adapter settings — generic_table: {url, index_name, units, missing_below?, "
                 "bands?: [{min?, max?, label}]}; generic_json: {url, records_path (dot path "
                 "to the record list), fields (output field -> dot path in a record; "
                 "feeds_query filters by any output field, and by a bbox when two of them "
                 "are named lat/lon or latitude/longitude), "
                 "as_of_field (STRONGLY RECOMMENDED — the output field holding each "
                 "record's timestamp). Without it the platform cannot tell which end "
                 "of your feed is recent, has to serve the last records in publication "
                 "order, and reports no as_of. A USGS feed published newest-first was "
                 "answering 'the latest earthquakes' with the oldest of the month.}",
    },
    "optional": {
        "usage_notes": "a few lines the consuming analyst reads on every query (max 500 chars)",
        "pack": "which domain pack may cite it (default food-security): one of the packs that "
                "read feeds — the decline text names the live list",
        "countries": ("which countries this source is about, e.g. [Kenya]. Without "
                      "it the platform treats it as global and cites it in every "
                      "answer for this pack — a Battambang rainfall table was cited "
                      "into a Kenya maize brief before this was declarable."),
        "bbox": ("[minLon, minLat, maxLon, maxLat] (EPSG:4326) of the area the feed's "
                 "records are about, e.g. [-85.30, 9.93, -84.76, 10.30] for a Gulf of Nicoya "
                 "checklist. A pack reads it only for an area that meets the box — with "
                 "countries alone, a checklist of one gulf was cited in every answer for "
                 "its country"),
        "hazards": ("which hazards this feed speaks to, e.g. [earthquake, tsunami]. "
                    "Without it a risk feed is cited in EVERY risk answer — a flood "
                    "brief carried global earthquakes until these were declared. A "
                    "citation list is a claim about what the answer rests on, so an "
                    "unrelated feed in it dilutes the ones that matter."),
        "brief_role": ("'driver' if this is a seasonal DRIVER a food-security brief "
                       "should cite every time (ENSO/IOD-style indices). Without it a "
                       "contributed food-security feed is queryable but can never "
                       "appear in a brief: it stages, it answers feeds_query, and the "
                       "evidence assembler never reads it. A reviewer decides whether "
                       "a feed has earned a place in every brief."),
        "license": "upstream licence, e.g. public-domain (US government), or 'unstated'",
        "vintage": "version or date of the upstream product, if it has one",
        "sst_basis": "for SST-based indices: the dataset the anomalies rest on (ERSSTv5, OISST)",
    },
}
_FEED_ADAPTERS = ("generic_table", "generic_json")
_FEED_KNOWN = set(FEED_FIELDS["required"]) | set(FEED_FIELDS["optional"])


def _pack_binding_problems(pack, noun: str) -> list[str]:
    """`pack` names who may cite this source. Checked against the packs that exist
    AND cite sources: a feed bound to 'land-cover', to a contributed pack id, or to
    a typo ('Risk') used to stage, land, report live=true — and never be cited by
    anyone, with nothing saying why."""
    from ..mcp import packs as _packs
    pk = str(pack or "food-security").strip()
    citing = sorted(p for p, sp in _packs.PACKS.items() if sp.get("cites_sources"))
    if pk not in _packs.PACKS:
        return [f"unknown pack {pk!r} — one of: {', '.join(citing)}"]
    if pk not in citing:
        return [f"the {pk} pack cites no feeds or tables, so this {noun} would land and never "
                f"be read — bind it to one of: {', '.join(citing)}"]
    return []


def _review_note(rec: dict, noun: str) -> str | None:
    """The sentence an auto-approved contribution carries into every citation built
    on it. It used to be written for point layers only; an auto-approved hazard
    raster, table, feed, document or recipe cited with the same passport as a
    reviewed one."""
    return f"auto-approved — no human reviewed this {noun}" if rec.get("auto_approved") else None


def _validate_feed(manifest) -> list[str]:
    from . import feedspecs, tables
    if not isinstance(manifest, dict):
        return ["manifest must be a mapping of feed settings"]
    m = dict(manifest)
    problems = _pack_binding_problems(m.get("pack"), "feed")
    if m.pop("file", None) or (isinstance(m.get("fetch"), dict) and m["fetch"].get("path")):
        problems.append("a feed reads an upstream URL; for a file you have, contribute it as a "
                        "table (kind table, csv_text or url)")
    if m.get("brief_role") not in (None, "driver"):
        problems.append("brief_role, if given, must be 'driver' — the only role a "
                        "brief selects on today")
    if m.get("brief_role") == "driver" and m.get("pack", "food-security") != "food-security":
        problems.append("brief_role 'driver' is a food-security brief concept; a risk "
                        "feed reaches a risk answer by its `pack` alone")
    if m.get("adapter") and m["adapter"] not in _FEED_ADAPTERS:
        problems.append(f"adapter must be one of {_FEED_ADAPTERS} over the MCP "
                        "(generic_csv is what a table contribution produces)")
    problems += [f for f in feedspecs.validate_spec(m)
                 if not f.startswith("adapter must be one of")]     # reported above
    unknown = set(m) - _FEED_KNOWN
    if unknown:
        problems.append(f"unknown fields {sorted(unknown)} — every field is provenance")
    problems += tables.scope_problems(m)
    url = (m.get("fetch") or {}).get("url") if isinstance(m.get("fetch"), dict) else None
    if url:
        problems += fetch_policy.check_url(url)
    return problems


def _feed_spec(m: dict) -> dict:
    """The row a feed manifest serves through, staged or landed: its scope in the
    shape a table's takes (`countries` a list of names, `bbox` four floats — the
    packs read both before citing it) and its params said from its own fields."""
    from ..feeds import feeds
    from . import tables
    row = {k: v for k, v in m.items() if k not in ("dataset", "countries", "bbox")}
    row.update(tables.scope_fields(m))
    row["params"] = feeds.params_doc(row)
    return row


def _feed_row(rec: dict) -> dict:
    m = rec["manifest"]
    row = _feed_spec(m)
    # File-loaded rows carry `declarative` (their filename); the adapters key
    # their fetch cache on it, so a staged row names its contribution instead.
    row.update({"status": "available", "pack": m.get("pack", "food-security"),
                "declarative": f"staged:{rec['contribution_id']}",
                "staged_by": rec["contributor_id"], "contribution_id": rec["contribution_id"],
                "contributor_label": rec["contributor_label"],
                "review": _preview_review(rec)})
    return row


def _prepare_feed(m: dict) -> dict:
    """The spec must actually answer before it is staged: one live query through
    the adapter, so a wrong index name or a dead URL is refused, not staged."""
    from ..feeds import feeds
    taken = _table_name_taken(m["dataset"])
    if taken:
        raise Declined(taken)
    adapter = feeds.ADAPTERS.get(m["adapter"])
    if adapter is None:
        raise Declined(f"no adapter named {m['adapter']!r}")
    probe = {k: v for k, v in m.items() if k != "dataset"}
    probe.update({"status": "available", "declarative": f"probe:{m['dataset']}"})
    try:
        res = adapter({}, probe)
    except feeds.FeedDecline as exc:
        raise Declined(f"the feed did not answer through {m['adapter']}: {exc.note}") from None
    except Exception as exc:
        raise Declined(f"the feed did not answer through {m['adapter']}: "
                       f"{type(exc).__name__}: {exc}") from None
    if not res.get("records"):
        raise Declined("the feed answered but returned no records — check fetch settings")
    return {"sample": {"as_of": res.get("as_of"), "count": res.get("count"),
                       "summary": res.get("summary"), "last": res["records"][-1]}}


def _stage_feed(rec: dict, prepared: dict) -> dict:
    from . import tables
    ds = rec["manifest"]["dataset"]
    _ensure_staged_loaded()
    STAGED_FEEDS[ds] = row = _feed_row(rec)
    hints = []
    if not tables.scope_fields(rec["manifest"]):
        hints.append("no countries or bbox declared, so every answer of its pack cites this "
                     "feed wherever it is asked about — declare where its records speak if "
                     "they are not global")
    filt = ""
    if row.get("adapter") == "generic_json":
        names = list((row.get("fetch") or {}).get("fields") or {})
        filt = (f" — or filter what it reads, e.g. feeds_query(dataset={ds!r}, params="
                f"{{{names[0] if names else '<field>'}: <value>, limit: 5}}), on any output "
                f"field ({', '.join(names)})" + (" or a bbox" if "bbox" in row["params"] else ""))
    return {"dataset": ds, "sample": prepared["sample"], "row": row,
            **({"hints": hints} if hints else {}),
            "how_to_test": (f"call feeds_query(dataset={ds!r}){filt}; only you and reviewers "
                            "get it until it is approved; then it is a platform feed for everyone")}


@catalog_io.serialised
def _land_feed(rec: dict) -> dict:
    import yaml
    from ..config import get_settings
    from ..mcp import registry
    m = rec["manifest"]
    url = (m.get("fetch") or {}).get("url")
    problems = fetch_policy.check_url(url) if url else []
    if problems:
        raise Declined("; ".join(problems))
    taken = _table_name_taken(m["dataset"]) if m["dataset"] not in STAGED_FEEDS else None
    if taken:
        raise Declined(taken)
    note = _review_note(rec, "feed")
    spec = {"dataset": m["dataset"], **_feed_spec(m), "contributed": True,
            "contribution_id": rec["contribution_id"], **({"review": note} if note else {})}
    path = get_settings().feeds_conf_dir / f"{m['dataset']}.yml"
    if path.exists():
        raise Declined(f"{path.name} already exists — contributions never overwrite")
    path.parent.mkdir(parents=True, exist_ok=True)
    catalog_io.write_text(path, yaml.safe_dump(spec, sort_keys=False, allow_unicode=True))
    registry.reload_declarative_feeds()
    _ensure_staged_loaded()
    STAGED_FEEDS.pop(m["dataset"], None)
    return {"dataset": m["dataset"], "feed_row": str(path),
            "passport": {k: m.get(k) for k in ("source", "validation", "residency", "cadence")}}


def _retire_feed(rec: dict) -> dict:
    _ensure_staged_loaded()
    ds = (rec.get("preview") or {}).get("dataset", "")
    removed = STAGED_FEEDS.pop(ds, None) is not None
    return {"removed": removed, "note": "nothing was written to disk for a staged feed"}


# --------------------------------------------------------------------------- test hints

def _inside(bbox, lon, lat) -> bool:
    """Does an extent {lon: [w, e], lat: [s, n]} hold the centre of `bbox`?"""
    if not (lon and lat and bbox):
        return False
    cx, cy = (bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2
    return lon[0] <= cx <= lon[1] and lat[0] <= cy <= lat[1]


def _where_to_test(name: str, bbox, arg: str, family: str | None = None) -> str:
    """The assemble_pack call that exercises a contributed layer WHERE IT LIES.

    A pack can only read a layer where the pack's own data reaches: the risk pack
    where a hazard layer in the catalog declares an extent holding the layer — and
    then with that real hazard — the land-cover pack where a registered stack's
    extent holds it. Both are read from live state, so a hub's hazard layer or stack
    extends where this points. The old hint sent a Costa Rica point layer to the
    risk pack with hazard='flood' (it failed after two minutes) and a risk_* raster
    in as its own "hazard" (unknown hazard). With neither, it says so."""
    box = [float(v) for v in bbox] if bbox and len(bbox) == 4 else None
    where = (f"lon {box[0]:.2f} to {box[2]:.2f}, lat {box[1]:.2f} to {box[3]:.2f}" if box
             else "the area the layer covers")
    area = (f"place=<a place inside {where}> (or geometry=<a bbox or polygon inside "
            f"{[round(v, 3) for v in box] if box else 'it'}>)")
    use = f"{arg}=[{name!r}]"
    if family == "points":
        does = (f" — the pack counts {name!r} against the hazard beside hospitals and schools")
    elif family in ("lines", "polygons"):
        does = (f" — the pack states the {'km of line' if family == 'lines' else 'km² (ha) of polygon'}"
                " inside its boundary")
    else:
        does = f" — the pack returns the layer's values over its area in layers.{name}"
    try:
        from ..geo import tiffs
        from ..mcp.packs import _is_synthetic
        for k, row in tiffs.catalog().items():
            ext = (row or {}).get("extent") or {}
            if (k.startswith("hazard_") and not (row or {}).get("internal")
                    and not _is_synthetic(row or {})
                    and _inside(box, ext.get("lon"), ext.get("lat"))):
                return (f"assemble_pack(pack='risk', {area}, hazard={k.removeprefix('hazard_')!r}"
                        + ("" if family == "points" else f", {use}") + ")" + does)
    except Exception:
        pass
    try:
        from ..geo import stacks as _stacks
        from ..packs.land_cover.synthesis import landcover_stacks
        for sid, row in landcover_stacks().items():
            ext = row.get("extent") or {}
            if _inside(box, ext.get("lon"), ext.get("lat")):
                ys = sorted(_stacks.years(row) or row.get("years") or [])
                year = ys[-1] if ys else "<a mapped year>"
                return (f"assemble_pack(pack='land-cover', {area}, year={year}, stack={sid!r}, "
                        f"{use})" + (" — the pack counts it inside its area" if family == "points"
                                     else does))
    except Exception:
        pass
    return (f"no pack with an area reaches {where} yet: the risk pack reads a layer where a "
            "hazard layer in the catalog covers it, the land-cover pack where a land-cover "
            f"stack does, and none covers this one — {name!r} is stored and listed, and is "
            "read the day one does (contribute a stack or a hazard layer for the area)")


def _raster_bounds(path) -> list | None:
    """The bounds of a GeoTIFF the gate stored, read like every gate read: one driver,
    no network."""
    try:
        import rasterio
        from ..geo import stacks as _stacks
        from . import rasters
        with rasterio.Env(**rasters.gdal_env()):
            return _stacks.header(str(path), driver="GTiff")["bounds"]
    except Exception:
        return None


# --------------------------------------------------------------------------- rasters

def _raster_layer_text() -> str:
    """The `layer` field's text, derived from the schema's namespace table — the same
    table the gate enforces, so the form never lists a namespace the gate refuses or
    omits one it takes."""
    try:
        from . import rasters
        return "namespaced name, one of: " + rasters.namespace_text()
    except Exception:                             # the form text never fails an import
        return "namespaced name (see the namespaces table in conf/raster_schema.yml)"


PREVIEW_TEXT = ("true to see what WOULD land — the file is fetched, prepared and checked "
                "exactly as for a submission, and the reply states its classes (cells, km²), "
                "features, extent and stored bytes — with nothing staged, stored or counted "
                "as a contribution. Submit again without it to contribute")


def _prep_fields(kind: str) -> dict:
    """The preparation fields of `kind` (contrib/prepare's registry) and `preview`."""
    try:
        from . import prepare
        return {**prepare.fields(kind), "preview": PREVIEW_TEXT}
    except Exception:                             # the form text never fails an import
        return {"preview": PREVIEW_TEXT}


def _prep_problems(kind: str, m: dict) -> list[str]:
    from . import prepare
    return prepare.validate(kind, m)


def _unknown(m: dict, known: set) -> set:
    """Fields no form lists; a preparation field of another kind is not one — the
    preparation check says what it is for."""
    from . import prepare
    return set(m) - known - prepare.all_fields()


def _url_problems(kind: str, m: dict) -> list[str]:
    """fetch_policy's refusals of the url, each with what preparation could do about it."""
    problems = fetch_policy.check_url(m["url"])
    if problems:
        from . import prepare
        problems = prepare.answered(kind, m, problems)      # an op asked for may answer one
        said = prepare.suggest({"event": "url_refused", "kind": kind, "manifest": m,
                                "url": m["url"], "problems": problems})
        if said:
            last = problems[-1]
            problems = [*problems[:-1],
                        said if prepare.resolves(kind, m, last) else f"{last} — {said}"]
    return problems


def _raster_namespace_fields() -> dict:
    try:
        from ..geo import layer_values
        return layer_values.namespace_fields()
    except Exception:                             # the form text never fails an import
        return {}


RASTER_FIELDS = {
    "required": {
        "layer": _raster_layer_text(),
        "url": "where the platform can fetch the raster (GeoTIFF, or any GDAL-readable raster "
               "such as ERDAS .img, a GeoPackage or a NetCDF grid — converted to GeoTIFF and "
               "reprojected to EPSG:4326 at ingest; a NetCDF on CF latitude/longitude with no "
               "CRS is read as EPSG:4326; public host or a Google Drive share link). A file over "
               "the size cap needs `clip`; a zip of rasters is read in place — name the one in "
               "it with `clip_member` (or end the url with '#<member>') unless it holds only "
               "one. One band is read: a multi-band file is read as band 1, and a colour "
               "rendering (RGB/RGBA) or a picture of a map (PNG/JPEG) is refused — give the "
               "single-band values",
        "title": "what the layer is",
        "description": "what a pixel value means and how the layer was produced",
        "source": "who produced it, derived from what",
        "license": "e.g. CC-BY-4.0, or 'unstated' (silence is not accepted)",
        "vintage": "when the layer was produced, YYYY-MM",
        "legend": "mapping class number -> label, e.g. {1: Very Low, ..., 5: Very High} "
                  "(not for a population_* count grid or a measure_* layer: their values are "
                  "amounts, and declared.units says what one means)",
        "declared": "the CONTRACT the file is verified against: {dtype, valid_min, valid_max, "
                    "nodata?, units?, scale_factor?, offset?} — say what the file IS; the "
                    "platform checks it before staging. valid_min/valid_max are the values AS "
                    "STORED, not counting nodata or outside_values. `nodata`: the value the "
                    "file marks no data with; omitted or null, the file's own nodata tag is "
                    "used; for a NaN fill, send the string \"nan\". `units` (e.g. 'people per "
                    "pixel', 'class', 'Mg/ha', 'm', 't C/ha', 'degC', 'mm') is carried into every "
                    "pack that reads the layer's values and is REQUIRED for a measure_* layer; a "
                    "density per area (Mg/ha, t/ha, per km2) is also totalled over the area. "
                    "scale_factor/offset: when the file stores scaled integers (biomass x10 in "
                    "int16: scale_factor 0.1), value = stored x scale_factor + offset",
    },
    "optional": {
        "usage_notes": "a few lines the consuming analyst reads in the hazard passport (max 500 chars)",
        "stack": "for a landcover_* year: the stack it belongs to (landcover_<name>); the layer "
                 "must be named <stack>_<year>, and its legend must be the stack's",
        "year": "for a landcover_* year: the map year",
        "stack_title": "for the FIRST year of a new stack: the series' title",
        "outside_values": "pixel values that are not readings — outside the footprint, "
                          "unclassified, a fill such as -9999 or 255 over the sea; never a "
                          "legend class, and not checked against valid_min/valid_max. For a "
                          "landcover_* year the default is [0] plus declared.nodata; [] says "
                          "every cell is mapped",
        "layer_name": "for a file holding several rasters (a GeoPackage with several gridded "
                      "tables): the one to contribute",
        "authority": "who stands behind the map: national agency, regional hub product, ...",
        "accuracy": "documented accuracy, or 'unstated' (never invent one)",
        "colors": "optional {class: '#rrggbb'} for the map legend — the class by its legend "
                  "number or its label",
        "countries": "which countries the layer (or its stack) covers, e.g. [Costa Rica] — "
                     "the pack names them as where it answers",
        "clip": "REQUIRED when the file is over the size cap (the gate then declines it as a "
                "missing field and says how big it is): the area to keep, as a bbox [minLon, "
                "minLat, maxLon, maxLat] in degrees, or a place or contributed area name. ASK "
                "the contributor for the area — never guess one. The platform reads only the "
                "cells under it (over HTTP range requests where the host allows them, as Google "
                "Drive, S3, GCS and Zenodo do), stores them unchanged, unresampled, as a "
                "compressed GeoTIFF, and the cap applies to that stored clip. Any raster layer "
                "may be clipped",
        "clip_member": "for a zip of rasters: the one to read, as named inside the zip (the "
                       "url may end '#<member>' instead); not needed when the zip holds one raster",
        # what a namespace lets its layers declare (a change map's from_year, to_year and
        # compares): the schema's `namespaces.<role>.fields`, never typed here
        **_raster_namespace_fields(),
        # what the server can prepare (contrib/prepare: one module per op), never typed here
        **_prep_fields("raster"),
    },
}
_RASTER_KNOWN = set(RASTER_FIELDS["required"]) | set(RASTER_FIELDS["optional"])

# Staged layers live here (and in the contribution records), never in the
# contrib catalog files; geo/tiffs.py and schema.py overlay them for the
# caller who may see them.
STAGED_RASTERS: dict[str, dict] = {}


def _validate_raster(manifest) -> list[str]:
    from . import rasters
    if not isinstance(manifest, dict):
        return ["manifest must be a mapping of provenance fields"]
    m = dict(manifest)
    problems = []
    if m.pop("file", None):
        problems.append("'file' is not accepted over the MCP — the platform cannot read "
                        "your disk; give a url it can fetch")
    if not m.get("url"):
        problems.append("missing required field 'url'")
    base = {k: v for k, v in m.items() if k != "url"}
    problems += [f for f in rasters.validate_manifest({**base, "file": "-"})
                 if not f.startswith("file ")]
    unknown = _unknown(m, _RASTER_KNOWN)
    if unknown:
        problems.append(f"unknown fields {sorted(unknown)} — every field is provenance")
    if m.get("clip") is not None:
        from . import remote_clip
        problems += remote_clip.box_problems(m["clip"])
    if m.get("clip_member") is not None and not (isinstance(m["clip_member"], str)
                                                 and m["clip_member"].strip()):
        problems.append(f"clip_member must be a file name inside the zip, e.g. "
                        f"'folder/name.tif' — got {m['clip_member']!r}")
    problems += _prep_problems("raster", m)
    if m.get("url"):
        problems += _url_problems("raster", m)
    return problems


def _purge_clips(layer: str) -> int:
    """Per-place clips are cached by layer NAME; a layer that changes identity
    (staged, landed, retired, removed) must not be served from an old clip."""
    from ..config import get_settings
    settings = get_settings()
    n = 0
    from ..geo import tiffs as _tiffs
    try:
        name = _tiffs.file_name(layer)
    except ValueError:                    # not a file name: no clip was ever written under it
        return 0
    for clip in settings.cache_dir.glob(f"*/{name}"):
        if clip.parent.resolve() == settings.tiffs_dir.resolve():
            continue
        try:
            clip.unlink()
            n += 1
        except OSError:
            pass
    return n


def _raster_taken(layer: str) -> str | None:
    from ..geo import tiffs
    _ensure_staged_loaded()
    # every landed row, whoever asks: a name is taken even by a layer this caller may not view
    if layer in tiffs._base() or layer in STAGED_RASTERS:
        return f"layer {layer!r} is already in the catalog — contributions add layers, they do not overwrite them"
    return None


_RASTER_WHAT = "raster file (GeoTIFF, .img)"


def _raster_page(raw: bytes, url: str) -> None:
    """A link that answered a web page, a map service's XML or any other text that points
    elsewhere (a VRT names files GDAL would open on this server), not a raster: refused."""
    from . import remote_clip
    if _is_web_page(raw):
        raise Declined(_WEB_PAGE.format(url=url, what=_RASTER_WHAT))
    service = _service_xml_problem(raw, url, _RASTER_WHAT) or remote_clip.text_problem(raw, url)
    if service:
        raise Declined(service)


def _raster_source(m: dict, cap: int, folder) -> tuple[str, list, dict | None]:
    """(the local file to verify, what was done to read it, where it was read from).

    The whole file when it fits the cap and no `clip` is asked; else only the cells under
    the clip, read in place over range requests where the host answers them (a zip's
    raster through /vsizip/), or cut from the downloaded file when it fits the cap. A file
    over the cap with no clip is declined as a missing field: the area is the
    contributor's to give. `fetched` is None for a whole plain file."""
    import os
    import tempfile
    from . import rasters, remote_clip as rc
    url, frag = rc.split_member(m["url"])
    member = m.get("clip_member") or frag
    box = where = None
    if m.get("clip") is not None:
        box, where = rc.box_of(m["clip"])
        try:
            found = rc.probe(url)
        except fetch_policy.FetchRefused as exc:
            raise Declined(str(exc)) from None
        _raster_page(found["head"], m["url"])
        if found["ranges"]:
            return _read_raster(m, rc.vsicurl(found["final"]), rasters.sniff(found["head"]),
                                box, where, member, cap, folder, found=found)
        if found["size"] is not None and found["size"] > cap:
            raise Declined(rc.whole_only(m["url"], found, cap))
    # Streamed to disk, never held whole in memory: a 765 MB file fetched as bytes
    # took 1.5 GB of a worker's memory before a single pixel was checked, and the
    # cap is a stored-file cap, not a memory budget.
    fd, part = tempfile.mkstemp(prefix="staged-tmp-", suffix=".part", dir=folder)
    os.close(fd)
    try:
        try:
            fetch_policy.fetch_to_file(url, part, max_bytes=cap)
        except fetch_policy.TooLarge as exc:
            if box is not None:     # the clip is given; the host would not send a part of it
                raise Declined(rc.whole_only(m["url"], {**found, "size": exc.size}, cap)) from None
            raise Declined(rc.ask_for_clip(m["url"], cap, member, size=exc.size)) from None
        except fetch_policy.FetchRefused as exc:
            raise Declined(str(exc)) from None
        except Exception as exc:
            raise Declined(f"could not fetch {m['url']}: {type(exc).__name__}: {exc}") from None
        with open(part, "rb") as f:
            head = f.read(fetch_policy._HEAD)
        _raster_page(head, m["url"])
        kind = rasters.sniff(head)
    except BaseException:
        if os.path.exists(part):
            os.unlink(part)
        raise
    tmp = part[:-len(".part")] + rasters.SUFFIX.get(kind, ".tif")
    os.replace(part, tmp)
    if kind != "zip" and box is None:
        if m.get("clip_member"):
            os.unlink(tmp)
            raise Declined(_NOT_A_ZIP.format(url=m["url"]))
        return tmp, [], None
    try:
        return _read_raster(m, tmp, kind, box, where, member, cap, folder)
    finally:
        os.unlink(tmp)


_NOT_A_ZIP = ("clip_member names a raster inside a zip, but the file at {url} is not a zip — "
              "drop clip_member")


# --------------------------------------------------------------------------- preparation

def _prepared_source(kind: str, m: dict, cap: int, folder):
    """THE seam where declared preparation runs (contrib/prepare), for every kind whose
    prepare step calls it: None when the manifest declares none — the existing path then
    runs unchanged — else the prepared local file (prepare.Prepared), handed to the
    kind's own checks exactly as if it had been fetched. The kind's own way of reading
    its url and its last step come from its row in _KINDS ("prep")."""
    from . import prepare
    if not prepare.requested(kind, m):
        return None
    hooks = _KINDS[kind].get("prep") or {}
    return prepare.run(kind, m, cap=cap, folder=folder, **hooks)


def _raster_prep_source(ctx, cellwise: bool) -> None:
    """A raster's input to its preparation: with a `clip` and only cell-by-cell ops,
    the clip read at the source as today (range reads where the host answers them);
    else the file downloaded whole (streamed to disk), a zip's raster unpacked."""
    from . import rasters, remote_clip as rc
    m = ctx.manifest
    url, frag = rc.split_member(m["url"])
    ranged = False
    if m.get("clip") is not None and cellwise:
        # a host that answers range requests sends only the window; one that does not
        # sends the file whole, under the preparation budget, and the clip is cut last
        try:
            ranged = bool(rc.probe(url)["ranges"])
        except fetch_policy.FetchRefused as exc:
            raise Declined(str(exc)) from None
    if ranged:
        tmp, notes, fetched = _raster_source(m, ctx.cap, ctx.workdir)
        ctx.record.update({k: v for k, v in (fetched or {}).items() if k != "url"})
        ctx.clipped = True
        ctx.adopt(tmp, notes, {"op": "clip", "inputs": {
            k: v for k, v in (fetched or {"url": m["url"]}).items()
            if k in ("url", "clip", "clip_place", "member", "window", "of", "read")}})
        return
    member = m.get("clip_member") or frag
    path = ctx.fetch(url)
    ctx.filename = ctx.steps[-1]["inputs"].get("filename")
    with open(path, "rb") as f:
        head = f.read(4096)
    _raster_page(head, m["url"])
    if rasters.sniff(head) == "zip":
        names = ctx.unzip(path)
        member, said = rc.pick_member(sorted(names), member, m["url"])
        ctx.steps[-1]["inputs"]["member"] = member
        ctx.path = names[member]
        if said:
            ctx.notes.append(said)
        return
    if m.get("clip_member"):
        raise Declined(_NOT_A_ZIP.format(url=m["url"]))
    ctx.path = path


def _raster_prep_finish(ctx) -> None:
    """The clip, last, when it was not read at the source: cut from the prepared file,
    cells unchanged (remote_clip.cut, as every clip)."""
    from . import rasters, remote_clip as rc
    m = ctx.manifest
    if m.get("clip") is None or ctx.clipped:
        return
    box, where = rc.box_of(m["clip"])
    dest = ctx.tmp(".tif", "clip")
    try:
        driver = rasters.driver_for(ctx.path)
    except ValueError as exc:
        raise rc.ClipRefused(str(exc)) from None
    made = rc.cut(ctx.path, box, dest, ctx.cap, quoted=m["url"], driver=driver,
                  layer_name=m.get("layer_name"))
    ctx.clipped = True
    ctx.record.update({"clip": [round(v, 6) for v in box], "window": made["window"],
                       "of": made["of"],
                       **({"clip_place": m["clip"]} if isinstance(m["clip"], str) else {})})
    ctx.adopt(dest, [rc.note(m["url"], box, where, made, None, remote=False), *made["notes"]],
              {"op": "clip", "inputs": {"clip": [round(v, 6) for v in box],
                                        "window": made["window"], "of": made["of"]}})


def _read_raster(m, path, kind, box, where, member, cap, folder, found=None):
    """The cells under `box` (all of them when None) of `path` — a local file, or a
    /vsicurl? path when `found` holds the probe — written to a staged-tmp GeoTIFF."""
    import os
    import tempfile
    from . import remote_clip as rc
    quoted, notes = m["url"], []
    if kind == "zip":
        if found:
            names = rc.remote_names(found, quoted)
        else:
            import zipfile
            try:
                with zipfile.ZipFile(path) as z:
                    names = [i.filename for i in z.infolist() if not i.is_dir()]
            except (zipfile.BadZipFile, OSError):    # a download cut short, a partial upload
                raise rc.ClipRefused(f"the zip at {quoted} cannot be read (it is truncated or "
                                     "damaged); re-upload it and resubmit") from None
        member, said = rc.pick_member(names, member, quoted)
        if said:
            notes.append(said)
        head = rc.member_head(found or path, member, quoted)
        path = rc.in_zip(path, member)
    elif m.get("clip_member"):
        raise Declined(_NOT_A_ZIP.format(url=quoted))
    else:
        member = None
        head = found["head"] if found else path
    from . import rasters
    try:
        driver = rasters.driver_for(head)      # the ONE driver GDAL may open it with
    except ValueError as exc:
        raise rc.ClipRefused(str(exc)) from None
    remote = None
    if found:
        # GDAL's own client reads from here: the final host is checked again, public
        # addresses only, right before it does, and GDAL may open that one path only
        # (remote_clip's header: what is left)
        problems = fetch_policy.check_url(found["final"])
        if problems:
            raise Declined("; ".join(problems))
        remote = {"agent": found["agent"], "allowed": rc.vsicurl(found["final"])}
    fd, dest = tempfile.mkstemp(prefix="staged-tmp-", suffix=".tif", dir=folder)
    os.close(fd)
    try:
        made = rc.cut(path, box, dest, cap, quoted=quoted, remote=remote,
                      layer_name=m.get("layer_name"), driver=driver)
    except BaseException:
        os.unlink(dest)
        raise
    notes = [rc.note(quoted, box, where, made, member, remote=bool(found)), *notes, *made["notes"]]
    fetched = {"url": quoted,
               **({"clip": [round(v, 6) for v in box]} if box else {}),
               **({"clip_place": m["clip"]} if isinstance(m.get("clip"), str) else {}),
               **({"member": member} if member else {}),
               "window": made["window"], "of": made["of"],
               "read": "range requests, only the window" if found else "downloaded whole"}
    return dest, notes, fetched


def _prepare_raster(m: dict) -> dict:
    import hashlib
    import os
    from ..config import get_settings
    from . import rasters, remote_clip
    taken = _raster_taken(m["layer"])
    if taken:
        raise Declined(taken)
    tiffs_dir = get_settings().tiffs_dir
    tiffs_dir.mkdir(parents=True, exist_ok=True)
    cap = int(get_settings().grp_contrib_max_bytes)
    from . import prepare
    try:
        made = _prepared_source("raster", m, cap, tiffs_dir)
        tmp, notes, fetched = ((made.path, list(made.notes), made.fetched) if made
                               else _raster_source(m, cap, tiffs_dir))
    except (remote_clip.ClipRefused, fetch_policy.FetchRefused, prepare.PrepRefused) as exc:
        raise Declined(str(exc)) from None
    base = {k: v for k, v in m.items() if k != "url"}
    out = rasters.add({**base, "file": tmp}, dry_run=True, keep_prepared=True)
    if out["status"] == "declined":
        os.unlink(tmp)
        for stray in (tmp + ".norm.tif",):
            if os.path.exists(stray):
                os.unlink(stray)
        raise Declined("; ".join(out["failures"]))
    # The gate may have reprojected or converted the file; what it verified is what
    # gets staged, and the raw upload goes.
    keep = out.get("file") or tmp
    if keep != tmp:
        os.unlink(tmp)
    observed = out.get("observed") or {}
    if fetched:
        # A clip or a zip's raster was never bounded by the fetch cap: the cap is on
        # what is stored, and the record keeps where it came from, so it can be cut
        # again and compared byte for byte.
        size = os.path.getsize(keep)
        if size > cap:
            os.unlink(keep)
            big, limit = remote_clip.size_text(size), remote_clip.size_text(cap)
            if fetched.get("clip"):
                raise Declined(f"the clip of {m['url']} is {big} stored (compressed), over the "
                               f"{limit} cap — give a smaller box")
            if fetched.get("steps"):
                raise Declined(remote_clip.ask_text(
                    f"the raster prepared from {m['url']} is {big} stored, over the {limit} cap"))
            raise Declined(remote_clip.ask_text(
                f"the raster {fetched.get('member')!r} inside {m['url']} is {big} stored, over "
                f"the {limit} cap"))
        with open(keep, "rb") as f:
            sha = hashlib.file_digest(f, "sha256").hexdigest()
        fetched = {**fetched, "sha256": sha, "bytes": size}
        if notes:
            notes[0] += f"; the stored file's sha256 is {sha}"
        observed = {**observed, "prepared": [*notes, *(n for n in observed.get("prepared") or []
                                                       if n not in notes)]}
    return {"tmp": keep, "observed": observed, **({"fetched": fetched} if fetched else {})}


def _stage_raster(rec: dict, prepared: dict) -> dict:
    import os
    from ..config import get_settings
    m = rec["manifest"]
    layer, cid = m["layer"], rec["contribution_id"]
    dest = get_settings().tiffs_dir / f"staged-{cid}.tif"
    os.replace(prepared["tmp"], dest)
    entry = {"local_path": f"tiffs/staged-{cid}.tif", "title": m["title"],
             "description": m["description"], "legend": (m.get("legend") or {}), "source": m["source"],
             "license": m["license"], "vintage": m["vintage"],
             **({"usage_notes": m["usage_notes"]} if m.get("usage_notes") else {}),
             **({"prepared": prepared["observed"]["prepared"]}
                if (prepared.get("observed") or {}).get("prepared") else {}),
             **({"fetched": prepared["fetched"]} if prepared.get("fetched") else {}),
             "contributed": True, "staged_by": rec["contributor_id"], "contribution_id": cid,
             "contributor_label": rec["contributor_label"], "review": _preview_review(rec)}
    from . import rasters as _r
    entry.update(_r.declared_fields(m))
    rule = _r.namespace(layer)
    contract = {**m["declared"], "role": _r._role(layer)}
    # the values that are not readings ride the row every reader takes them from — as
    # the gate resolved them against the file (a stack year's default takes its nodata)
    obs = prepared.get("observed") or {}
    outside = obs["outside_values"] if "outside_values" in obs else _r.outside_values(m)
    if outside is not None:
        entry["outside_values"] = outside
    if m.get("countries"):
        entry["countries"] = list(m["countries"])
    _ensure_staged_loaded()
    if rule.get("stack"):
        import rasterio
        from ..geo import stacks as _stacks
        with rasterio.Env(**_r.gdal_env()):              # the GeoTIFF the gate verified
            bounds = _stacks.header(str(dest), driver="GTiff")["bounds"]
        entry.update({"stack": str(m["stack"]), "year": int(m["year"]), "role": contract["role"],
                      "bounds": bounds,
                      **{k: m[k] for k in ("stack_title", "authority", "accuracy", "colors")
                         if m.get(k) is not None}})
        _stage_stack_row(entry, rec["contributor_id"], cid)
    STAGED_RASTERS[layer] = {"entry": entry, "contract": contract}
    _purge_clips(layer)
    short = layer.split("_", 1)[1] if "_" in layer else layer
    bounds = _raster_bounds(dest)
    if rule.get("stack"):
        how = (f"assemble_pack(pack='land-cover', place=<a place inside the map>, "
               f"year={int(m['year'])}) — or geometry=<a bbox or polygon the map covers>; "
               f"add year_to=<another year of {m['stack']}> for change and transitions, "
               "and classes=[<a legend label>] to detail one class")
    elif contract["role"] == "hazard":
        # the one namespace that IS a hazard: the risk pack reads it where it lies
        where = (f"a place inside lon {bounds[0]:.2f} to {bounds[2]:.2f}, lat {bounds[1]:.2f} "
                 f"to {bounds[3]:.2f}" if bounds else "a place the layer covers")
        how = (f"assemble_pack(pack='risk', place=<{where}>, "
               f"hazard={short!r}) — the pack's hazard passport shows the contract check")
    elif contract["role"] == "vulnerability":
        how = (f"risk_weights(hazard=<hazard>) to weigh {layer!r} into a recipe; "
               + _where_to_test(layer, bounds, "layers"))
    else:
        # measure_*, risk_*, population_*: values read over an area — never passed as a hazard
        how = _where_to_test(layer, bounds, "layers")
        if rule.get("values") == "amount":
            how += ("; a measure gives its mean, percentiles and, for a per-area density, its "
                    "total over the place, and the same per class of a land-cover map there")
    # What was done to the file and what it cannot do, in words at the top of the reply:
    # a band dropped, a projection changed, a stack that will never show change.
    said = [*(obs.get("prepared") or []), *(obs.get("hints") or [])]
    return {"layer": layer, "observed": prepared["observed"], "staged_file": str(dest),
            "entry": entry, "contract": contract,
            **({"note": " ".join(s[:1].upper() + s[1:].rstrip(".") + "." for s in said)}
               if said else {}),
            "how_to_test": how + "; only you and reviewers can use it until it is approved"}


def _land_raster(rec: dict) -> dict:
    import os
    from . import rasters
    m, preview = rec["manifest"], rec["preview"]
    manifest = {**{k: v for k, v in m.items() if k != "url"}, "file": preview["staged_file"]}
    _ensure_staged_loaded()
    STAGED_RASTERS.pop(m["layer"], None)          # so the gate's own taken-check sees the catalog only
    # the staged file was already converted; what was done to it stays on the landed row
    out = rasters.add(manifest, review=_review_note(rec, "layer"),
                      prepared_before=(preview.get("entry") or {}).get("prepared"),
                      fetched=(preview.get("entry") or {}).get("fetched"),
                      contribution_id=rec["contribution_id"])
    if out["status"] == "declined":
        STAGED_RASTERS[m["layer"]] = {"entry": preview["entry"], "contract": preview["contract"]}
        raise Declined("; ".join(out["failures"]))
    _unstage_stack_year(preview.get("entry") or {})
    try:
        os.unlink(preview["staged_file"])
    except OSError:
        pass
    _purge_clips(m["layer"])
    return {"layer": out["layer"], "file": out["file"], "verified": out["verified"],
            "passport": out["passport"]}


def _retire_raster(rec: dict) -> dict:
    from pathlib import Path
    preview = rec.get("preview") or {}
    layer = preview.get("layer", "")
    _ensure_staged_loaded()
    STAGED_RASTERS.pop(layer, None)
    _unstage_stack_year(preview.get("entry") or {})
    _purge_clips(layer)
    path = Path(preview.get("staged_file") or "")
    if path.is_file():
        retired = path.with_suffix(".tif.retired")
        path.rename(retired)
        return {"removed": True, "staged_file": f"moved aside to {retired.name}", "note": _HISTORY}
    return {"removed": False, "note": "no staged file remains"}


def _stage_stack_row(entry: dict, staged_by: str, cid: str) -> None:
    """A staged land-cover year also stages its STACK row (legend, years, extent), so
    the contributor's preview resolves the year through the same machinery the landed
    one will. Rebuilt from the year's entry after a restart; dropped with the year."""
    sid, year = str(entry["stack"]), int(entry["year"])
    b = entry.get("bounds") or [0, 0, 0, 0]
    row = STAGED_RASTERS.get(sid)
    if row is None or row["entry"].get("kind") != "stack":
        row = {"entry": {"kind": "stack", "role": "landcover", "internal": True,
                         "title": entry.get("stack_title") or f"{sid} land cover",
                         "description": entry.get("description", ""), "source": entry.get("source"),
                         "license": entry.get("license"), "legend": entry.get("legend") or {},
                         "vintage": entry.get("vintage"),
                         "outside_values": [],
                         **({"countries": list(entry["countries"])} if entry.get("countries") else {}),
                         "authority": entry.get("authority") or "contributed; authority unstated",
                         "accuracy": entry.get("accuracy") or "unstated",
                         **({"colors": entry["colors"]} if entry.get("colors") else {}),
                         "layer_pattern": f"{sid}_{{year}}", "years": [],
                         "extent": {"lon": [b[0], b[2]], "lat": [b[1], b[3]]},
                         "staged_by": staged_by, "contribution_id": cid,
                         **({"review": entry["review"]} if entry.get("review") else {})},
               "contract": None}
        STAGED_RASTERS[sid] = row
    st = row["entry"]
    from . import rasters as _r
    # a year staged before outside values were resolved at the gate carries none: [0]
    # was the default then
    _r.merge_outside(st, [0] if entry.get("outside_values") is None else entry["outside_values"])
    st["years"] = sorted(set(int(y) for y in st.get("years") or []) | {year})
    ext = st["extent"]
    st["extent"] = {"lon": [min(ext["lon"][0], b[0]), max(ext["lon"][1], b[2])],
                    "lat": [min(ext["lat"][0], b[1]), max(ext["lat"][1], b[3])]}


def _unstage_stack_year(entry: dict) -> None:
    sid, year = entry.get("stack"), entry.get("year")
    row = STAGED_RASTERS.get(str(sid)) if sid else None
    if not row or row["entry"].get("kind") != "stack":
        return
    years = [y for y in row["entry"].get("years", []) if int(y) != int(year)]
    if years:
        row["entry"]["years"] = years
    else:
        STAGED_RASTERS.pop(str(sid), None)


def visible_staged_rasters() -> dict:
    """{layer: catalog entry} for the staged layers the current caller may see."""
    _ensure_staged_loaded()
    caller = identity.current()
    return {layer: _as_preview(row["entry"]) for layer, row in STAGED_RASTERS.items()
            if caller.may_see(row["entry"].get("staged_by"))}


def visible_staged_contracts() -> dict:
    _ensure_staged_loaded()
    caller = identity.current()
    return {layer: row["contract"] for layer, row in STAGED_RASTERS.items()
            if row.get("contract") is not None          # a staged STACK row has no contract of its own
            and caller.may_see(row["entry"].get("staged_by"))}


# --------------------------------------------------------------------------- weights

WEIGHTS_FIELDS = {
    "required": {
        "hazard": "which hazard the weights are for, e.g. flood — any hazard_* layer in the "
                  "catalog, a contributed one included; a hazard with no recipe yet gets one "
                  "from this contribution (a return-period layer inherits its base hazard's)",
        "weights": "mapping of vulnerability layer -> weight, summing to 1.0, e.g. "
                   "{vulnerability_pop_all_total: 0.5, vulnerability_reclass_blddensity: 0.3, "
                   "vulnerability_reclass_road: 0.2}",
        "rationale": "why these weights, in a sentence a reviewer can judge — this is the "
                     "only evidence the number rests on",
    },
    "optional": {
        "usage_notes": "a few lines the consuming analyst reads with every risk level "
                       "computed from these weights (max 500 chars)",
    },
}
_WEIGHT_TOLERANCE = 0.001

# Staged weight adjustments: the contributor's own risk answers use them, nobody
# else's do, until a reviewer approves.
STAGED_WEIGHTS: dict[str, dict] = {}


_VULNERABILITY_ROLES = ("vulnerability_reclass", "vulnerability")   # hand-authored | gate-assigned


def available_vulnerability_layers() -> list[str]:
    """The reclassed vulnerability layers a weight may name, read from the live
    raster contracts rather than a hardcoded list. The hand-authored contracts
    call the role `vulnerability_reclass`; the gate names a contributed layer's
    role after its namespace, `vulnerability` — two names for one role, five days
    apart, and the weights kind only knew the first, so every contributed
    vulnerability layer was "unknown" to the one kind the field doc promised."""
    try:
        from ..geo import schema
        doc = schema._doc()
        return sorted(k for k, v in (doc.get("layers") or {}).items()
                      if (v or {}).get("role") in _VULNERABILITY_ROLES)
    except Exception:
        return []


def _validate_weights(manifest) -> list[str]:
    from ..geo import tiffs
    if not isinstance(manifest, dict):
        return ["manifest must be a mapping with hazard, weights and rationale"]
    m = dict(manifest)
    problems = []
    unknown = set(m) - set(WEIGHTS_FIELDS["required"]) - set(WEIGHTS_FIELDS["optional"])
    if unknown:
        problems.append(f"unknown fields {sorted(unknown)} — every field is provenance")
    hazard = str(m.get("hazard") or "").strip()
    if not hazard:
        problems.append("missing required field 'hazard'")
    else:
        key = hazard.removeprefix("hazard_")
        # Any hazard in the catalog, contributed ones included. A hazard with no
        # recipe yet is not refused — this contribution becomes its recipe. The
        # old rule ("no risk recipe for hazard — one of: <the nine typed in
        # conf/risk_l2.yml>") meant a contributed hazard could never reach
        # Layer-2 through the one kind built to adjust it.
        if tiffs.resolve(key) is None:
            known = sorted(l.removeprefix("hazard_") for l in tiffs.catalog()
                           if l.startswith("hazard_"))
            problems.append(f"no hazard layer named {key!r} in the catalog — one of: "
                            + ", ".join(known))
    if not str(m.get("rationale") or "").strip():
        problems.append("missing required field 'rationale' — a weight with no stated "
                        "reason cannot be reviewed, and a risk level is only as good "
                        "as the reason behind its weights")
    w = m.get("weights")
    if not isinstance(w, dict) or not w:
        problems.append("missing required field 'weights' (layer -> weight)")
    else:
        allowed = set(available_vulnerability_layers())
        for layer, val in w.items():
            if allowed and layer not in allowed:
                problems.append(f"unknown vulnerability layer {layer!r} — one of: "
                                + ", ".join(sorted(allowed)))
            try:
                f = float(val)
            except (TypeError, ValueError):
                problems.append(f"weight for {layer!r} is not a number")
                continue
            if not 0.0 <= f <= 1.0:
                problems.append(f"weight for {layer!r} is {f} — weights run 0 to 1")
        try:
            total = sum(float(v) for v in w.values())
            if abs(total - 1.0) > _WEIGHT_TOLERANCE:
                problems.append(f"weights sum to {total:.3f}, not 1.0 — they are shares of "
                                "one vulnerability score, so they must add up")
        except (TypeError, ValueError):
            pass
    from . import notes
    problems += notes.validate(m.get("usage_notes"))
    # A count grid is summed, never weighted: a population_* layer in a recipe
    # would be read as classes 1-5 and produce risk levels that mean nothing.
    _w = manifest.get("weights") if isinstance(manifest, dict) else None
    if isinstance(_w, dict):
        _bad = [k for k in _w if not str(k).startswith("vulnerability_")]
        if _bad:
            problems.append(f"weights may only name vulnerability_* class layers, not {_bad} "
                            "— a population_* count grid is summed, never weighted")
    return problems


def _prepare_weights(m: dict) -> dict:
    """Nothing to fetch; report what the change actually is, so the record and the
    reviewer both see the before and after rather than only the after."""
    from ..geo import combine
    key = str(m["hazard"]).removeprefix("hazard_")
    before = dict(combine.weights_for(f"hazard_{key}"))
    after = {k: round(float(v), 4) for k, v in m["weights"].items()}
    moved = {k: (before.get(k), after.get(k)) for k in set(before) | set(after)
             if abs(float(after.get(k, 0)) - float(before.get(k, 0))) > _WEIGHT_TOLERANCE}
    if not moved:
        raise Declined("these are already the weights in force for that hazard")
    return {"hazard": key, "before": before, "after": after,
            "changed": {k: {"from": v[0], "to": v[1]} for k, v in moved.items()}}


def _stage_weights(rec: dict, prepared: dict) -> dict:
    _ensure_staged_loaded()
    STAGED_WEIGHTS[prepared["hazard"]] = {
        "weights": prepared["after"], "staged_by": rec["contributor_id"],
        "contribution_id": rec["contribution_id"],
        "contributor_label": rec["contributor_label"],
        "rationale": rec["manifest"].get("rationale"),
        "usage_notes": rec["manifest"].get("usage_notes")}
    return {**prepared,
            "how_to_test": (f"ask a risk question for a place and hazard {prepared['hazard']!r} — "
                            "your risk levels use these weights; everyone else's still use the "
                            "ones in force until a reviewer approves")}


@catalog_io.serialised
def _land_weights(rec: dict) -> dict:
    import yaml
    from ..config import get_settings
    pv = rec["preview"]
    path = get_settings().risk_l2_contrib_path
    doc = {}
    if path.exists():
        doc = yaml.safe_load(path.read_text()) or {}
    doc.setdefault("weights", {})[pv["hazard"]] = pv["after"]
    doc.setdefault("adjusted", {})[pv["hazard"]] = _weights_block(rec)
    catalog_io.write_text(
        path,
        "# Hub-adjusted Layer-2 vulnerability weights \u2014 machine-owned, written by\n"
        "# the contribution gate on approval. Hand-edit conf/risk_l2.yml, never this.\n"
        + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))
    _ensure_staged_loaded()
    STAGED_WEIGHTS.pop(pv["hazard"], None)
    return {"hazard": pv["hazard"], "weights": pv["after"], "replaced": pv["before"],
            "file": str(path)}


def _retire_weights(rec: dict) -> dict:
    _ensure_staged_loaded()
    hz = (rec.get("preview") or {}).get("hazard", "")
    return {"removed": STAGED_WEIGHTS.pop(hz, None) is not None,
            "note": "nothing was written to the recipe for a staged adjustment"}


def visible_staged_weights(hazard: str) -> dict | None:
    """Staged weights for `hazard` if the current caller may see them. This is what
    makes a weight adjustment previewable: its author's own risk levels use it."""
    _ensure_staged_loaded()
    row = STAGED_WEIGHTS.get(str(hazard).removeprefix("hazard_"))
    if row is None or not identity.current().may_see(row.get("staged_by")):
        return None
    return row



# --------------------------------------------------------------------------- vectors

VECTOR_FIELDS = {
    "required": {
        "layer": "a short snake_case name, e.g. evacuation_centres, cr_rivers, cr_mangrove_map_2021. "
                 "A POINT layer becomes a countable asset beside hospitals/schools in every risk "
                 "answer; a LINE or POLYGON layer is measured inside any pack's area with "
                 "assemble_pack(..., vectors=[<layer>]) — km of line, km² (ha) of polygon",
        "url": "where the platform can fetch the layer: a GeoJSON FeatureCollection (EPSG:4326 "
               "lon/lat, or the CRS its `crs` member names), a ZIPPED SHAPEFILE (.shp/.shx/.dbf/.prj "
               "in one .zip) or a GEOPACKAGE (.gpkg) — any CRS is reprojected to EPSG:4326 at ingest; "
               "Point, LineString or Polygon features (or their Multi forms; one family per layer; "
               "features without geometry are dropped and counted); the COMPLETE file — a server "
               "export cut at its record limit (exceededTransferLimit) is declined; a Google Drive "
               "share link works; public host, up to the size cap",
        "title": "what the features are",
        "description": "what one feature represents, how the layer was compiled, what it excludes",
        "source": "who maintains the layer (agency), derived from what",
        "license": "e.g. CC-BY-4.0, or 'unstated' (silence is not accepted)",
        "vintage": "when the layer was last updated, YYYY-MM, or 'unstated' when the file does "
                   "not say (an honest 'unstated' beats a guessed month)",
    },
    "optional": {
        "countries": "which countries the layer covers, e.g. [Costa Rica]",
        "name_field": "the property holding each feature's name, if any. A POLYGON layer with a "
                      "name_field is also a gazetteer: its feature names resolve as `place` in "
                      "every pack and in resolve_place_time (the hub's own boundary, not a geocoder's)",
        "group_field": "a property to break the measure down by, e.g. clase or IUCN_CAT — "
                       "the citation states the km / km² / count per value",
        "layer_name": "for a GeoPackage with several feature layers, or a zip with several "
                      "shapefiles: which one to read",
        "usage_notes": "a few lines the consuming analyst reads (max 500 chars)",
        # what the server can prepare (contrib/prepare: one module per op), never typed here
        **_prep_fields("vector"),
    },
}
_VECTOR_KNOWN = set(VECTOR_FIELDS["required"]) | set(VECTOR_FIELDS["optional"])
STAGED_VECTORS: dict[str, dict] = {}
_STAGED_VECTORS_LOADED = False


def _ensure_staged_vectors_loaded() -> None:
    global _STAGED_VECTORS_LOADED
    if _STAGED_VECTORS_LOADED:
        return
    _STAGED_VECTORS_LOADED = True
    try:
        pending = store.list_contributions(status="pending", kind="vector")
    except Exception:
        return
    for rec in pending:
        pv = rec.get("preview") or {}
        if pv.get("layer") and pv.get("entry") and pv["layer"] not in STAGED_VECTORS:
            STAGED_VECTORS[pv["layer"]] = pv["entry"]


_WEB_PAGE = ("{url} answered with a web page, not a {what}: it is a portal, catalogue or "
             "viewer page (ArcGIS Hub 'explore', a Google Earth Engine catalogue entry, a data "
             "portal item). Find the page's download link for the file itself — or download it "
             "and share it from Google Drive (Anyone with the link) — and give that link")


def _is_web_page(raw: bytes) -> bool:
    head = raw[:512].lstrip().lower()
    return head.startswith((b"<!doctype html", b"<html", b"<?xml version")) and b"<html" in raw[:4096].lower()


# A map service's own XML: its capabilities (a list of layers, not a layer) or an error
# report. GDAL opens a WMS capabilities document as a "raster" with no CRS, so without
# this the contributor heard "the file carries no coordinate reference system".
_SERVICE_XML = ((b"wms_capabilities", "WMS"), (b"wmt_ms_capabilities", "WMS"),
                (b"wfs_capabilities", "WFS"), (b"capabilities", "OGC"),
                (b"serviceexceptionreport", "error"), (b"exceptionreport", "error"))


def _service_xml_problem(raw: bytes, url: str, what: str) -> str | None:
    head = raw[:4096].lstrip().lower()
    if not head.startswith(b"<"):
        return None
    for tag, kind in _SERVICE_XML:
        if b"<" + tag in head or b":" + tag in head:
            if kind == "error":
                import re
                msg = re.sub(r"<[^>]+>", " ", raw[:2000].decode("utf-8", "replace"))
                msg = " ".join(msg.split())[:200]
                return f"{url} answered with the map service's error report, not a {what}: \"{msg}\""
            return (f"{url} answered with a {kind} service description (XML), not a {what}: a "
                    "capabilities document lists a service's layers, it does not hold them. "
                    "Give the file itself, or a request that returns it (a WCS GetCoverage for "
                    "a raster, a WFS GetFeature for features), or download it and share it "
                    "from Google Drive (Anyone with the link)")
    return None


# The files of a shapefile besides the .zip that holds them; a link to any one of them
# alone used to hear "not GeoJSON, a zipped shapefile or a GeoPackage", which never
# said what to do with the folder of parts a hub actually has.
_SHAPEFILE_PARTS = (".shp", ".shx", ".dbf", ".prj", ".cpg", ".sbn", ".sbx", ".qix",
                    ".shp.xml", ".qmd")


def _shapefile_part(raw: bytes, fname: str | None) -> str | None:
    """'the .shp file <name>' when these bytes are one loose part of a shapefile, else
    None. By the name the host gave the file, or by the main file's own header
    (file code 9994, version 1000) when the name says nothing."""
    name = str(fname or "").strip()
    low = name.lower()
    for ext in sorted(_SHAPEFILE_PARTS, key=len, reverse=True):
        if low.endswith(ext):
            return f"the {ext} file {name!r}"
    if len(raw) >= 100 and raw[:4] == b"\x00\x00\x27\x0a" and raw[28:32] == b"\xe8\x03\x00\x00":
        return "a shapefile's .shp (or .shx) file"
    return None


def _vector_taken(layer: str) -> str | None:
    import re
    from ..geo import ingest, vectors
    if not re.fullmatch(vectors.NAME_RE, layer or ""):
        return "layer must be snake_case: lowercase letters, digits, underscores, 3-40 chars"
    if layer in ingest.ASSET_LAYERS or layer in ("admin",):
        return f"layer {layer!r} is a built-in OSM layer — pick another name"
    _ensure_staged_vectors_loaded()
    if layer in vectors.landed() or layer in STAGED_VECTORS:
        return f"layer {layer!r} is already contributed — contributions add layers, they do not overwrite them"
    return None


def _validate_vector(manifest) -> list[str]:
    if not isinstance(manifest, dict):
        return ["manifest must be a mapping of provenance fields"]
    m = dict(manifest)
    problems = []
    if m.pop("file", None):
        problems.append("'file' is not accepted over the MCP — the platform cannot read "
                        "your disk; give a url it can fetch")
    for k in VECTOR_FIELDS["required"]:
        if not m.get(k):
            problems.append(_missing(k))
    taken = _vector_taken(str(m.get("layer") or ""))
    if taken and m.get("layer"):
        problems.append(taken)
    unknown = _unknown(m, _VECTOR_KNOWN)
    if unknown:
        problems.append(f"unknown fields {sorted(unknown)} — every field is provenance")
    from . import notes
    problems += notes.validate(m.get("usage_notes"))
    problems += _prep_problems("vector", m)
    if m.get("url"):
        problems += _url_problems("vector", m)
    return problems


def _prepare_vector(m: dict) -> dict:
    import os
    import tempfile
    from ..geo import vectors
    from . import prepare
    taken = _vector_taken(m["layer"])
    if taken:
        raise Declined(taken)
    cap = _other_cap()
    made = None
    try:
        made = _prepared_source("vector", m, cap, vectors._dir())
        if made is not None:
            raw, fname = _read_prepared(made, m["url"], cap, m)
        else:
            try:
                raw, fname = fetch_policy.fetch(m["url"], max_bytes=cap)
            except fetch_policy.TooLarge as exc:
                # the size as the fact; what the platform does about it comes from the ops
                big = (f"{m['url']} is {prepare.size_text(exc.size)} as a download, over the "
                       f"{prepare.size_text(cap)} cap" if exc.size else
                       f"{m['url']} is over the {prepare.size_text(cap)} cap as a download")
                raise Declined(prepare.declined("vector", m, big, "vector_file_too_large",
                                                url=m["url"], bytes=exc.size, cap=cap)) from None
    except (fetch_policy.FetchRefused, prepare.PrepRefused) as exc:
        raise Declined(str(exc)) from None
    except Declined:
        raise
    except Exception as exc:
        raise Declined(f"could not fetch {m['url']}: {type(exc).__name__}: {exc}") from None
    if _is_web_page(raw):
        raise Declined(_WEB_PAGE.format(url=m["url"], what="vector file (GeoJSON, zipped shapefile, GeoPackage)"))
    service = _service_xml_problem(raw, m["url"], "vector file (GeoJSON, zipped shapefile, GeoPackage)")
    if service:
        raise Declined(service)
    part = _shapefile_part(raw, fname)
    if part:
        said = prepare.suggest({"event": "shapefile_part", "kind": "vector", "manifest": m,
                                "url": m["url"], "part": part})
        raise Declined(f"{m['url']} is {part} — one part of a shapefile, which is several files "
                       "that only work together. Put the .shp, .shx, .dbf and .prj (and the .cpg, "
                       "if there is one) of the layer in ONE .zip, share that .zip (Google Drive: "
                       "Anyone with the link) and give its link. If the folder also holds the "
                       "layer as a GeoPackage (.gpkg) or GeoJSON, that one file goes in as it is"
                       + (f" — {said}" if said else ""))
    # A zipped shapefile or a GeoPackage is read into GeoJSON on EPSG:4326 here;
    # what lands is always GeoJSON, and the record says what ingest did.
    from ..geo import vecio
    try:
        raw, prep_notes = vecio.to_geojson(raw, fname, m.get("layer_name"))
    except ValueError as exc:
        raise Declined(prepare.declined("vector", m, f"{m['url']}: {exc}", "vector_unreadable", url=m["url"], error=str(exc), head=bytes(raw[:16]))) from None
    except Exception as exc:
        raise Declined(f"{m['url']}: could not be read as a vector file: {type(exc).__name__}: {exc}") from None
    if made is not None and len(raw) > cap:
        # over the cap as stored: declined before it is parsed once more (inspect)
        raise Declined(_vector_too_large(m, f"{_size(len(raw))} as GeoJSON", len(raw), cap,
                                         _family_of(raw)))
    try:
        observed = vectors.inspect(raw)
    except ValueError as exc:
        raise Declined(f"{m['url']}: {exc}" + "".join(f" — {s}" for s in [prepare.suggest({"event": "not_features", "kind": "vector", "manifest": m, "url": m["url"], "problem": str(exc), "raw": raw})] if s)) from None
    if made is not None:
        # What the server did to the file rides the record, as a raster's does: each step's
        # inputs and sha256, and the stored GeoJSON's; the cap is on what is stored.
        import hashlib
        sha = hashlib.sha256(raw).hexdigest()
        prep_notes = [*made.notes, *(prep_notes or [])]
        prep_notes = ([f"{prep_notes[0]}; the stored file's sha256 is {sha}", *prep_notes[1:]]
                      if prep_notes else [f"prepared on the server; the stored file's sha256 is {sha}"])
        observed["fetched"] = {**made.fetched, "sha256": sha, "bytes": len(raw)}
    if prep_notes:
        observed["prepared"] = prep_notes
    vdir = vectors._dir()
    fd, tmp = tempfile.mkstemp(prefix="staged-tmp-", suffix=".geojson", dir=vdir)
    with os.fdopen(fd, "wb") as f:
        f.write(raw)
    return {"tmp": tmp, "observed": observed}


GEOJSON_FACTOR = 3             # a prepared GeoJSON this many times the cap is not parsed
PACKED_FACTOR = 1.5            # nor a prepared GeoPackage or zipped shapefile this many: as
                               # GeoJSON (x, y at 7 decimals: ~25 bytes a vertex, against 16
                               # to 32 packed) it keeps over 2/3 of its size, over the cap


def _family_of(raw: bytes) -> str | None:
    """The geometry family (points, lines, polygons) the first geometry in a GeoJSON names,
    read from its first MiB without parsing it — None when none is found there."""
    import re
    m = re.search(rb'"type"\s*:\s*"(?:Multi)?(Point|LineString|Polygon)"', raw[:1 << 20])
    return {b"Point": "points", b"LineString": "lines",
            b"Polygon": "polygons"}[m.group(1)] if m else None


def _size(n: int) -> str:
    from . import remote_clip
    return remote_clip.size_text(n)


def _vector_too_large(m: dict, size: str, n: int, cap: int, geometry=None) -> str:
    """A prepared layer over the stored cap, as the question it is: which area (clip) —
    and what the preparation ops propose (cut at its edge, a raster instead)."""
    what = f"the layer prepared from {m['url']} is {size}, over the {_size(cap)} cap"
    if m.get("clip") is None:
        text = (f"missing required field 'clip': {what} — ask the contributor which area to "
                "keep (clip: a bbox [minLon, minLat, maxLon, maxLat] in degrees, or a place or "
                "contributed area name) and resubmit with it; never guess one")
    else:
        text = (f"{what} even clipped to {m['clip']!r} — ask the contributor for a smaller "
                "area (clip) and resubmit with it; never guess one")
    from . import prepare
    return prepare.declined("vector", m, text, "vector_too_large", url=m["url"], bytes=n,
                            cap=cap, geometry=geometry)


def _read_prepared(made, url: str, cap: int, m: dict | None = None) -> tuple[bytes, str]:
    """The bytes of a prepared vector file (removed once read) and its name, which says
    to the reader what it is. Read into memory only when it can still fit the cap as
    stored (a zipped shapefile or GeoPackage keeps over 2/3 of its size as GeoJSON; a
    GeoJSON shrinks by its spacing, rarely 3-fold): one over PACKED_FACTOR (GEOJSON_FACTOR)
    times the cap is declined unread — parsed, a 159 MiB GeoPackage took 2 GiB."""
    import os
    from ..geo import vecio
    from . import remote_clip
    try:
        size = os.path.getsize(made.path)
        with open(made.path, "rb") as f:
            text = vecio.kind_of(f.read(4096), made.filename or "") == "geojson"
        if size > (GEOJSON_FACTOR if text else PACKED_FACTOR) * cap:
            raise Declined(_vector_too_large({**(m or {}), "url": url},
                                             remote_clip.size_text(size), size, cap))
        with open(made.path, "rb") as f:
            raw = f.read()
    finally:
        try:
            os.unlink(made.path)
        except OSError:
            pass
    return raw, made.filename


def _stage_vector(rec: dict, prepared: dict) -> dict:
    import os
    from ..geo import vectors
    m = rec["manifest"]
    layer, cid = m["layer"], rec["contribution_id"]
    dest = vectors._dir() / f"staged-{cid}.geojson"
    os.replace(prepared["tmp"], dest)
    entry = {"local_path": f"vectors/staged-{cid}.geojson", "title": m["title"],
             "description": m["description"], "source": m["source"],
             "license": m["license"], "vintage": m["vintage"],
             "features": prepared["observed"]["features"],
             "geometry": prepared["observed"].get("geometry", "points"),
             "bbox": prepared["observed"]["bbox"],
             **({"countries": m["countries"]} if m.get("countries") else {}),
             **({"name_field": m["name_field"]} if m.get("name_field") else {}),
             **({"group_field": m["group_field"]} if m.get("group_field") else {}),
             **({"prepared": prepared["observed"]["prepared"]}
                if prepared["observed"].get("prepared") else {}),
             **({"fetched": prepared["observed"]["fetched"]}
                if prepared["observed"].get("fetched") else {}),
             **({"usage_notes": m["usage_notes"]} if m.get("usage_notes") else {}),
             "contributed": True, "staged_by": rec["contributor_id"], "contribution_id": cid,
             "contributor_label": rec["contributor_label"], "review": _preview_review(rec)}
    _ensure_staged_vectors_loaded()
    STAGED_VECTORS[layer] = entry
    vectors.purge_clips(layer)
    fam = entry["geometry"]
    how = _where_to_test(layer, entry.get("bbox"), "vectors", fam)
    if fam != "points" and entry.get("group_field") and how.startswith("assemble_pack"):
        how += f", broken down by {entry['group_field']}"
    if fam == "polygons" and entry.get("name_field"):
        how += (f"; the features' {entry['name_field']} values now resolve as `place` "
                "(resolve_place_time(place=<a feature's name>))")
    gp = m.get("group_field")
    props = prepared["observed"].get("properties") or []
    warn = []
    import re as _re
    vin = _re.match(r"(\d{4})", str(m.get("vintage") or ""))
    for note in prepared["observed"].get("prepared") or []:
        named = _re.search(r"layer (\S+)|shapefile (\S+)", note)
        years = _re.findall(r"(?<!\d)((?:19|20)\d\d)(?!\d)", " ".join(g for g in (named.groups() if named else ()) if g))
        if vin and years and vin.group(1) not in years:
            warn.append(f"the file's own layer name carries the year {', '.join(sorted(set(years)))} but the "
                        f"declared vintage is {m.get('vintage')} — confirm which version this is")
    if gp and gp not in props:
        warn.append(f"group_field {gp!r} is not a property of the features (properties: "
                    f"{', '.join(props[:12])}) — the breakdown will be empty")
    nf = m.get("name_field")
    if nf and nf not in props:
        warn.append(f"name_field {nf!r} is not a property of the features (properties: "
                    f"{', '.join(props[:12])}) — no feature will carry a name")
    return {"layer": layer, "observed": prepared["observed"], "staged_file": str(dest),
            "entry": entry, **({"hints": warn} if warn else {}),
            "how_to_test": how + "; only you and reviewers see it until it is approved"}


def _land_vector(rec: dict) -> dict:
    import os
    from ..geo import vectors
    m, preview = rec["manifest"], rec["preview"]
    layer = m["layer"]
    src = vectors.master_path(preview["entry"])
    dest = vectors._dir() / f"{layer}.geojson"
    if dest.exists():
        raise Declined(f"layer {layer!r} already landed")
    os.replace(src, dest)
    # the preview's own marker stays behind: a landed layer is reviewed, or says it was not
    entry = {k: v for k, v in preview["entry"].items()
             if k not in ("staged_by", "contributor_label", "review")}
    entry["local_path"] = f"vectors/{layer}.geojson"
    if rec.get("auto_approved"):
        entry["review"] = "auto-approved — no human reviewed this layer"
    vectors.register(layer, entry)
    _ensure_staged_vectors_loaded()
    STAGED_VECTORS.pop(layer, None)
    vectors.purge_clips(layer)
    return {"layer": layer, "file": str(dest), "features": entry.get("features")}


def _retire_vector(rec: dict) -> dict:
    from pathlib import Path
    from ..geo import vectors
    preview = rec.get("preview") or {}
    layer = preview.get("layer", "")
    _ensure_staged_vectors_loaded()
    STAGED_VECTORS.pop(layer, None)
    vectors.unregister(layer)
    vectors.purge_clips(layer)
    path = Path(preview.get("staged_file") or "")
    if path.is_file():
        retired = path.with_suffix(".geojson.retired")
        path.rename(retired)
        return {"removed": True, "staged_file": f"moved aside to {retired.name}", "note": _HISTORY}
    return {"removed": False, "note": "no staged file remains"}


def visible_staged_vectors() -> dict:
    """{layer: entry} for the staged point layers the current caller may see."""
    _ensure_staged_vectors_loaded()
    caller = identity.current()
    return {layer: _as_preview(e) for layer, e in STAGED_VECTORS.items()
            if caller.may_see(e.get("staged_by"))}

# --------------------------------------------------------------------------- amend

AMEND_FIELDS = {
    "required": {
        "layer": "an APPROVED contributed layer to correct — a raster (hazard_*, risk_*, "
                 "vulnerability_*, population_*, landcover_*, …) or a vector layer (points, "
                 "lines or polygons). Built-in layers are corrected through code review, not here",
        "fields": "only the corrected values: any of title, description, usage_notes, source, "
                  "license, vintage (and units, for a raster). The file and its contract do "
                  "not change — a different file is a new layer",
        "rationale": "what was wrong with the record, in a sentence a reviewer can check "
                     "(e.g. 'the data holds one value per district, not per sub-district')",
    },
    "optional": {},
}
_AMENDABLE = ("title", "description", "usage_notes", "source", "license", "vintage")
_AMENDABLE_CONTRACT = ("units",)

# Staged corrections: the contributor's own packs show the corrected record, nobody
# else's do, until a reviewer approves — the same preview rule as every other kind.
STAGED_AMENDS: dict[str, dict] = {}


def _amend_target(layer: str):
    """('raster' | 'vector', current row) for an approved contributed layer, else None.
    Read from the machine-owned landing files, never the merged catalog: a staged or
    hand-authored row is not something this kind may rewrite."""
    import yaml
    from ..config import get_settings
    path = get_settings().tiffs_contrib_path
    if path.exists():
        rows = yaml.safe_load(path.read_text()) or {}
        if layer in rows and isinstance(rows[layer], dict):
            row = dict(rows[layer])
            try:
                doc = yaml.safe_load(get_settings().raster_schema_contrib_path.read_text()) or {}
                row["units"] = ((doc.get("layers") or {}).get(layer) or {}).get("units")
            except Exception:
                row["units"] = None
            return "raster", row
    from ..geo import vectors
    entry = vectors.landed().get(layer)
    if entry:
        return "vector", dict(entry)
    return None


def _validate_amend(manifest) -> list[str]:
    if not isinstance(manifest, dict):
        return ["manifest must be a mapping with layer, fields and rationale"]
    m = dict(manifest)
    problems = []
    unknown = set(m) - set(AMEND_FIELDS["required"]) - set(AMEND_FIELDS["optional"])
    if unknown:
        problems.append(f"unknown fields {sorted(unknown)} — layer, fields and rationale only")
    layer = str(m.get("layer") or "").strip()
    target = _amend_target(layer) if layer else None
    if not layer:
        problems.append("missing required field 'layer'")
    elif target is None:
        problems.append(f"{layer!r} is not an approved contributed layer — only those can be "
                        "corrected here; a built-in layer's record is corrected in code review, "
                        "and a pending contribution is withdrawn and resubmitted")
    fields = m.get("fields")
    if not isinstance(fields, dict) or not fields:
        problems.append("missing required field 'fields' — the corrected values, e.g. "
                        "{\"description\": \"…\", \"usage_notes\": \"…\"}")
    else:
        allowed = set(_AMENDABLE) | (set(_AMENDABLE_CONTRACT)
                                     if target and target[0] == "raster" else set())
        bad = sorted(set(fields) - allowed)
        if bad:
            problems.append(f"fields {bad} cannot be amended — one of: {', '.join(sorted(allowed))}. "
                            "The file and its declared contract do not change: a different file "
                            "is a new layer")
        empty = sorted(k for k, v in fields.items() if not str(v or "").strip())
        if empty:
            problems.append(f"fields {empty} are empty — a correction states the right value; "
                            "it does not erase the record")
        from . import notes
        problems += notes.validate(fields.get("usage_notes"))
    if not str(m.get("rationale") or "").strip():
        problems.append("missing required field 'rationale' — a correction with no stated reason "
                        "cannot be reviewed")
    if layer and target is not None:
        caller = identity.current()
        owner = _layer_contributor(layer, target[0])
        if not (caller.is_reviewer or (owner and caller.owns(owner))):
            problems.append(f"only the contributor of {layer!r} or a reviewer may correct its "
                            "record" + ("" if owner else " — it landed outside the contribution "
                                        "gate, so only a reviewer may"))
        if isinstance(fields, dict):
            from ..mcp.packs import _is_synthetic
            row = target[1]
            after = {**row, **{k: v for k, v in fields.items() if k in _AMENDABLE}}
            if _is_synthetic(row) and not _is_synthetic(after):
                problems.append(f"{layer!r} is declared a synthetic or demonstration layer; a "
                                "correction cannot remove that declaration — every answer built "
                                "on it leads with it")
    if layer:
        _ensure_staged_loaded()
        pending = STAGED_AMENDS.get(layer)
        if pending:
            caller = identity.current()
            mine = caller.is_reviewer or caller.owns(pending.get("staged_by"))
            problems.append(f"a correction of {layer!r} is already pending review"
                            + (f" ({pending.get('contribution_id')}) — withdraw it or wait for "
                               "the decision" if mine else ""))
    return problems


def _layer_contributor(layer: str, target_kind: str) -> str | None:
    """Who contributed `layer` through the gate (the approved record's contributor),
    or None when it landed some other way."""
    try:
        for rec in store.list_contributions(status="approved", kind=target_kind):
            if str((rec.get("manifest") or {}).get("layer") or "") == layer:
                return rec.get("contributor_id")
    except Exception:
        return None
    return None


def _prepare_amend(m: dict) -> dict:
    """The before and after of every field that actually changes — the record and the
    reviewer both see what the correction replaces, not only its new text."""
    layer = str(m["layer"]).strip()
    target_kind, row = _amend_target(layer)
    after = {k: str(v).strip() for k, v in m["fields"].items()}
    changed = {k: {"from": row.get(k), "to": v} for k, v in after.items()
               if str(row.get(k) or "").strip() != v}
    if not changed:
        raise Declined(f"the record of {layer!r} already says exactly this")
    return {"layer": layer, "target_kind": target_kind,
            "before": {k: row.get(k) for k in changed},
            "after": {k: after[k] for k in changed}, "changed": changed}


def _stage_amend(rec: dict, prepared: dict) -> dict:
    _ensure_staged_loaded()
    STAGED_AMENDS[prepared["layer"]] = {
        "target_kind": prepared["target_kind"], "fields": prepared["after"],
        "staged_by": rec["contributor_id"], "contribution_id": rec["contribution_id"],
        "contributor_label": rec["contributor_label"],
        "rationale": rec["manifest"].get("rationale")}
    target = _amend_target(prepared["layer"])
    row = (target or (None, {}))[1]
    if prepared["target_kind"] == "raster":
        from pathlib import Path
        from ..config import get_settings
        bounds = _raster_bounds(get_settings().tiffs_dir / Path(str(row.get("local_path") or "-")).name)
        how = _where_to_test(prepared["layer"], bounds, "layers")
    else:
        how = _where_to_test(prepared["layer"], row.get("bbox"), "vectors",
                             row.get("geometry", "points"))
    return {**prepared,
            "how_to_test": (how + " — your packs show the corrected record; everyone else's "
                            "show the current one until a reviewer approves")}


@catalog_io.serialised
def _land_amend(rec: dict) -> dict:
    """Rewrite the landed row with the corrected values and keep what they replaced:
    `amended` is the row's own history, newest last."""
    import yaml
    from ..config import get_settings
    pv = rec["preview"]
    layer, after = pv["layer"], pv["after"]
    history = {"contribution_id": rec["contribution_id"], "by": rec["contributor_label"],
               "rationale": rec["manifest"].get("rationale"), "replaced": pv["before"],
               **({"review": _review_note(rec, "correction")} if rec.get("auto_approved") else {})}
    row_fields = {k: v for k, v in after.items() if k in _AMENDABLE}

    def reviewed(current: dict) -> dict:
        """Every citation reads the row's `review`; an unreviewed correction says so there."""
        if not rec.get("auto_approved"):
            return {}
        note = (f"record corrected by auto-approve ({rec['contribution_id']}) — no human "
                "reviewed the correction")
        prior = current.get("review")
        return {"review": f"{prior}; {note}" if prior else note}
    if pv["target_kind"] == "raster":
        s = get_settings()
        rows = yaml.safe_load(s.tiffs_contrib_path.read_text()) or {}
        if layer not in rows:
            raise Declined(f"{layer!r} is no longer a landed raster — nothing to correct")
        rows[layer] = {**rows[layer], **row_fields, **reviewed(rows[layer]),
                       "amended": [*(rows[layer].get("amended") or []), history]}
        catalog_io.write_text(
            s.tiffs_contrib_path,
            "# Contributed raster rows — machine-owned; written by the\n"
            "# contribution gate. Hand-edit conf/tiffs.yml, never this.\n"
            + yaml.safe_dump(rows, sort_keys=False, allow_unicode=True))
        if "units" in after:
            sp = s.raster_schema_contrib_path
            doc = (yaml.safe_load(sp.read_text()) or {}) if sp.exists() else {}
            doc.setdefault("layers", {}).setdefault(layer, {})["units"] = after["units"]
            catalog_io.write_text(sp, "# Contributed raster contracts — machine-owned.\n"
                                  + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))
    else:
        from ..geo import vectors
        entry = vectors.landed().get(layer)
        if entry is None:
            raise Declined(f"{layer!r} is no longer a landed vector layer — nothing to correct")
        vectors.register(layer, {**entry, **row_fields, **reviewed(entry),
                                 "amended": [*(entry.get("amended") or []), history]})
    _ensure_staged_loaded()
    STAGED_AMENDS.pop(layer, None)
    return {"layer": layer, "corrected": after, "replaced": pv["before"]}


def _retire_amend(rec: dict) -> dict:
    _ensure_staged_loaded()
    layer = (rec.get("preview") or {}).get("layer", "")
    return {"removed": STAGED_AMENDS.pop(layer, None) is not None,
            "note": "nothing was written to the layer's record for a staged correction"}


def visible_staged_amends() -> dict:
    """{layer: staged correction} the current caller may see — its author's packs read
    the corrected record, as a preview."""
    _ensure_staged_loaded()
    caller = identity.current()
    return {layer: a for layer, a in STAGED_AMENDS.items()
            if caller.may_see(a.get("staged_by"))}


def amended_row(layer: str, row: dict, contract: bool = False) -> dict:
    """`row` with the caller's own staged correction laid over it, marked as unreviewed
    so any pack that reads it is a preview. `contract` picks the contract fields."""
    a = visible_staged_amends().get(layer)
    if not a:
        return row
    keys = _AMENDABLE_CONTRACT if contract else _AMENDABLE
    over = {k: v for k, v in (a.get("fields") or {}).items() if k in keys}
    if contract:
        return {**row, **over}
    # marked even when only contract fields (units) change: whatever reads this row
    # reads an unreviewed record, and the pack it lands in must be a preview
    return {**row, **over, "staged_by": a.get("staged_by"),
            "contribution_id": a.get("contribution_id"),
            "review": (f"{PREVIEW} — a staged correction of this record "
                       f"({a.get('contribution_id')}), not yet approved by a reviewer")}


# --------------------------------------------------------------------------- unlanding
# An APPROVED contribution taken down — by its contributor (withdraw) or by a
# reviewer (reject). With auto-approve on, a mistaken layer is live for every caller
# the moment it lands, and approved contributions could not be withdrawn or rejected
# over MCP: a change map taken for a land-cover stack stayed the default stack. Each
# kind undoes its own landing through the removal the CLI runs (contrib/removal.py):
# future use stops; packs and receipts already minted stay replayable. Every one
# raises Declined, in words, when it cannot.

def _unland_document(rec: dict) -> dict:
    from ..rag.store import Corpus
    from . import removal
    landing, m = rec.get("landing") or {}, rec.get("manifest") or {}
    doc_id = landing.get("doc_id") or (rec.get("preview") or {}).get("doc_id")
    if not doc_id:
        raise Declined("the record names no landed doc_id, so there is nothing to take down")
    if landing.get("corpus"):
        corpus = Corpus(landing["corpus"])
    else:
        corpus, why = sources._corpus_for(m.get("pack") or "food-security")
        if corpus is None:
            raise Declined(why)
    hit = corpus.find(doc_id)
    if hit and (hit.get("metadata") or {}).get("staged_by"):
        raise Declined(f"doc_id {doc_id} in the {corpus.name} library is someone's staged "
                       "copy, not this landing — nothing of this contribution is live")
    out = corpus.remove(doc_id)
    if not out["found"]:
        return {"removed": False, "note": f"doc_id {doc_id} is no longer in the {corpus.name} "
                                          "library — nothing of it was being served"}
    return {"removed": True, "doc_id": doc_id, "library": corpus.name,
            "removed_chunks": out["removed_chunks"],
            "raw_archive_kept": out.get("raw_archive_kept", False), "note": removal._HISTORY}


def _not_this_landing(name: str, row: dict | None, rec: dict, recorded=None, live=None) -> dict | None:
    """None when the live `row` under `name` is this contribution's landing; else the
    take-down's answer, removing nothing. Two take-downs of one contribution can race a
    resubmission of the freed name: the late one must not remove the NEW layer. A row
    landed before rows carried their contribution id is matched on what its landing
    recorded (`recorded`: a sha or a url) against the row's own (`live`), when both are
    known; with neither it is taken as this one's."""
    have = (row or {}).get("contribution_id")
    if have and have != rec["contribution_id"]:
        why = f"the live row is contribution {have}'s"
    elif not have and recorded and live and recorded != live:
        why = "the live row is not what this contribution landed"
    else:
        return None
    return {"removed": False, "already_replaced": True,
            "note": (f"{name!r} was already taken down and has been replaced since — {why}, "
                     "not this one's; nothing was removed")}


def _unland_feed(rec: dict) -> dict:
    """A landed table or feed: its row leaves conf/feeds and the live registry at once;
    a table's archived copy moves aside, kept for replay."""
    import yaml
    from ..config import get_settings
    from ..mcp import registry
    from . import removal
    ds = (rec.get("manifest") or {}).get("dataset")
    yml = get_settings().feeds_conf_dir / f"{ds}.yml"
    if ds and yml.is_file():
        spec = yaml.safe_load(yml.read_text()) or {}
        fetch = spec.get("fetch") or {}
        landing = rec.get("landing") or {}
        recorded, live = ((landing.get("sha256"), fetch.get("sha256")) if rec["kind"] == "table"
                          else (((rec.get("manifest") or {}).get("fetch") or {}).get("url"),
                                fetch.get("url")))
        other = _not_this_landing(ds, spec, rec, recorded, live)
        if other:
            return other
    out = removal.remove_feed(ds)
    if out["status"] != "removed":
        if ds not in registry.FEEDS:
            return {"removed": False, "note": f"{ds!r} is no longer a platform feed — nothing "
                                              "of it was being served"}
        raise Declined("; ".join(out["failures"]))
    registry.reload_declarative_feeds()
    return {"removed": True, "dataset": ds, "feed_row": out["feed_row"],
            **({"archived_copy": out["archived_copy"]} if out.get("archived_copy") else {}),
            "note": removal._HISTORY}


def _unland_raster(rec: dict) -> dict:
    """A landed layer leaves the catalog and its declared contract; a land-cover year
    leaves its stack, and a stack with no year left leaves with it — so it is no
    longer a stack any pack can choose. The file moves aside, kept for replay."""
    from ..geo import tiffs
    from . import removal
    layer = (rec.get("manifest") or {}).get("layer")
    cat = tiffs._base()                          # every landed row, whoever asks
    if layer not in cat:
        return {"removed": False, "note": f"{layer!r} is no longer in the catalog — nothing of "
                                          "it was being served"}
    other = _not_this_landing(layer, cat[layer], rec)
    if other:
        return other
    out = removal.remove_raster(layer)
    if out["status"] != "removed":
        raise Declined("; ".join(out["failures"]))
    return {"removed": True, **{k: v for k, v in out.items() if k not in ("status", "note")},
            "note": removal._HISTORY}


def _unland_vector(rec: dict) -> dict:
    from pathlib import Path
    from ..geo import vectors
    from . import removal
    layer = (rec.get("manifest") or {}).get("layer")
    entry = vectors.landed().get(layer)
    if not entry:
        return {"removed": False, "note": f"{layer!r} is no longer a landed vector layer — "
                                          "nothing of it was being served"}
    other = _not_this_landing(layer, entry, rec)
    if other:
        return other
    vectors.unregister(layer)
    out = {"removed": True, "layer": layer, "registry_row": "removed",
           "clips_purged": vectors.purge_clips(layer)}
    path = Path(vectors.master_path(entry))
    if path.is_file():
        retired = path.with_name(path.name + ".retired")
        path.rename(retired)
        out["file"] = f"moved aside to {retired.name} (kept for replay)"
    return {**out, "note": removal._HISTORY}


def _weights_block(rec: dict) -> dict:
    """The `adjusted` block an approved weights contribution writes — on landing, and
    again when a later one is taken down and this one is in force once more."""
    auto = rec.get("auto_approved") or rec.get("reviewer_id") == "auto-approve"
    return {"by": rec["contributor_label"], "contribution_id": rec["contribution_id"],
            "rationale": (rec.get("manifest") or {}).get("rationale"),
            "replaced": (rec.get("preview") or {}).get("before"),
            **({"review": _review_note({"auto_approved": True}, "recipe")} if auto else {}),
            **({"usage_notes": rec["manifest"]["usage_notes"]}
               if (rec.get("manifest") or {}).get("usage_notes") else {})}


@catalog_io.serialised
def _unland_weights(rec: dict) -> dict:
    """The hazard's weights go back to what was in force before: the latest OTHER
    approved adjustment for it, else the platform recipe (conf/risk_l2.yml)."""
    import yaml
    from ..config import get_settings
    from . import removal
    hz = (rec.get("preview") or {}).get("hazard")
    path = get_settings().risk_l2_contrib_path
    doc = (yaml.safe_load(path.read_text()) or {}) if path.exists() else {}
    adj = (doc.get("adjusted") or {}).get(hz) or {}
    if adj.get("contribution_id") != rec["contribution_id"]:
        return {"removed": False,
                "note": (f"a later adjustment ({adj['contribution_id']}) is in force for {hz}, so "
                         "this one no longer is — nothing to take down" if adj.get("contribution_id")
                         else f"no adjustment is in force for {hz} — nothing to take down")}
    earlier = next((r for r in store.list_contributions(status="approved", kind="weights")
                    if r["contribution_id"] != rec["contribution_id"]
                    and (r.get("preview") or {}).get("hazard") == hz
                    and r.get("created_at", "") < rec.get("created_at", "")), None)
    if earlier:
        doc.setdefault("weights", {})[hz] = earlier["preview"]["after"]
        doc.setdefault("adjusted", {})[hz] = _weights_block(earlier)
        now = f"the earlier approved adjustment {earlier['contribution_id']} is in force again"
    else:
        doc.get("weights", {}).pop(hz, None)
        doc.get("adjusted", {}).pop(hz, None)
        now = "the platform recipe (conf/risk_l2.yml) is in force again"
    catalog_io.write_text(
        path,
        "# Hub-adjusted Layer-2 vulnerability weights — machine-owned, written by\n"
        "# the contribution gate on approval. Hand-edit conf/risk_l2.yml, never this.\n"
        + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))
    return {"removed": True, "hazard": hz, "now": now, "note": removal._HISTORY}


@catalog_io.serialised
def _unland_amend(rec: dict) -> dict:
    """A correction taken back: every field that still says what it set returns to
    what it replaced; a field a later correction changed again is left alone and named."""
    import yaml
    from ..config import get_settings
    from . import removal
    pv, cid = rec.get("preview") or {}, rec["contribution_id"]
    layer, after, before = pv.get("layer"), pv.get("after") or {}, pv.get("before") or {}
    target = _amend_target(str(layer or ""))
    if target is None:
        return {"removed": False, "note": f"{layer!r} is no longer a landed layer — nothing to restore"}
    kind, row = target
    restore = {k: before.get(k) for k, v in after.items()
               if str(row.get(k) or "").strip() == str(v).strip()}
    kept = sorted(set(after) - set(restore))
    if not restore:
        return {"removed": False, "note": f"later corrections replaced every field this one set "
                                          f"({', '.join(kept)}) — none of it is in force"}

    def undone(current: dict) -> dict:
        fields = {k: v for k, v in current.items() if k not in restore or k not in _AMENDABLE}
        fields.update({k: v for k, v in restore.items() if k in _AMENDABLE and v is not None})
        review = "; ".join(p for p in str(current.get("review") or "").split("; ")
                           if p and f"({cid})" not in p)
        fields.pop("review", None)
        return {**fields, **({"review": review} if review else {}),
                "amended": [*(current.get("amended") or []),
                            {"contribution_id": cid, "withdrawn": True, "restored": restore}]}
    s = get_settings()
    if kind == "raster":
        rows = yaml.safe_load(s.tiffs_contrib_path.read_text()) or {}
        rows[layer] = undone(rows[layer])
        catalog_io.write_text(
            s.tiffs_contrib_path,
            "# Contributed raster rows — machine-owned; written by the\n"
            "# contribution gate. Hand-edit conf/tiffs.yml, never this.\n"
            + yaml.safe_dump(rows, sort_keys=False, allow_unicode=True))
        if "units" in restore:
            sp = s.raster_schema_contrib_path
            doc = (yaml.safe_load(sp.read_text()) or {}) if sp.exists() else {}
            doc.setdefault("layers", {}).setdefault(layer, {})["units"] = restore["units"]
            catalog_io.write_text(sp, "# Contributed raster contracts — machine-owned.\n"
                                  + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))
    else:
        from ..geo import vectors
        vectors.register(layer, undone(vectors.landed()[layer]))
    return {"removed": True, "layer": layer, "restored": restore,
            **({"left_as_corrected_later": kept} if kept else {}), "note": removal._HISTORY}


# --------------------------------------------------------------------------- methods

# Staged methods: the contributor's own answers compute them, nobody else's do,
# until a reviewer approves (contrib/methods.py for_pack reads this).
STAGED_METHODS: dict[str, dict] = {}


def _validate_method(manifest) -> list[str]:
    return _methods.validate(manifest)


def _prepare_method(m: dict) -> dict:
    """The live half of the check: every input answers and the method runs on its rows."""
    taken = _methods.name_taken(str(m["method"]))
    if taken:
        raise Declined(taken)
    try:
        return _methods.prepare(m)
    except _methods.MethodError as exc:
        raise Declined(str(exc)) from None


def _stage_method(rec: dict, prepared: dict) -> dict:
    _ensure_staged_loaded()
    row = {**_methods.row_from(rec), "staged_by": rec["contributor_id"],
           "review": _preview_review(rec)}
    STAGED_METHODS[row["method"]] = row
    packs = " or ".join(row.get("packs") or [])
    return {"method": row["method"], "row": row, "inputs": prepared["inputs"],
            "sample": prepared["sample"],
            "how_to_test": (f"ask a {packs} question about a place its inputs cover: the pack "
                            "computes this method there and cites it; only you and reviewers "
                            "see it until it is approved")}


@catalog_io.serialised
def _land_method(rec: dict) -> dict:
    import yaml
    m = rec["manifest"]
    name = str(m["method"])
    path = _methods._dir() / f"{name}.yml"
    if path.exists():
        raise Declined(f"{path.name} already exists — contributions never overwrite")
    note = _review_note(rec, "method")
    row = {**_methods.row_from(rec), **({"review": note} if note else {})}
    path.parent.mkdir(parents=True, exist_ok=True)
    catalog_io.write_text(
        path,
        "# A contributed method, machine-owned: written by the contribution gate on\n"
        "# approval. Withdraw it with contribute_status; never hand-edit it.\n"
        + yaml.safe_dump(row, sort_keys=False, allow_unicode=True))
    _methods.reload()
    _ensure_staged_loaded()
    STAGED_METHODS.pop(name, None)
    return {"method": name, "file": str(path)}


def _retire_method(rec: dict) -> dict:
    _ensure_staged_loaded()
    name = (rec.get("preview") or {}).get("method") or (rec.get("manifest") or {}).get("method") or ""
    removed = STAGED_METHODS.pop(str(name), None) is not None
    return {"removed": removed, "note": "nothing was written to disk for a staged method"}


@catalog_io.serialised
def _unland_method(rec: dict) -> dict:
    """A landed method stops running in every pack at once. Its file is kept beside,
    renamed, so a receipt citing it can still show what it computed."""
    import yaml
    name = str((rec.get("manifest") or {}).get("method") or "")
    path = _methods._dir() / f"{name}.yml"
    if not name or not path.is_file():
        return {"removed": False, "note": f"{name!r} is no longer a platform method — nothing "
                                          "of it was running"}
    try:
        owner = (yaml.safe_load(path.read_text()) or {}).get("contribution_id")
    except Exception:
        owner = None
    if owner and owner != rec.get("contribution_id"):
        return {"removed": False, "note": f"{path.name} now belongs to a later contribution "
                                          f"({owner}); it was left in place"}
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    kept = path.with_name(f"{path.name}.retired-{stamp}")
    os.replace(path, kept)
    _methods.reload()
    return {"removed": True, "method": name, "kept_as": kept.name, "note": _HISTORY}


_KINDS = {
    "document": {"what": "a PDF, DOCX or TXT report or a Google Doc, for a pack's library",
                 "lands_on_trust": True,
                 "validate": _validate_document, "prepare": _prepare_document,
                 "stage": _stage_document, "land": _land_document,
                 "retire": _retire_document, "unland": _unland_document,
                 "fields": DOCUMENT_FIELDS, "said_as": ("document", "library", "publication"),
                 "title": lambda m: str(m.get("title") or "untitled document")},
    "table": {"what": "a CSV of values, as a link or the text itself",
              "lands_on_trust": True,
              "validate": _validate_table, "prepare": _prepare_table,
              "stage": _stage_table, "land": _land_table, "retire": _retire_table,
              "unland": _unland_feed, "fields": TABLE_FIELDS, "said_as": ("table", "csv"),
              "title": lambda m: f"{m.get('title') or 'untitled table'} ({m.get('dataset')})"},
    "feed": {"what": "a live API, index series or map service",
             "lands_on_trust": True,
             "validate": _validate_feed, "prepare": _prepare_feed,
             "stage": _stage_feed, "land": _land_feed, "retire": _retire_feed,
             "unland": _unland_feed, "fields": FEED_FIELDS, "said_as": ("feed", "api"),
             "title": lambda m: f"{m.get('title') or 'untitled feed'} ({m.get('dataset')})"},
    "raster": {"what": "a GeoTIFF or GDAL-readable grid: a hazard, class, measure or population layer",
               "lands_on_trust": True,
               "validate": _validate_raster, "prepare": _prepare_raster,
               "stage": _stage_raster, "land": _land_raster, "retire": _retire_raster,
               "unland": _unland_raster, "fields": RASTER_FIELDS,
               "said_as": ("raster", "stack", "hazard", "grid"),
               "prep": {"source": _raster_prep_source, "finish": _raster_prep_finish},
               "preview": lambda m, p: _preview_raster(m, p),
               "title": lambda m: f"{m.get('title') or 'untitled layer'} ({m.get('layer')})"},
    "vector": {"what": "points, lines or polygons: sites, rivers, boundaries, an official map",
               "lands_on_trust": True,
               "validate": _validate_vector, "prepare": _prepare_vector,
               "stage": _stage_vector, "land": _land_vector, "retire": _retire_vector,
               "unland": _unland_vector, "fields": VECTOR_FIELDS,
               "said_as": ("vector", "polygon", "boundary", "boundaries", "points"),
               "preview": lambda m, p: _preview_vector(m, p),
               "title": lambda m: f"{m.get('title') or 'untitled point layer'} ({m.get('layer')})"},
    "weights": {"what": "vulnerability weights for one hazard", "lands_on_trust": False,
                "validate": _validate_weights, "prepare": _prepare_weights,
                "stage": _stage_weights, "land": _land_weights, "retire": _retire_weights,
                "unland": _unland_weights, "fields": WEIGHTS_FIELDS, "said_as": ("weights",),
                "title": lambda m: f"vulnerability weights for {m.get('hazard')}"},
    "amend": {"what": "a correction of an approved contribution's record", "lands_on_trust": True,
              "validate": _validate_amend, "prepare": _prepare_amend,
              "stage": _stage_amend, "land": _land_amend, "retire": _retire_amend,
              "unland": _unland_amend, "fields": AMEND_FIELDS,
              "title": lambda m: f"correction of the record of {m.get('layer')}"},
    "method": {"what": "a formula, threshold, index or rule that packs compute and cite; how: "
                       + _methods.SKILL, "lands_on_trust": True,
               "validate": _validate_method, "prepare": _prepare_method,
               "stage": _stage_method, "land": _land_method, "retire": _retire_method,
               "unland": _unland_method, "fields": _methods.METHOD_FIELDS,
               "said_as": ("contributed method", "formula", "equation", "calculation"),
               "preview": lambda m, p: {"method": m.get("method"), "runs_in": m.get("packs"),
                                        "inputs": p.get("inputs"), "checked": [
                                            "every field and step", "the worked examples, re-run",
                                            "one run on real rows of each input"],
                                        "sample": p.get("sample")},
               "title": lambda m: f"{m.get('title') or 'untitled method'} ({m.get('method')})"},
}


def kinds_named(text) -> list[str]:
    """The kinds `text` names by their own words (each row's `said_as`), in KINDS order:
    what a decline or a declared gap is missing, as a contribution kind."""
    low = str(text or "").lower()
    return [k for k in KINDS if any(re.search(rf"\b{re.escape(w)}(?:e?s)?\b", low)
                                    for w in _KINDS[k].get("said_as", ()))]


def source_kinds() -> list[str]:
    """Every kind whose form asks for a `source`: what can fill a source the platform lacks."""
    return [k for k in KINDS if "source" in (_KINDS[k]["fields"].get("required") or {})]


# What the tool's core description has no room for, said on the form it applies to.
_FORM_NOTES = {
    "feed": ("A feed is test-queried once before it is accepted, so a wrong index name or dead "
             "URL is refused with the adapter's reason."),
    "raster": "A raster is fetched and verified against its declared contract before it is accepted.",
    "amend": "`amend` corrects an approved layer's record, never its file or contract.",
}


def _trusted_words() -> str:
    """The trusted_contributor role's exception to review, where a store can hold the role."""
    from .. import authz
    if not authz.enabled():
        return ""
    return (" A holder of the trusted_contributor role sees a clean one land at once (status "
            "approved; `review` says why), except weights, a correction of someone else's "
            "record, and what a person must check (a licence that restricts redistribution, "
            "e-mail addresses in a document, a method where methods are reviewed).")


def _review_words() -> str:
    """Who reviews, in the deployment's own mode — the form's share of the core description."""
    from ..config import get_settings
    if get_settings().grp_auto_approve:
        return ("Human review is switched off here, not removed: a clean submission lands at once "
                "(if landing fails it is left {status: staged, auto_approve: why} for a reviewer). "
                "A licence that restricts redistribution (no redistribution, not without written "
                "permission, all rights reserved — non-commercial alone is fine) waits for a human "
                "reviewer.")
    return ("A clean submission is STAGED and served to its contributor and reviewers on every "
            "query path — search, inventory, feeds, evidence packs — under the same relevance "
            "ranking as any other source, until a reviewer approves it." + _trusted_words())


def form(kind: str) -> dict:
    """A kind's form on demand, from the row the gate validates against: its fields, what
    the server prepares for it, whether it previews. Nothing is stored."""
    if kind not in _KINDS:
        return {"status": "declined", "kind": kind, "problems": [_unknown_kind(kind)],
                "forms": FORM_CALL}
    spec = _KINDS[kind]
    try:
        prepares = sorted(prepare.fields(kind))
    except Exception:
        prepares = []
    out = {"status": "form", "kind": kind, "what": spec.get("what", ""),
           "fields": spec["fields"], "preview": "preview" in spec,
           **({"how": spec["fields"]["guide"]} if spec["fields"].get("guide") else {}),
           "next": (f"contribute_submit(kind={kind!r}, manifest={{...the required fields...}})"
                    + (" — preview: true first shows what would land and stores nothing"
                       if "preview" in spec else "")),
           "note": ("Declared fields (title, description, source, licence, vintage, countries) "
                    "are the CONTRIBUTOR'S OWN WORDS: missing one, ask and stop; never compose "
                    "it, and never submit before they answer. " + AS_GIVEN + " " + _review_words()
                    + (" " + _FORM_NOTES[kind] if kind in _FORM_NOTES else ""))}
    if prepares:
        out["prepares"] = prepares
    from .. import authz
    if authz.enabled():                   # who may see it: the contributor's choice, every kind
        out["sharing"] = {
            "visibility": ("optional: who may see the contribution once approved — private "
                           "(you, reviewers), hub (every member of your hub), platform (every "
                           "signed-in caller; the default), public (everyone, including anonymous "
                           "callers). ASK the contributor; never choose for them."),
            "share_users": "optional: user ids to grant in addition to the level",
            "share_hubs": "optional: hub ids to grant in addition to the level",
            "later": "contribute_share(contribution_id, action='visibility'|'grant'|'revoke') changes it"}
    return out


# --------------------------------------------------------------------------- records

_PUBLIC = ("contribution_id", "kind", "status", "title", "contributor_label",
           "created_at", "updated_at", "preview", "landing", "decision_note",
           "reviewer_label", "problems", "held_for_review", "unlanded",
           "prepared_automatically", "sharing", "authz_pending", "role_not_checked")


# A licence that keeps the platform from serving the data on: the platform hosts a
# copy and hands it to every caller, which IS redistribution. Non-commercial alone
# is not on this list — serving it for decision support is not commercial use.
_NO_REDISTRIBUTION = (
    # "no redistribution", "no sub-licensing or redistribution", "not for redistribution"
    # — a list of forbidden uses, never "no restrictions on redistribution"
    re.compile(r"\b(?:no|not\s+for)\s+(?:[\w-]+(?:\s+use)?\s*(?:,|\bor\b|\band\b|/)\s*){0,3}"
               r"(?:re-?distribution|redistributing)\b", re.I),
    re.compile(r"\b(?:not|never)\s+(?:be\s+)?(?:re-?distributed|redistribute)\b", re.I),
    re.compile(r"\bre-?distribution\b[^.;]{0,80}?\bnot\s+(?:allowed|permitted)\b", re.I),
    re.compile(r"\bre-?distribution\b[^.;]{0,40}?\b(?:is\s+)?(?:prohibited|forbidden)\b", re.I),
    re.compile(r"\b(?:prohibits?|forbids?)\s+(?:the\s+)?re-?distribution\b", re.I),
    re.compile(r"\ball\s+rights\s+reserved\b", re.I),
)
# "without (prior) (written) permission" restricts serving on only in a clause that
# forbids something AND is about passing the data on: "free to use without
# permission" grants, and "commercial use not allowed without permission" is the
# non-commercial clause, which is not a reason to hold.
_WITHOUT_PERMISSION = re.compile(r"\bwithout\s+(?:the\s+)?(?:prior\s+|express\s+)*(?:written\s+)?"
                                 r"(?:permission|consent|authori[sz]ation)\b", re.I)
_RESTRICTS = re.compile(r"\b(?:no|not|never|prohibited|forbidden|may\s+only|must\s+not)\b", re.I)
_PASSING_ON = re.compile(r"distribut|sub-?licens|\bshar(?:e|ed|ing)\b|\bpublish|\bcop(?:y|ies)\b"
                         r"|web\s+services?|third\s+part", re.I)


def _restricts_redistribution(licence) -> str | None:
    """The phrase in a declared licence that forbids serving the data on, or None."""
    text = str(licence or "")
    for rx in _NO_REDISTRIBUTION:
        m = rx.search(text)
        if m:
            return " ".join(m.group(0).split())
    for clause in re.split(r"[.;]", text):
        m = _WITHOUT_PERMISSION.search(clause)
        if m and _RESTRICTS.search(clause[:m.start()]) and _PASSING_ON.search(clause):
            return " ".join(clause.split())
    return None


def _needs_a_human(kind: str, manifest: dict, prepared: dict) -> str | None:
    """Why this submission must wait for a person even when auto-approve is on, in
    words its contributor reads — or None. Everything else lands as before."""
    licence = manifest.get("license")
    if kind == "amend":
        licence = (manifest.get("fields") or {}).get("license")
    said = _restricts_redistribution(licence)
    if said:
        return (f"its licence restricts redistribution ('{said}'), and serving it to every "
                "caller is redistribution — a reviewer checks that the platform has the "
                "permission the licence asks for before it goes live")
    n = int((prepared or {}).get("emails") or 0) if kind == "document" else 0
    if n >= 2:
        return (f"its text holds {n} e-mail addresses — personal data. The document's owner "
                "must confirm they may be served to every caller (or share a copy without "
                "them) before a reviewer lets it go live")
    if kind == "method":
        from ..config import get_settings
        if get_settings().grp_method_review:
            return ("a method changes the figures every caller gets, and this deployment asks "
                    "a reviewer to check each one before it goes live")
    return None


def _auto_approval(caller: identity.Caller, kind: str, manifest: dict | None = None,
                   ident: str | None = None) -> tuple[str, str] | None:
    """Why this submission lands without a reviewer, as (label, note), or None.

    GRP_AUTO_APPROVE lands everyone's. The trusted_contributor role in the authorization
    store lands one person's or one hub's, of the kinds whose row says `lands_on_trust: True`;
    a kind whose row does not say so waits for a reviewer, so a new kind waits until someone
    decides. Weights say False (two proposals for one hazard replace each other, so a reviewer
    orders them), and a correction lands only of the holder's own record. A store that does
    not answer trusts nobody, and the log and the record `ident` say so. `_needs_a_human` holds
    either way."""
    from .. import authz
    from ..config import get_settings
    if get_settings().grp_auto_approve:
        return "GRP_AUTO_APPROVE on", "this deployment lands contributions without review"
    if not _KINDS[kind].get("lands_on_trust", False) or not authz.enabled():
        return None
    if kind == "amend" and not _corrects_own_record(caller, manifest or {}):
        return None
    try:
        trusted = authz.check(authz.user_key(caller), "trusted_contributor", authz.PLATFORM)
    except authz.AuthzUnavailable as exc:          # a model without the role answers here too
        note = f"trusted_contributor not checked, so a reviewer decides: {exc}"
        log.warning("%s (%s)", note, caller.label)
        if ident:
            store.update_contribution(ident, {"role_not_checked": note})
        return None
    if not trusted:
        return None
    return ("trusted contributor",
            "the contributor holds the trusted_contributor role, so their contributions land "
            "without review")


def _seen_by(rec: dict) -> str:
    """Who a landed contribution is live for. Weights apply to every caller, and a correction to
    whoever may see the layer it corrects. Anything else is live for every caller unless the
    authorization store is on and its own visibility is narrower than public."""
    from .. import authz
    if rec.get("kind") == "amend":
        return f"whoever may see {(rec.get('manifest') or {}).get('layer')}"
    sharing = rec.get("sharing") if isinstance(rec.get("sharing"), dict) else {}
    level = sharing.get("visibility")
    if rec.get("kind") == "weights" or not authz.enabled() or level == "public":
        return "every caller"
    return f"those who may see it (visibility {level})" if level else "those who may see it"


def _landed_how_to_test(text: str) -> str:
    """A staged preview's how_to_test without what held only while it waited for review; the
    reply's `next` says who sees it now."""
    return re.sub(r"\s*(?:[;—-]\s*only you and reviewers[^.;]*?approved[^.;]*"
                  r"|—\s*your (?:packs|risk levels)[^.]*?until a reviewer approves"
                  r"|;\s*then it is a platform feed for everyone)", "", text)


def _corrects_own_record(caller: identity.Caller, manifest: dict) -> bool:
    """Is this correction of a record the caller contributed? A reviewer may correct anyone's,
    and that one still waits for a second person."""
    layer = str(manifest.get("layer") or "").strip()
    target = _amend_target(layer) if layer else None
    return bool(target) and caller.owns(_layer_contributor(layer, target[0]))


def _public(rec: dict) -> dict:
    return {k: rec[k] for k in _PUBLIC if rec.get(k) is not None}


def _caps(caller: identity.Caller) -> tuple[list[str], str | None]:
    """Check the caps and TAKE a slot in one write transaction: (problems, slot id).

    The check used to read the ledger, then fetch for up to two minutes, then write
    the record — so concurrent submissions all passed the same check and one reply
    read "32 submissions in the last hour — the cap is 30". The slot is held while
    the submission is prepared and released once its record is written (the record
    then counts in its place) or it is declined. The store's locked transaction
    serialises the check across threads and processes; a slot a crashed worker left
    behind ages out with the hour. Under OAuth every signed-in participant is their own
    contributor (identity.py: the token subject); with OAuth off everyone on the box is one."""
    from ..config import get_settings
    cap = max(0, int(get_settings().grp_contrib_hourly_cap or 0))
    pending_cap = max(0, int(get_settings().grp_contrib_pending_cap or 0))
    now = datetime.now(timezone.utc)
    since = (now - timedelta(hours=1)).isoformat()

    def refuse(held: list[str], pending: int, recent: list[str]) -> list[str]:
        problems = []
        if pending_cap and pending + len(held) >= pending_cap:
            problems.append(f"you have {pending + len(held)} contributions awaiting review — the "
                            f"cap is {pending_cap}; wait for a decision or withdraw one")
        used = len(recent) + len(held)
        if cap and used >= cap:
            oldest = min(datetime.fromisoformat(t) for t in recent + held)
            mins = max(1, math.ceil((oldest + timedelta(hours=1) - now).total_seconds() / 60))
            shared = (f" — everyone reaching this instance without a sign-in submits as "
                      f"{caller.label!r}, so they share this budget; GRP_CONTRIB_HOURLY_CAP "
                      "raises it" if caller.source in ("local-dev", "anonymous") else "")
            problems.append(f"{used} submissions in the last hour — the cap is {cap} per "
                            f"contributor; the next slot frees in about {mins} min{shared}")
        return problems

    try:
        return store.take_slot(caller.id, since, now.isoformat(), refuse)
    except store.StoreBusy:              # the lock did not free in time; nothing was written
        return ["the contribution ledger is busy — submit again in a moment"], None


def _not_reviewer(caller: identity.Caller) -> dict:
    """Why this caller cannot review, and what would actually change that.

    The old note named the environment variable and stopped, so a reviewer read
    "needs a reviewer identity (GRP_REVIEWERS)" and had no way to act on it. UAT
    found the queue unreachable from chat entirely: with an allowlist set, the only
    identity mechanism is an HTTP header no chat client can send, and nothing said
    so. A gate nobody can reach is not a gate, it is a wall.
    """
    from .. import authz
    from ..config import get_settings
    you = {"id": caller.id, "label": caller.label, "source": caller.source}
    why = authz.outage()
    if why:
        # The store, not the person, said no: a reviewer told "you are not a reviewer" during
        # an outage goes looking for a role they already hold.
        return {"status": "declined",
                "note": (f"the authorization store did not answer ({why}); reviewing is refused "
                         f"until it does — whether {caller.label} is a reviewer cannot be "
                         "confirmed"),
                "you_are": you}
    s = get_settings()
    listed = [r.strip() for r in s.grp_reviewers if r.strip()]
    how = []
    if authz.enabled():
        how.append("on this instance a reviewer is a role held in the authorization store, and "
                   f"{caller.label!r} (identified by: {caller.source}) does not hold it; an "
                   "operator grants it with `python -m app.authz role reviewer <id>`")
    elif listed:
        how.append(f"this instance recognises {', '.join(listed)} as reviewers, and "
                   f"you are {caller.label!r} (identified by: {caller.source})")
        if not s.grp_oauth_enabled:
            how.append("OAuth is off here, so an identity comes from the "
                       "`X-GRP-Dev-Identity` request header — which a chat client "
                       "cannot set. To review from a chat client on this instance, "
                       "add your identity to GRP_REVIEWERS and restart, or set "
                       "GRP_REVIEWERS empty so the local operator reviews")
        else:
            how.append("sign in as one of those identities; the reviewer is taken "
                       "from your token subject")
    else:
        how.append("GRP_REVIEWERS is empty, so the local operator reviews — you are "
                   f"being seen as {caller.label!r} via {caller.source}, which is not "
                   "the local operator")
    return {"status": "declined",
            "note": f"{caller.label} is not a reviewer. " + ". ".join(how) + ".",
            "reviewers_configured": listed or None,
            "you_are": you}


# --------------------------------------------------------------------------- API

def _manifest_from_text(text: str) -> tuple[dict | None, str | None]:
    """A manifest pasted as YAML or JSON text — the same file a developer would put
    under conf/, submitted over the MCP instead of over a VPN. A top-level `kind`
    key may name the kind so the whole config travels as one block."""
    import yaml
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        return None, f"manifest text is not valid YAML/JSON: {exc}"
    if not isinstance(doc, dict):
        return None, "manifest text must be a mapping of provenance fields"
    return doc, None


def refusal_to_contribute(caller: identity.Caller) -> str | None:
    """Why this caller may not contribute, or None. Contributing is a role in the authorization
    store, asked here for every kind; with the store off, whoever is identified may."""
    from .. import authz
    if not authz.enabled():
        return None
    try:
        if authz.may_contribute(caller):
            return None
    except authz.AuthzUnavailable as exc:
        return f"refused: the authorization store did not answer ({exc}); nothing was submitted"
    return (f"refused: {caller.label} does not hold the contributor role on this platform, so "
            "nothing was submitted. An administrator of the server grants it: to one person "
            "(python -m app.authz role contributor <id>), or to everyone who is signed in "
            "(python -m app.authz role contributor '*')")


def submit(kind: str, manifest, caller: identity.Caller | None = None) -> dict:
    """Validate, store as pending, stage for preview. Declines name every problem."""
    caller = caller or identity.current()
    if isinstance(manifest, str):
        manifest, why = _manifest_from_text(manifest)
        if why:
            return {"status": "declined", "kind": kind, "problems": [why]}
    if isinstance(manifest, dict) and manifest.get("kind") and not kind:
        manifest = dict(manifest)
        kind = str(manifest.pop("kind"))
    elif isinstance(manifest, dict) and "kind" in manifest:
        manifest = {k: v for k, v in manifest.items() if k != "kind"}
    # Who may see it is the contributor's choice, for every kind alike: taken off the
    # manifest here (the kind validators know provenance fields only) and written to
    # the authorization store once the record has its id.
    sharing, manifest = _split_sharing(manifest)
    if manifest is None:
        if kind in _KINDS:
            return form(kind)                     # the form on demand; nothing stored
        return {"status": "declined", "kind": kind,
                "problems": ["missing manifest — a mapping of provenance fields, or the same "
                             "as YAML/JSON text with a top-level `kind`"]
                            + ([_unknown_kind(kind)] if kind else []),
                "forms": FORM_CALL}
    if kind not in _KINDS:
        return {"status": "declined", "kind": kind, "problems": [_unknown_kind(kind)]}
    spec = _KINDS[kind]
    preview = False
    if isinstance(manifest, dict) and "preview" in manifest:
        manifest = dict(manifest)
        preview = manifest.pop("preview")
        if preview not in (True, False, None):
            return {"status": "declined", "kind": kind,
                    "problems": [f"preview must be true or false — got {preview!r}"]}
        if preview and "preview" not in spec:
            able = [k for k, v in _KINDS.items() if "preview" in v]
            return {"status": "declined", "kind": kind,
                    "problems": [f"preview shows what a {' or '.join(able)} contribution would "
                                 f"land; a {kind} has no preview yet — drop preview and submit "
                                 "it (contribute_status(action='withdraw') takes it back)"],
                    "fields": spec["fields"]}
    refusal = refusal_to_contribute(caller)
    if refusal:
        return {"status": "declined", "kind": kind, "problems": [refusal]}
    # What the platform prepares by itself, no person's choice involved (contrib/prepare:
    # detect before the first attempt, auto after a decline), applied and said.
    from ..config import get_settings
    auto = prepare.Auto(kind, manifest, on=get_settings().grp_prep_auto)
    slot = None
    token = identity.bind(caller)      # a kind that checks WHO may submit sees the submitter
    try:
        while True:
            manifest = auto.manifest
            with auto.attempt() as seen:
                problems = spec["validate"](manifest)
            if problems:
                if auto.again(seen):
                    continue
                out = auto.said({"status": "declined", "kind": kind, "problems": problems,
                                 "fields": spec["fields"]})
                if auto.fall_back(out):
                    continue
                return auto.declined(out)
            if slot is None:
                caps, slot = _caps(caller)
                if caps:
                    return auto.said({"status": "declined", "kind": kind, "problems": caps})
            with auto.attempt() as seen:
                try:
                    prepared = spec["prepare"](manifest)      # fetches and checks; stores nothing
                    break
                except Declined as exc:
                    said = str(exc) if preview else " — ".join(filter(None, [str(exc), prepare.suggest({"event": "declined", "kind": kind, "manifest": manifest, "problem": str(exc)})]))
            if auto.again(seen):
                continue
            out = auto.said({"status": "declined", "kind": kind,
                             **({"preview": True} if preview else {}), "problems": [said]})
            if auto.fall_back(out):
                continue
            return auto.declined(out)
        if preview:
            return auto.said(_preview(kind, spec, manifest, prepared))
        # Known before anything is staged, so the preview's own marker can say why it
        # waits for a person (the licence, the e-mail addresses).
        hold = _needs_a_human(kind, manifest, prepared)
        rec = {"kind": kind, "status": "pending", "manifest": dict(manifest),
               "title": spec["title"](manifest),
               "contributor_id": caller.id, "contributor_label": caller.label,
               **({"held_for_review": hold} if hold else {}), **auto.record()}
        ident = store.save_contribution(rec)
        people.keep(caller.id)                        # who contributes is shown to reviewers
        store.release_slot(slot)                      # the record counts from here
        slot = None
        refused = _authz_submit(ident, caller, sharing)
        if refused:
            return {"status": "declined", "kind": kind, "contribution_id": ident, "problems": [refused]}
        rec = store.load_contribution(ident)
        try:
            preview = spec["stage"](rec, prepared)
        except Exception as exc:                      # the record stays, marked, for audit
            store.update_contribution(ident, {"status": "failed", "problems": [str(exc)]})
            return {"status": "declined", "kind": kind, "contribution_id": ident,
                    "problems": [f"staging failed: {type(exc).__name__}: {exc}"]}
    finally:
        identity.unbind(token)
        store.release_slot(slot)
    rec = store.update_contribution(ident, {"preview": preview})
    auto_approval = _auto_approval(caller, kind, rec["manifest"], ident)
    if auto_approval and hold:
        # Auto-approve lands what a machine can vouch for. A licence that forbids
        # redistribution, or personal data in a document, needs a person to say yes.
        _notify(f"New {kind} contribution HELD for review despite auto-approve "
                f"({auto_approval[0]}), from "
                f"{caller.label}: {rec['title']} (id {ident}) — {hold}")
        return auto.said({**_public(rec), "status": "staged",
                          "review": f"HELD FOR A HUMAN REVIEWER — {hold}",
                          "next": ("test it now — only you and reviewers can see it; it goes "
                                   "live when a reviewer approves it, and contribute_status "
                                   "shows the decision")})
    if auto_approval:
        # A live session: land it now, and let the record, the reply and the
        # citation all say that no human reviewed it. Landing failure leaves it
        # staged for a reviewer rather than pretending.
        try:
            from . import portolan
            landing = portolan.annotate(kind, spec["land"]({**rec, "auto_approved": True}))
        except Exception as exc:
            _notify(f"Auto-approve could not land {kind} {ident}: {exc}")
            return auto.said({**_public(rec), "status": "staged",
                              "auto_approve": f"staging succeeded but landing failed ({exc}); "
                                              "left staged for a reviewer"})
        rec = store.update_contribution(ident, {
            "status": "approved", "landing": landing, "reviewer_id": "auto-approve",
            "reviewer_label": f"auto-approve ({auto_approval[0]} — no human reviewed this)",
            "decision_note": f"auto-approved: {auto_approval[1]}",
            "preview": _landed_preview(rec.get("preview"))})
        _authz_lifecycle("approve", ident)
        _notify(f"New {kind} contribution AUTO-APPROVED ({auto_approval[0]}) for {caller.label}: "
                f"{rec['title']} (id {ident})")
        preview = dict(rec.get("preview") or {})
        if isinstance(preview.get("how_to_test"), str):
            preview["how_to_test"] = _landed_how_to_test(preview["how_to_test"])  # it has landed
        rec = {**rec, "preview": preview}
        return auto.said({**_public(rec), "status": "approved",
                          "review": f"AUTO-APPROVED — {auto_approval[1]}; the record says so",
                          "next": (f"it is live for {_seen_by(rec)} now — ask a question that "
                                   "uses it. If it is wrong, take it down: contribute_status("
                                   f"contribution_id={ident!r}, action='withdraw')")})
    rec = store.load_contribution(ident) or rec      # with the note of a role not checked, if any
    unchecked = f" ({rec['role_not_checked']})" if rec.get("role_not_checked") else ""
    _notify(f"New {kind} contribution staged by {caller.label}: "
            f"{rec['title']} (id {ident}) — awaiting review{unchecked}")
    return auto.said({**_public(rec), "status": "staged",
                      "next": ("test it now — only you and reviewers can see it; a reviewer "
                               "approves or rejects it, and contribute_status shows the "
                               "decision")})


def _preview(kind: str, spec: dict, manifest: dict, prepared: dict) -> dict:
    """preview: true — fetched, prepared and checked as a submission is (submit), and what
    WOULD land described; nothing staged, stored or recorded."""
    import os
    try:
        shown = spec["preview"](manifest, prepared)
    finally:
        tmp = (prepared or {}).get("tmp")
        for stray in (tmp, f"{tmp}.norm.tif") if tmp else ():
            try:
                os.unlink(stray)
            except OSError:
                pass
    return {"status": "preview", "kind": kind, "would_land": shown,
            "next": ("nothing was staged, stored or counted — submit the same manifest without "
                     "preview to contribute it")}


def _preview_raster(m: dict, prepared: dict) -> dict:
    """What a raster would land as: the stored file's bytes, grid and extent, and for a
    class map every legend class's cells and km² (on the ellipsoid, as every pack counts)."""
    import os
    import numpy as np
    import rasterio
    from rasterio.windows import Window
    from ..geo import stacks
    from . import rasters
    path = prepared["tmp"]
    obs = prepared.get("observed") or {}
    out = {"layer": m["layer"], "bytes": os.path.getsize(path), "stored_as": "GeoTIFF"}
    try:
        legend = rasters._norm_legend(m.get("legend")) if isinstance(m.get("legend"), dict) else {}
    except (TypeError, ValueError):
        legend = {}
    outside = obs.get("outside_values") if "outside_values" in obs else rasters.outside_values(m)
    skip = [*(outside or []), *([obs["nodata"]] if rasters._isnum(obs.get("nodata")) else [])]
    with rasterio.Env(**rasters.gdal_env()), rasterio.open(path, driver="GTiff") as src:
        b = src.bounds
        out.update({"crs": src.crs.to_string() if src.crs else None, "dtype": src.dtypes[0],
                    "nodata": rasters._num(src.nodata) if src.nodata is not None else None,
                    "cells": [src.width, src.height], "cell_size_deg": abs(src.transform.a),
                    "extent": [round(b.left, 6), round(b.bottom, 6), round(b.right, 6),
                               round(b.top, 6)]})
        if legend and rasters.namespace(m["layer"]).get("values") == "classes":
            px = {c: 0 for c in legend}
            km2 = {c: 0.0 for c in legend}
            other, out_px, out_km2 = {}, 0, 0.0
            for r in range(0, src.height, 1024):
                win = Window(0, r, src.width, min(1024, src.height - r))
                st = stacks._count_classes(src.read(1, window=win), src.window_transform(win),
                                           np.ones((win.height, win.width), dtype=bool),
                                           legend, skip)
                for c, row in st["by_class"].items():
                    px[c] += row["pixels"]
                    km2[c] += row["km2"]
                out_px += st["pixels_inside"] - st["pixels_classified"]
                out_km2 += st["km2_outside"]
                for v in st["values_not_in_legend"]:
                    other[v] = True
            out["classes"] = {legend[c]: {"code": c, "cells": px[c], "km2": round(km2[c], 3)}
                              for c in sorted(legend)}
            out["outside_the_map"] = {"cells": out_px, "km2": round(out_km2, 3),
                                      "values": sorted({rasters._num(v) for v in skip}, key=str)}
            if other:
                out["values_not_in_legend"] = sorted(other)
    for k in ("sampled_min", "sampled_max", "prepared", "hints", "granularity"):
        if obs.get(k) is not None:
            out[k] = obs[k]
    if prepared.get("fetched"):
        out["fetched"] = prepared["fetched"]
    return out


def _preview_vector(m: dict, prepared: dict) -> dict:
    """What a vector layer would land as: features, family, extent, stored bytes, and its
    km of line or km² of polygon on the ellipsoid (as every pack measures)."""
    import json
    import os
    from shapely.geometry import shape
    from ..geo import vectors
    obs = prepared["observed"]
    out = {"layer": m["layer"], "bytes": os.path.getsize(prepared["tmp"]), "stored_as": "GeoJSON",
           "features": obs["features"], "geometry": obs.get("geometry"), "extent": obs["bbox"],
           "properties": obs.get("properties") or []}
    fam = obs.get("geometry")
    if fam in ("lines", "polygons"):
        with open(prepared["tmp"], "rb") as f:
            fc = json.loads(f.read().decode("utf-8-sig"))
        total = 0.0
        for ft in fc.get("features") or []:
            g = ft.get("geometry")
            if not g or not g.get("coordinates"):
                continue
            try:
                geom = shape(g)
            except Exception:
                continue
            total += vectors.length_km(geom) if fam == "lines" else vectors.area_km2(geom)
        out["km" if fam == "lines" else "km2"] = round(total, 3)
    for k in ("without_geometry", "prepared", "fetched"):
        if obs.get(k):
            out[k] = obs[k]
    return out


def _landed_state(rec: dict) -> dict:
    """Is this APPROVED contribution actually being served?

    An approved contribution whose landing file never appeared is silently
    ignored — the read paths swallow a missing file, and nothing reconciles the
    approval ledger against what the platform serves. So a reviewer approves
    something, the ledger says approved, and no answer ever changes. Nobody could
    even ask the question: the ledger is reviewer-only and per-id status is
    owner-only, while an approved contribution is public by definition.
    """
    kind, m = rec.get("kind"), rec.get("manifest") or {}
    try:
        if kind == "document":
            from . import sources
            corpus, why = sources._corpus_for(m.get("pack") or "food-security")
            if corpus is None:
                return {"live": False, "why": why}
            landing = rec.get("landing") or {}
            doc_id = landing.get("doc_id") or rec.get("doc_id")
            if doc_id:
                # The landing record names its own corpus; a document contributed
                # to risk must be looked for in the risk library, not in whichever
                # one the manifest's pack happened to resolve to.
                name = landing.get("corpus")
                if name:
                    from ..rag.store import Corpus as _C
                    try:
                        corpus = _C(name)
                    except Exception:
                        pass
                found = corpus.find(doc_id) is not None
                return {"live": found,
                        "why": None if found else
                               f"doc_id {doc_id} is not in the {name or 'target'} library"}
            return {"live": None, "why": "no landed doc_id recorded"}
        if kind in ("table", "feed"):
            from ..mcp import registry
            ds = m.get("dataset")
            row = registry.FEEDS.get(ds)
            return {"live": bool(row), "why": None if row else
                    f"no registry row named {ds!r} — the landing file is missing or unreadable"}
        if kind == "raster":
            from ..geo import tiffs
            layer = m.get("layer")
            cat = tiffs._base()                  # served or not does not depend on who asks
            return {"live": layer in cat, "why": None if layer in cat else
                    f"no catalog row named {layer!r}"}
        if kind == "vector":
            # Served = registered AND its master file is there and reads as GeoJSON;
            # every pack clips from that file, so a row without it serves nothing.
            from ..geo import vectors
            layer = m.get("layer")
            entry = vectors.landed().get(layer)
            if not entry:
                return {"live": False, "why": f"no vector registry row named {layer!r}"}
            path = vectors.master_path(entry)
            try:
                with open(path, "rb") as f:
                    head = f.read(256).lstrip(b"\xef\xbb\xbf").lstrip()
            except OSError:
                return {"live": False, "why": f"{layer!r} is registered but its file "
                                              f"{entry.get('local_path')} is missing"}
            ok = head.startswith(b"{")
            return {"live": ok, "why": None if ok else
                    f"{layer!r} is registered but its file is not GeoJSON"}
        if kind == "weights":
            from ..geo import combine
            adj = combine.adjustment_for("hazard_" + str(m.get("hazard") or ""))
            return {"live": bool(adj), "why": None if adj else
                    "no adjusted block is in force for this hazard"}
        if kind == "amend":
            pv = rec.get("preview") or {}
            target = _amend_target(str(pv.get("layer") or ""))
            if target is None:
                return {"live": False, "why": f"no landed layer named {pv.get('layer')!r}"}
            stale = [k for k, v in (pv.get("after") or {}).items()
                     if str(target[1].get(k) or "").strip() != str(v).strip()]
            if stale:
                hist = target[1].get("amended") or []
                ids = [h.get("contribution_id") for h in hist]
                cid = rec.get("contribution_id")
                later = [h for h in hist[ids.index(cid) + 1:]] if cid in ids else []
                by = [h.get("contribution_id") for h in later
                      if set(stale) & set((h.get("replaced") or {}))]
                if by:
                    return {"live": None, "why": f"superseded by a later correction ({by[-1]})"}
            return {"live": not stale, "why": None if not stale else
                    f"the record no longer says what this correction set for {stale}"}
        if kind == "method":
            name = m.get("method")
            live = name in _methods.landed()
            return {"live": live, "why": None if live else
                    f"no method file named {name!r} is being read"}
    except Exception as exc:                                # pragma: no cover
        return {"live": None, "why": f"could not check ({type(exc).__name__}: {exc})"}
    return {"live": None, "why": f"no reconciliation for kind {kind!r}"}


def reconcile(caller: identity.Caller | None = None) -> dict:
    """Every APPROVED contribution the caller may view, and whether the platform is actually
    serving it.

    Open to anyone: "is what we approved being used?" is a question a hub lead must be able
    to ask without being a reviewer. The caller sees the contributions the authorization
    store lists for them, and no others: a restricted dataset is not enumerated here.
    """
    from ..mcp import budget
    caller = caller or identity.current()
    with budget.snapshot():                      # the store answers once, not once per row
        rows = [r for r in store.list_contributions(status="approved")
                if caller.may_view(r.get("contribution_id"))]
    live, inert, unknown = [], [], []
    for r in rows:
        st = _landed_state(r)
        # Open to anyone, so it must not enumerate people. _public carries the
        # contributor and reviewer labels — real identities on a deployment — and
        # the preview blob repeats them inside its passport.
        pub = {k: v for k, v in _public(r).items()
               if k not in ("contributor_label", "reviewer_label", "preview",
                            "contributor_id", "reviewer_id")}
        entry = {**pub, "serving": st.get("live"), "why": st.get("why")}
        (live if st.get("live") else inert if st.get("live") is False else unknown).append(entry)
    # The note counts what was checked: it said "every approved contribution is
    # being served" over a list where every vector sat under "unverifiable".
    counted = f"{len(live)} of {len(rows)} approved served"
    if inert:
        counted += f", {len(inert)} approved but NOT served"
    if unknown:
        counted += f", {len(unknown)} not checked (see each one's `why`)"
    return {"status": "ok", "approved": len(rows),
            "serving": len(live), "approved_but_inert": len(inert),
            "unverifiable": len(unknown),
            "contributions": {"serving": live, "inert": inert, "unverifiable": unknown},
            "note": (counted + (" — an approved contribution that is not being served changed "
                                "nothing: the approval succeeded and the landing did not"
                                if inert else
                                "" if unknown else " — every approved contribution is being served"))}


# What the no-argument listing may weigh, as JSON: a chat client cuts a tool result near
# 8K characters, and every contribution in full (fetched steps, previews) ran 61K-168K.
STATUS_CHARS = 6000


def _short(text, n: int) -> str | None:
    s = " ".join(str(text).split()) if text is not None else ""
    return (s if len(s) <= n else s[:n - 1].rstrip() + "…") or None


def _line(rec: dict) -> dict:
    """One contribution as the listing shows it: who it is, and one line of what was
    prepared — the full record is contribute_status(contribution_id=<id>)."""
    m = rec.get("manifest") if isinstance(rec.get("manifest"), dict) else {}
    pv = rec.get("preview") if isinstance(rec.get("preview"), dict) else {}
    notes = ((pv.get("entry") or {}).get("prepared") or (pv.get("observed") or {}).get("prepared")
             or pv.get("prepared") or [])
    auto = [f for p in rec.get("prepared_automatically") or [] for f in p.get("fields") or {}]
    out = {"contribution_id": rec.get("contribution_id"), "kind": rec.get("kind"),
           "name": m.get("layer") or m.get("dataset") or pv.get("doc_id") or m.get("hazard"),
           "title": _short(rec.get("title"), 80), "status": rec.get("status"),
           "when": rec.get("updated_at") or rec.get("created_at"),
           "prepared": (_short(notes[0], 160) if isinstance(notes, list) and notes else
                        "the platform applied " + ", ".join(dict.fromkeys(auto)) if auto else None),
           "held_for_review": _short(rec.get("held_for_review"), 120),
           "problem": _short((rec.get("problems") or [None])[0], 160)}
    return {k: v for k, v in out.items() if v is not None}


def _page(rows: list, offset: int, budget: int, line_of=None) -> tuple[list, int]:
    """(the lines of rows[offset:] that fit `budget` characters, how many are left)."""
    import json
    shown, used = [], 0
    for rec in rows[offset:]:
        line = (line_of or _line)(rec)
        n = len(json.dumps(line, default=str)) + 2
        if shown and used + n > budget:
            break
        shown.append(line)
        used += n
    return shown, max(0, len(rows) - offset - len(shown))


def status(contribution_id: str | None = None, caller: identity.Caller | None = None,
           offset: int = 0) -> dict:
    """No id: one line per contribution of the caller's, newest first, within
    STATUS_CHARS (`offset` pages on), and the submissions still preparing (reviewers:
    the pending queue too). With an id: that record in full, if the caller may see it."""
    caller = caller or identity.current()
    if contribution_id:
        rec = store.load_contribution(contribution_id)
        if rec is None:                      # a submission still working in the background
            from . import jobs
            job = jobs.lookup(contribution_id, caller)
            if job is not None:
                return job
        if rec is None or not (caller.is_reviewer or caller.owns(rec["contributor_id"])):
            return {"status": "declined", "note": f"unknown contribution {contribution_id!r}"}
        if caller.owns(rec["contributor_id"]):
            people.keep(caller.id)                # a contributor: shown to their reviewers
        return {"status": "ok", "contribution": _public(rec)}
    import json
    from . import jobs
    try:
        offset = max(0, int(offset or 0))
    except (TypeError, ValueError):
        offset = 0
    rows = [r for r in store.list_contributions(contributor_id=caller.id)
            if caller.owns(r["contributor_id"])]
    if rows:
        people.keep(caller.id)                    # a contributor: shown to their reviewers
    working = jobs.working(caller)
    budget = (STATUS_CHARS // 2 if caller.is_reviewer else STATUS_CHARS) \
        - len(json.dumps(working, default=str))
    mine, more = _page(rows, offset, max(500, budget))
    out = {"status": "ok", "you": caller.label, "reviewer": caller.is_reviewer,
           "total": len(rows), **({"preparing": working} if working else {}),
           "contributions": mine}
    whole = "contribute_status(contribution_id=<id>) gives one record in full"
    if more:
        out["more"] = more
        out["note"] = (f"{more} older contribution(s) not shown — contribute_status(offset="
                       f"{offset + len(mine)}) for the next page; {whole}")
    else:
        out["note"] = f"one line each, newest first; {whole} (its preview and every step)"
    if working:
        out["note"] += ("; `preparing`: submissions the server is still working on — ask for "
                        "each by its contribution_id, never resubmit one (an `interrupted` one, "
                        "resubmit)")
    if caller.is_reviewer:
        queue = store.list_contributions(status="pending")
        known = store.load_people(r["contributor_id"] for r in queue)
        out["pending_review"], waiting = _page(
            queue, 0, STATUS_CHARS // 2,
            lambda rec: {**_line(rec), "contributor": people.describe(rec["contributor_id"], known)})
        if waiting:
            out["pending_more"] = waiting
            out["note"] += (f"; {waiting} more pending — contribute_review(action='list') "
                            "for the queue")
    return out


def _take_down(rec: dict) -> tuple[dict | None, str | None]:
    """(what was undone, None) for an approved contribution, or (None, why not)."""
    try:
        return _KINDS[rec["kind"]]["unland"](rec), None
    except Declined as exc:
        return None, str(exc)
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def withdraw(contribution_id: str, caller: identity.Caller | None = None) -> dict:
    """The contributor takes their own contribution back: a pending one's preview is
    removed; an APPROVED one stops being served to anyone (status withdrawn)."""
    caller = caller or identity.current()
    rec = store.load_contribution(contribution_id)
    if rec is not None and not caller.owns(rec["contributor_id"]) and caller.is_reviewer:
        how = (("an approved contribution is taken down by an operator at the server's command "
                "line (python -m app.contrib.cli review reject <id> <note>), or withdrawn by its "
                "contributor") if rec["status"] == "approved" else
               ("as a reviewer, reject it with contribute_review(action='reject', contribution_id="
                f"{contribution_id!r}, note=<why, in words its contributor can act on>)"))
        return {"status": "declined",
                "note": f"contribution {contribution_id} is not yours to withdraw — {how}"}
    if rec is not None and caller.source == "anonymous":
        return {"status": "declined",
                "note": (f"contribution {contribution_id} cannot be withdrawn by an anonymous "
                         "caller — on an open deployment every caller is 'anonymous', so none "
                         "owns a contribution; sign in to withdraw your own, or ask a reviewer "
                         "to take it down")}
    if rec is None or not caller.owns(rec["contributor_id"]):
        return {"status": "declined", "note": f"unknown contribution {contribution_id!r}"}
    if rec["status"] == "approved":
        undone, why = _take_down(rec)
        if why:
            return {"status": "declined",
                    "note": f"contribution {contribution_id} could not be taken down: {why}"}
        rec = store.update_contribution(contribution_id, {
            "status": "withdrawn", "unlanded": undone,
            "decision_note": f"withdrawn after approval by its contributor ({caller.label})"})
        _authz_lifecycle("forget", contribution_id)
        _notify(f"Approved contribution WITHDRAWN by its contributor {caller.label}: "
                f"{rec['title']} (id {contribution_id})")
        return {**_public(rec), "status": "withdrawn", "unlanded": undone,
                "next": "no caller is served it from now on; resubmit with contribute_submit "
                        "once it is right — the name is free again"}
    if rec["status"] != "pending":
        return {"status": "declined",
                "note": (f"contribution {contribution_id} is {rec['status']} — only a pending or an "
                         "approved contribution can be withdrawn")}
    retired = _KINDS[rec["kind"]]["retire"](rec)
    rec = store.update_contribution(contribution_id, {"status": "withdrawn", "retired": retired})
    _authz_lifecycle("forget", contribution_id)
    return {**_public(rec), "status": "withdrawn", "retired": retired}


def review_list(caller: identity.Caller | None = None, status_filter: str = "pending") -> dict:
    caller = caller or identity.current()
    if not caller.is_reviewer:
        return _not_reviewer(caller)
    if status_filter not in (*STATUSES, "all"):
        return {"status": "declined",
                "note": f"unknown filter {status_filter!r} — one of {', '.join(STATUSES)}, all"}
    rows = store.list_contributions(status=None if status_filter == "all" else status_filter)
    who, missing = _who(rows)
    return {"status": "ok", "filter": status_filter,
            "contributions": [{**_public(r), **who[r["contributor_id"]]} for r in rows],
            **({"note": missing} if missing else {})}


def _who(rows: list[dict]) -> tuple[dict[str, dict], str | None]:
    """For the people who review these: each contributor as far as known (people.py), their
    account id and their hubs; and why the hubs are missing if the store did not answer."""
    from .. import authz
    ids = list(dict.fromkeys(r["contributor_id"] for r in rows))
    known = store.load_people(ids)
    out, missing = {}, None
    for cid in ids:
        out[cid] = {"contributor": people.describe(cid, known), "contributor_id": cid}
        if missing is not None or not authz.enabled():
            continue
        try:
            hubs = authz.hubs_of(identity.Caller(cid, cid, False, "token"))
        except authz.AuthzUnavailable as exc:
            missing = (f"the authorization store did not answer ({exc}), so the hubs of the contributors "
                       "from there on are not shown")
            continue
        if hubs:
            out[cid]["contributor_hubs"] = hubs
    return out, missing


def approve(contribution_id: str, caller: identity.Caller | None = None,
            note: str | None = None) -> dict:
    caller = caller or identity.current()
    if not caller.is_reviewer:
        return _not_reviewer(caller)
    rec = store.load_contribution(contribution_id)
    if rec is None:
        return {"status": "declined", "note": f"unknown contribution {contribution_id!r}"}
    if rec["status"] != "pending":
        return {"status": "declined",
                "note": f"contribution {contribution_id} is {rec['status']}, not pending"}
    refusal = _authz_refuses(caller, "can_review", contribution_id)
    if refusal:
        return {"status": "declined", "note": refusal}
    try:
        from . import portolan
        landing = portolan.annotate(rec["kind"], _KINDS[rec["kind"]]["land"](rec))
    except Declined as exc:
        return {"status": "declined", "note": f"landing failed: {exc}"}
    except Exception as exc:
        return {"status": "declined", "note": f"landing failed: {type(exc).__name__}: {exc}"}
    rec = store.update_contribution(contribution_id, {
        "status": "approved", "landing": landing, "reviewer_id": caller.id,
        "reviewer_label": caller.label, "decision_note": note or "approved",
        "preview": _landed_preview(rec.get("preview"))})
    _authz_lifecycle("approve", contribution_id)
    _notify(f"Contribution approved by {caller.label}: {rec['title']} (id {contribution_id})")
    return {**_public(rec), "status": "approved"}


def reject(contribution_id: str, note: str, caller: identity.Caller | None = None, *,
           take_down: bool = False) -> dict:
    """A pending contribution's preview is retired. An APPROVED one is taken down only with
    `take_down`, which the operator's command line passes: over MCP nothing that landed is
    deleted by a reviewer (its contributor withdraws it)."""
    caller = caller or identity.current()
    if not caller.is_reviewer:
        return _not_reviewer(caller)
    if not str(note or "").strip():
        return {"status": "declined", "note": "a rejection needs a note the contributor can act on"}
    rec = store.load_contribution(contribution_id)
    if rec is None:
        return {"status": "declined", "note": f"unknown contribution {contribution_id!r}"}
    if rec["status"] == "approved":
        if not take_down:
            return {"status": "declined",
                    "note": (f"contribution {contribution_id} is approved, and an approved "
                             "contribution is not taken down from here: its contributor withdraws it with "
                             "contribute_status(action='withdraw'), or an operator takes it down at "
                             "the server's command line (python -m app.contrib.cli review reject "
                             "<id> <note>)")}
        # The operator takes down what landed — under auto-approve, what no human saw.
        undone, why = _take_down(rec)
        if why:
            return {"status": "declined",
                    "note": f"contribution {contribution_id} could not be taken down: {why}"}
        rec = store.update_contribution(contribution_id, {
            "status": "rejected", "unlanded": undone, "reviewer_id": caller.id,
            "reviewer_label": caller.label,
            "decision_note": f"removed after approval: {note}"})
        _authz_lifecycle("forget", contribution_id)
        _notify(f"Approved contribution REMOVED by {caller.label}: {rec['title']} "
                f"(id {contribution_id}) — {note}")
        return {**_public(rec), "status": "rejected", "unlanded": undone}
    if rec["status"] != "pending":
        return {"status": "declined",
                "note": (f"contribution {contribution_id} is {rec['status']} — only a pending or an "
                         "approved contribution can be rejected")}
    retired = _KINDS[rec["kind"]]["retire"](rec)
    rec = store.update_contribution(contribution_id, {
        "status": "rejected", "retired": retired, "reviewer_id": caller.id,
        "reviewer_label": caller.label, "decision_note": note})
    _authz_lifecycle("forget", contribution_id)
    _notify(f"Contribution rejected by {caller.label}: {rec['title']} (id {contribution_id}) — {note}")
    return {**_public(rec), "status": "rejected", "retired": retired}


_SHARING_FIELDS = ("visibility", "share_users", "share_hubs")


def _split_sharing(manifest):
    """({visibility, share_users, share_hubs} as given, the manifest without them)."""
    if not isinstance(manifest, dict):
        return {}, manifest
    sharing = {k: manifest[k] for k in _SHARING_FIELDS if k in manifest}
    if not sharing:
        return {}, manifest
    for k in ("share_users", "share_hubs"):
        v = sharing.get(k)
        if isinstance(v, str):
            sharing[k] = [s.strip() for s in v.split(",") if s.strip()]
    return sharing, {k: v for k, v in manifest.items() if k not in _SHARING_FIELDS}


def _authz_submit(ident: str, caller, sharing: dict) -> str | None:
    """Write the new record's owner, hub, visibility and grants to the store; with the
    store off, a sharing request is declined in words (nothing enforces it here)."""
    from .. import authz
    if not authz.enabled():
        if sharing:
            store.update_contribution(ident, {"status": "failed", "problems": [
                "visibility and sharing need the authorization store (GRP_FGA_URL); "
                "this deployment serves every approved layer to every caller"]})
            return ("visibility and sharing need the authorization store (GRP_FGA_URL); "
                    "this deployment serves every approved layer to every caller")
        return None
    try:
        out = authz.on_submit(ident, caller, sharing.get("visibility"),
                              sharing.get("share_users") or (), sharing.get("share_hubs") or ())
    except ValueError as exc:
        store.update_contribution(ident, {"status": "failed", "problems": [str(exc)]})
        return str(exc)
    except authz.AuthzUnavailable as exc:
        store.update_contribution(ident, {"status": "failed", "problems": [str(exc)]})
        return f"the authorization store did not answer, nothing was staged ({exc})"
    store.update_contribution(ident, {"sharing": out})
    return None


def _authz_refuses(caller, relation: str, contribution_id: str) -> str | None:
    """With the authorization store on, the one word on whether this caller may do
    this to this dataset; the store's absence is a refusal, never a pass."""
    from .. import authz
    if not authz.enabled():
        return None
    try:
        if authz.can(caller, relation, contribution_id):
            return None
    except authz.AuthzUnavailable as exc:
        return f"refused: the authorization store did not answer ({exc})"
    if relation == "can_review":
        return (f"refused: {caller.label} may not review contribution {contribution_id} "
                "(a reviewer cannot approve their own upload)")
    return f"refused: {caller.label} may not {relation.replace('can_', '')} contribution {contribution_id}"


def _authz_lifecycle(event: str, contribution_id: str) -> None:
    """Keep the store in step with the record: approved tuples on approval, every
    tuple gone on rejection or withdrawal. A store that cannot answer is logged on the
    record, so the mismatch is visible and reconciled, never silent."""
    from .. import authz
    if not authz.enabled():
        return
    try:
        if event == "approve":
            authz.on_approve(contribution_id)
        elif event == "forget":
            authz.on_forget(contribution_id)
        elif event == "revoke":
            authz.on_revoke(contribution_id)
    except authz.AuthzUnavailable as exc:
        store.update_contribution(contribution_id, {"authz_pending": f"{event}: {exc}"})


def _hub_datasets(caller: identity.Caller, hub: str | None) -> dict:
    """Every contribution of a hub (named, else the caller's own hubs) that the caller may
    view, with its visibility: the hub admin's view of what the hub uploaded, from the ledger
    and the sharing each record carries. The store is asked twice, whatever the ledger holds."""
    from .. import authz
    try:
        hubs = [hub] if hub else authz.hubs_of(caller)
        visible = authz.visible_datasets(caller)
    except authz.AuthzUnavailable as exc:
        return {"status": "declined", "note": f"the authorization store did not answer ({exc})"}
    if not hubs:
        return {"status": "ok", "hubs": [], "contributions": [],
                "note": "you belong to no hub — name one with hub=<id>"}
    rows = []
    for rec in store.list_contributions():
        sharing = rec.get("sharing") if isinstance(rec.get("sharing"), dict) else {}
        home = sharing.get("hub")        # a name as submitted, a list once re-read from the store
        home = home if isinstance(home, list) else [home] if home else []
        if not set(home) & set(hubs) or str(rec.get("contribution_id")) not in visible:
            continue
        rows.append({"contribution_id": rec["contribution_id"], "kind": rec.get("kind"),
                     "title": rec.get("title"), "status": rec.get("status"),
                     "visibility": sharing.get("visibility"), "hub": home[0]})
    return {"status": "ok", "hubs": hubs, "contributions": rows,
            "note": "what you may view of these hubs' uploads; contribute_share(contribution_id, "
                    "action='visibility', visibility=<level>) switches one (its owner or an operator)"}


def share(contribution_id: str | None, action: str = "show", visibility: str | None = None,
          hub: str | None = None, user: str | None = None,
          caller: identity.Caller | None = None) -> dict:
    """The contributor decides who sees their dataset: its visibility level (private,
    hub, platform, public), and grants to a named user or a whole hub. Only the owner
    (or an operator) may change it; anyone who may view it may look, and 'list' is a
    hub's view of every dataset of its own the caller may view."""
    from .. import authz
    caller = caller or identity.current()
    if not authz.enabled():
        return {"status": "declined", "note": "sharing needs the authorization store (GRP_FGA_URL); "
                                               "this deployment serves every approved layer to every caller"}
    if action == "list":
        return _hub_datasets(caller, hub)
    if not contribution_id:
        return {"status": "declined", "note": f"{action} needs a contribution_id"}
    rec = store.load_contribution(contribution_id)
    if rec is None or not caller.may_view(contribution_id):
        why = authz.outage()
        if why:
            return {"status": "declined", "note": f"the authorization store did not answer ({why}); "
                                                   "sharing is refused until it does"}
        return {"status": "declined", "note": f"unknown contribution {contribution_id!r}"}
    try:
        if action == "show":
            shown = authz.sharing(contribution_id)
            if caller.is_reviewer:                # names for reviewers only, never an oracle
                ids = list(dict.fromkeys(shown["owner"] + shown["shared_users"]))
                known = store.load_people(ids)
                shown["people"] = {u: people.describe(u, known) for u in ids}
            return {"status": "ok", "sharing": shown}
        refusal = _authz_refuses(caller, "can_share", contribution_id)
        if refusal:
            return {"status": "declined", "note": refusal}
        if action == "visibility":
            out = authz.set_visibility(contribution_id, visibility or "", hub)
        elif action == "grant":
            if not (user or hub):
                return {"status": "declined", "note": "grant needs a user or a hub"}
            out = authz.grant(contribution_id, user=user, hub=hub)
        elif action == "revoke":
            if not (user or hub):
                return {"status": "declined", "note": "revoke needs a user or a hub"}
            out = authz.revoke(contribution_id, user=user, hub=hub)
        else:
            return {"status": "declined", "note": "action is one of: show, list, visibility, grant, revoke"}
    except ValueError as exc:
        return {"status": "declined", "note": str(exc)}
    except authz.AuthzUnavailable as exc:
        return {"status": "declined", "note": f"the authorization store did not answer ({exc})"}
    store.update_contribution(contribution_id, {"sharing": out})
    _notify(f"Sharing changed by {caller.label} on {rec['title']} (id {contribution_id}): {action}")
    return {"status": "ok", "sharing": out}


def _notify(text: str) -> None:
    """Mattermost incoming webhook when configured; never raises, never blocks long."""
    from ..config import get_settings
    url = get_settings().grp_mattermost_webhook.strip()
    if not url:
        return
    try:
        import requests
        requests.post(url, json={"text": text}, timeout=3)
    except Exception:
        pass


# --------------------------------------------------------------------------- tool text

def _cap_words() -> str:
    from ..config import get_settings
    cap = max(0, int(get_settings().grp_contrib_hourly_cap or 0))
    return f"{cap} submissions" if cap else ""


# What a contributor's agent did instead (measured with real Claude, 2026-10-19): told the
# person to zip and re-upload a Drive folder for three turns, reached for a shell to clip
# a zip, asked five or six questions before any call. Said in contribute_submit's
# description and in the server's instructions alike.
AS_GIVEN = ("SUBMIT THE LINK THE PERSON GAVE, AS IT IS — a Drive folder, a zip of many files "
            "or tiles, a file of any size, an API or a map service (preview: true first when "
            "unsure; it stores nothing). The platform prepares it and says what it did, or asks "
            "what only the person can answer. Never ask the contributor to zip, clip, convert, "
            "reproject, mosaic or re-upload anything, and never say a link will not work "
            "without trying it. Ask the person only for provenance the source does not state "
            "and for the choices the platform asks for.")


def describe_submit() -> str:
    """The tool's core, inside budget.TOOL_DESCRIPTION: when to use it, the gate, the hand-back
    rule, the kinds, what comes back. A kind's form is served on demand; the manifest's fields
    and what the server prepares are in describe_params()."""
    from ..config import get_settings
    auto = get_settings().grp_auto_approve
    kinds = "; ".join(f"{k} ({_KINDS[k].get('what', '')})" for k in KINDS)
    lines = ["Contribute a source or logic to the platform from this conversation — no server "
             "access, no config files; the platform's own gate validates it. Use it when the "
             "person gives you a source (a file, folder, table, API, map service or document "
             "link) or a calculation to add, or names one the platform does not serve (ask them "
             "for its link first); not for reading data (feeds_query, assemble_pack) or checking "
             "a submission (contribute_status). "
             + ("This deployment AUTO-APPROVES: a clean submission lands at once for every "
                "caller, and its record and every citation built on it say that no human "
                "reviewed it. Two things still wait for a reviewer, and the reply says which: "
                "a licence that restricts redistribution (non-commercial alone is fine) and a "
                "document holding two or more e-mail addresses."
                if auto else
                "A clean one is STAGED: stored for review and served to you (and to reviewers) "
                "on every query path under the same ranking as any other source, so you test "
                "exactly what an analyst will see; it goes live for everyone only when a "
                "reviewer approves it." + _trusted_words()),
             "",
             AS_GIVEN,
             "",
             "kind: one of " + kinds + ".",
             "manifest: that kind's provenance fields. THE FORM: " + FORM_CALL + " — {status: "
             "form, fields: {required, optional}, how}; manifest={} returns it with every missing "
             "field named. Never invent provenance — 'unvalidated' is an honest value, a guessed "
             "publisher is not.",
             "",
             ("Returns {status: approved, contribution_id, preview, landing, review, next} — "
              "live now for every caller — or "
              if auto else
              "Returns {status: staged, contribution_id, preview{doc_id,...}, next} (pending in "
              "contribute_status until a reviewer decides) or ")
             + "{status: declined, problems: [...]} naming every problem at once — fix them all "
             "and resubmit. Work that outlasts the call answers {status: preparing, "
             "contribution_id, message}: keep checking contribute_status with that id until it "
             "finishes (tell the person it is still being prepared; never resubmit). A url must "
             "answer with the FILE: a login page, a bot challenge or a page about the file is "
             "declined in words with what to do (usually: download it and share it from Google "
             "Drive, Anyone with the link). Each contributor may submit "
             + (f"{_cap_words()} per hour" if _cap_words() else "without an hourly cap")
             + ". Rules: nothing overwrites an existing source — a document already in the "
             "library is declined by its doc_id, a dataset name must be new, `amend` corrects "
             "an approved layer's record, never its file; a feed is test-queried and a raster "
             "checked against its contract before acceptance; contribute_status("
             "action='withdraw') takes one back; packs and receipts built on it stay replayable. "
             + ("Accepted, a table or feed answers feeds_query(dataset) and a raster is "
                "readable by every pack at once."
                if auto else
                "Staged, a table or feed answers feeds_query(dataset) for its owner "
                "(`staged_feeds` in platform_capabilities); a staged raster is a layer the "
                "packs read for its owner.")]
    return "\n".join(lines)


def describe_params() -> dict:
    """contribute_submit's parameters as its input schema describes them: the kind, and the
    manifest with the contributor's own fields and what the server prepares (contrib/prepare)."""
    return {"kind": "Which kind of contribution, each named in this tool's description with what "
                    "it takes. kind alone, with no manifest, returns that kind's form and stores "
                    "nothing: read it before asking the person anything.",
            "manifest": "That kind's provenance fields, as its form names them (manifest={} returns "
                        "it with every missing field named). Declared fields (title, description, "
                        "source, licence, vintage, countries) are the CONTRIBUTOR'S OWN WORDS: "
                        "missing one, ASK and stop; never compose them or submit before they "
                        "answer — 'unvalidated' is an honest value, a guessed publisher is not. "
                        + _prep_words().strip()}


def _prep_words() -> str:
    """What the server prepares and how to preview it, from contrib/prepare's registry."""
    try:
        from . import prepare
        # a kind's own field that an op of another kind owns too is that kind's own
        # preparation (a raster's clip, cut at the source; the vector clip op's)
        ops_fields = prepare.all_fields()
        by_kind = {k: sorted(set(prepare.fields(k))
                             | (prepare._own_fields(k) & ops_fields)) for k in KINDS}
        by_kind = {k: f for k, f in by_kind.items() if f}
        itself = [op.NAME for op in prepare.ops()
                  if callable(getattr(op, "detect", None)) or callable(getattr(op, "auto", None))]
    except Exception:
        by_kind, itself = {}, []
    able = [k for k in KINDS if "preview" in _KINDS[k]]
    said = ("PREPARATION is the server's: when a file is not yet in shape ("
            + "; ".join(f"{k}: {', '.join(f)}" for k, f in by_kind.items())
            + "), fill the field — ask the contributor only for a real choice (an area, a "
              "code's meaning) — and the platform does the work at ingest, recording each step; "
              "a decline this can resolve names the field and its value. "
            if by_kind else "")
    if itself:
        said += ("When nothing in it is a person's choice (" + ", ".join(itself) + ": a Drive "
                 "FOLDER link for a vector, a service's query read whole, ...), the platform "
                 "applies the field BY ITSELF and says so: prepared_automatically [{fields, why}] "
                 "and a `message`: tell the contributor what was done, in its words; the stored "
                 "manifest keeps the fields. ")
    return ("\n" + said + f"preview: true ({' and '.join(able)}) returns {{status: preview, "
            "would_land} — classes, features, extent and stored bytes — and stores nothing.")
