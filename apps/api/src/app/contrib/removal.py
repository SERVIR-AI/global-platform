"""Removal — the other half of every contribution path.

Removal stops FUTURE use; it never rewrites history. Packs and receipts minted
while a source was live are stored snapshots and stay replayable; document raw
archives are kept for exactly that reason. Every removal says what it did and
what it deliberately left."""

from __future__ import annotations

from pathlib import Path

import yaml

from . import catalog_io

_HISTORY = ("existing packs and receipts are stored snapshots and remain "
            "replayable — removal stops future use, it does not rewrite history")


def remove_doc(pack_id: str, doc_id: str) -> dict:
    from ..mcp import packs
    from ..rag.store import Corpus
    if pack_id not in packs.PACKS:
        return {"status": "declined",
                "failures": [f"unknown pack {pack_id!r} — available: "
                             + ", ".join(packs.available())]}
    name = packs.PACKS[pack_id].get("corpus")
    if not name:
        return {"status": "declined",
                "failures": [f"pack {pack_id!r} has no corpus"]}
    out = Corpus(name).remove(doc_id)
    if not out["found"]:
        return {"status": "declined",
                "failures": [f"no document {doc_id!r} in the {name} corpus"]}
    return {"status": "removed", **out, "note": _HISTORY}


@catalog_io.serialised
def remove_feed(dataset: str, force: bool = False) -> dict:
    """Remove a CONTRIBUTED feed row (and, for landed tables, the archived copy
    moves aside rather than vanishing). Rows the contribution gate did not write
    — shipped feeds, hand-dropped files — refuse unless `force`: a shipped feed
    is a code change, and deleting one from the command line once took the
    platform's own SOI feed with it."""
    from ..config import get_settings
    yml = Path(get_settings().feeds_conf_dir) / f"{dataset}.yml"
    if not yml.is_file():
        return {"status": "declined",
                "failures": [f"no declarative row {yml.name} — built-in feeds are "
                             "code and are removed by a code change"]}
    spec = yaml.safe_load(yml.read_text()) or {}
    if not spec.get("contributed") and not force:
        return {"status": "declined",
                "failures": [f"{yml.name} was not landed by the contribution gate (no "
                             "'contributed: true' marker) — it is a shipped or hand-dropped "
                             "feed. Remove a shipped feed as a code change; if you dropped "
                             "the file yourself, pass --force"]}
    removed = {"feed_row": str(yml)}
    # Resolved the same way the feed reader resolves it: the spec records a path
    # relative to the cache dir, and older specs hold an absolute one.
    from ..feeds.feeds import _landed_table
    recorded = (spec.get("fetch") or {}).get("path")
    landed = _landed_table(recorded) if recorded else None
    if landed and landed.is_file():                    # a landed table's copy
        retired = landed.with_suffix(".retired")
        landed.rename(retired)
        removed["archived_copy"] = f"moved aside to {retired.name} (kept for replay)"
    yml.unlink()
    return {"status": "removed", **removed,
            "note": _HISTORY + "; restart the server to stop serving it"}


@catalog_io.serialised
def remove_raster(layer: str) -> dict:
    """Remove a CONTRIBUTED raster: catalog row + declared contract. The file
    moves aside, kept for replay of receipts minted against it. Built-in layers
    (not marked contributed) are refused."""
    from ..config import get_settings
    settings = get_settings()
    cat_path = Path(settings.tiffs_contrib_path)
    cat = (yaml.safe_load(cat_path.read_text()) or {}) if cat_path.exists() else {}
    if layer not in cat:
        from ..geo import tiffs
        if layer in tiffs.catalog():
            return {"status": "declined",
                    "failures": [f"{layer!r} is a built-in layer, not a contribution "
                                 "— removing it is a code/catalog decision, not a "
                                 "CLI one"]}
        return {"status": "declined", "failures": [f"no catalog row {layer!r}"]}
    row = cat[layer] or {}
    if row.get("kind") == "stack":
        # A contributed STACK: every year row goes with it, each file moved aside.
        years = [str(row["layer_pattern"]).format(year=int(y)) for y in row.get("years") or []]
        removed = [remove_raster(y) for y in years if y in cat]
        cat = (yaml.safe_load(cat_path.read_text()) or {}) if cat_path.exists() else {}
        cat.pop(layer, None)
        header = ("# Contributed raster rows — machine-owned; written by the\n"
                  "# contribution gate. Hand-edit conf/tiffs.yml, never this.\n")
        catalog_io.write_text(cat_path, header + yaml.safe_dump(cat, sort_keys=False, allow_unicode=True))
        return {"status": "removed", "layer": layer, "stack": True,
                "years_removed": [r.get("layer") for r in removed], "note": _HISTORY}
    del cat[layer]
    stack_note = None
    sid = row.get("stack")
    if sid and isinstance(cat.get(sid), dict) and cat[sid].get("kind") == "stack":
        # The year leaves its series; a series with no years left leaves the catalog,
        # or every reader would find a stack whose files never open.
        st = cat[sid]
        st["years"] = [int(y) for y in st.get("years") or [] if int(y) != int(row.get("year", -1))]
        if st["years"]:
            stack_note = f"year {row.get('year')} dropped from stack {sid}; years left: {st['years']}"
        else:
            del cat[sid]
            stack_note = f"stack {sid} had no other year and was removed with it"
    header = ("# Contributed raster rows — machine-owned; written by the\n"
              "# contribution gate. Hand-edit conf/tiffs.yml, never this.\n")
    catalog_io.write_text(cat_path, header + yaml.safe_dump(cat, sort_keys=False, allow_unicode=True))
    sch_path = Path(settings.raster_schema_contrib_path)
    sch = (yaml.safe_load(sch_path.read_text()) or {}) if sch_path.exists() else {}
    (sch.get("layers") or {}).pop(layer, None)
    catalog_io.write_text(sch_path, "# Contributed raster contracts — machine-owned.\n"
                          + yaml.safe_dump(sch, sort_keys=False, allow_unicode=True))
    out = {"catalog_row": "removed", "declared_contract": "removed"}
    from .staging import _purge_clips
    out["clips_purged"] = _purge_clips(layer)   # never serve an old clip under a reused name
    from ..geo import tiffs
    tif = Path(settings.tiffs_dir) / tiffs.file_name(layer)
    if tif.is_file():
        retired = tif.with_suffix(".tif.retired")
        tif.rename(retired)
        out["file"] = f"moved aside to {retired.name} (kept for replay)"
    if stack_note:
        out["stack"] = stack_note
    return {"status": "removed", "layer": layer, **out, "note": _HISTORY}


def remove_pack(pack_id: str) -> dict:
    """Point at the file — a contributed pack IS its module, found through the loader's record
    (its file may be named apart from its id); built-ins refuse."""
    from ..mcp import packs
    from ..packs import packs_ext
    mod = Path(packs_ext.__path__[0]) / f"{packs.EXT_PACKS.get(pack_id, pack_id.replace('-', '_'))}.py"
    if mod.is_file():
        mod.unlink()
        return {"status": "removed", "module": str(mod),
                "note": _HISTORY + "; restart the server to deregister it"}
    if pack_id in packs.PACKS and pack_id not in packs.EXT_PACKS:
        return {"status": "declined",
                "failures": [f"{pack_id!r} is a built-in pack (no packs_ext module) "
                             "— removing it is a code change"]}
    return {"status": "declined", "failures": [f"no contributed pack {pack_id!r}"]}
