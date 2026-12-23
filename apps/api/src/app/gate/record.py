"""The record bone: mint a replayable receipt tying question + pack + verdict into
one resolvable id, and resolve it back. Completes rule 3 (replayable). The receipt
is claim-scoped (rule 6): it attests traceability to the pack, NOT the truth of the
underlying sources. Thin over app.store.
"""

from __future__ import annotations

from datetime import datetime, timezone

from ..feeds import feeds
from ..mcp import budget, loop
from .. import store
from ..ui import ui


def _abs(path: str) -> str:
    """Platform-absolute, from the same config the resolver uses."""
    if not path or path.startswith(("http://", "https://")):
        return path
    return ui.tokens()["product"]["resolver"]["base"].rstrip("/") + path


GATE_NOTES = ("numbers_derived", "warnings", "numbers_attributed_elsewhere",
              "numbers_index_scale_unverified")


def gate_notes(checks: dict | None) -> dict:
    """What the gate let through and why (a verify reply or a report's checks): every
    figure's voucher and every warning, carried on the reply and the receipt."""
    checks = checks or {}
    return {k: checks.get(k) or ({} if k == "numbers_derived" else []) for k in GATE_NOTES}


# What became of a contribution an answer waited for (store.waited_for), said after its id.
_BECAME = {"waiting": "is awaiting review", "approved": "is approved{level}",
           "taken down": "was approved{level}, then taken down",
           "withdrawn": "was withdrawn before approval", "rejected": "was rejected in review",
           "failed": "was never staged for review"}


def _below_public(row: dict) -> bool:
    """Does the contribution's own record hold a sharing level that leaves some readers out?"""
    from .. import authz
    return authz.enabled() and row["level"] not in (None, "public")


def _became(row: dict) -> str:
    """One contribution an answer waited for, as it stands at this read."""
    if not row["contribution_id"]:
        return "a waiting contribution left no id, so its review cannot be read"
    level = f" at the {row['level']} level" if _below_public(row) else ""
    return (f"contribution {row['contribution_id']} "
            + _BECAME.get(row["state"], "is not on record").format(level=level))


def _preview_note(record: dict) -> str:
    """A preview's note at this read: who can open it, and what became of each contribution
    its pack waited for, with the numbers of the sources that rest on it."""
    from .. import authz
    waited = store.waited_for(record)
    said = "; ".join(f"{_became(row)} (source{'s' if len(row['citations']) > 1 else ''} "
                     f"{', '.join(str(n) for n in row['citations'])})"
                     for row in waited) or "its waiting contribution left no id"
    if store.open_to_everyone(record):
        return f"Open to everyone — it was a preview until what it waited for was approved: {said}."
    states = {row["state"] if row["contribution_id"] else None for row in waited} or {None}
    if states - {"waiting", "approved", "taken down"}:
        return ("PREVIEW that will not open — it stays replayable for its asker and for reviewers "
                f"only: {said}. Ask again for an answer on reviewed evidence.")
    if "waiting" in states:
        return f"{store.PREVIEW_NOTE}: {said}."
    # The authorization store has forgotten what was taken down: its record's level decides.
    gone = [row for row in waited if row["state"] == "taken down" and row["level"] != "public"]
    if gone and authz.enabled():
        return ("PREVIEW — back with its asker and reviewers only, because what was taken down "
                + ("was not public" if all(row["level"] for row in gone) else
                   "holds no sharing level on its record") + f": {said}.")
    return ("PREVIEW — nothing it waited for is still in review, yet it is not open to everyone: "
            f"{said}. Beyond its asker and reviewers it opens for a signed-in reader who may view "
            "each of them"
            + ("; the authorization store did not answer at this read, so nobody else is admitted "
               "until it does." if authz.outage() else "."))


def _review_now(rows: list[dict], stored):
    """A waiting source's review line at this read: as stored while everything it rests on
    still waits, else what became of each contribution."""
    from ..contrib import staging
    if all(row["state"] == "waiting" or not row["contribution_id"] for row in rows):
        return stored
    return (f"{staging.PREVIEW} when this answer was written; since then: "
            + "; ".join(_became(row) for row in rows))


def _waited_by_source(record: dict) -> dict:
    """{source number: what became of each contribution that source was waiting for}."""
    by_source: dict = {}
    for row in store.waited_for(record):
        for n in row["citations"]:
            by_source.setdefault(n, []).append(row)
    return by_source


def _reviews_now(rows: list, by_source: dict, line: str) -> list:
    """`rows` (a receipt's sources, an insight's layers) with the review of each one that was
    waiting as it stands at this read. A row that repeats its stored review words in its
    `validation` (a method's result does) says the same thing there."""
    from ..contrib import staging
    out = []
    for r in rows:
        if r.get("n") not in by_source:
            out.append(r)
            continue
        said, checked = _review_now(by_source[r["n"]], r.get(line)), str(r.get("validation") or "")
        out.append({
            **r, line: said,
            **({"validation": checked[:checked.index(staging.PREVIEW)] + said}
               if said != r.get(line) and staging.PREVIEW in checked else {}),
            **({"staged": any(w["state"] == "waiting" for w in by_source[r["n"]])} if "staged" in r else {})})
    return out


def preview_now(record: dict) -> dict:
    """What a preview (a pack, report or receipt marked `staged_by`) says about itself at this
    read, over what was stored with it: its note, and for a receipt the review line of each
    source that was waiting. {} for a record that never was a preview."""
    if not record.get("staged_by"):
        return {}
    out = {"staged_note": _preview_note(record)}
    if isinstance(record.get("sources"), list):
        out["sources"] = _reviews_now(record["sources"], _waited_by_source(record), "review_status")
    return out


def _offered(pack: dict) -> tuple:
    """The receipt components the pack's row says its evidence fits (`components`, data)."""
    from ..mcp import packs
    return tuple(packs.pack_row(pack).get("components") or ())


def _verdict(pack: dict, rid: str) -> dict:
    """What shows THIS receipt's verdict, from the theme and the pack row: the strip once it
    embeds; else a receipt-bound embed the pack offers; else the resolver link, UNVERIFIED."""
    comps = (ui.tokens().get("components") or {})
    if (comps.get("groundedness_strip") or {}).get("embeddable"):
        return {"tool": "ui_embed", "component": "groundedness_strip", "receipt_id": rid}
    for c in _offered(pack):
        spec = comps.get(c) or {}
        if spec.get("embeddable") and spec.get("trust_class") == "receipt_bound" and \
                (spec.get("binds") or "receipt_id") == "receipt_id":
            return {"tool": "ui_embed", "component": c, "receipt_id": rid,
                    "note": f"groundedness_strip is not embeddable yet; {c} shows the gate"}
    return {"url": _resolver_url(rid),
            "note": ("groundedness_strip is not embeddable yet: state the verdict UNVERIFIED "
                     "and link this resolver, which re-resolves it live")}


# What a preview's reply holds where the resolver link and the embeds would be.
_NOT_WHILE_A_PREVIEW = ("this receipt is a PREVIEW: its resolver link and its embeds read the "
                        "public routes, which do not serve a preview, so none is offered until "
                        "it is open to everyone (staged_note says who can open it and why)")


def _render_with(pack: dict, rid: str, public: bool = True) -> dict:
    """Which platform components display THIS receipt — dispatched on the pack.
    Review: the hardcoded FS block pointed risk receipts at the provenance graph
    (food-security furniture lanes) and never mentioned the map recorded on the
    pack precisely to be its replay visual. Not `public` (a preview that is not open
    to everyone): nothing here points at the resolver or an embed."""
    out = {
        "verdict": _verdict(pack, rid) if public else {"note": _NOT_WHILE_A_PREVIEW},
        "sources": {"tool": "ui_component", "component": "source_card",
                    "note": "one card per numbered source; copy-owned recipe"},
        "note": ("Do not hand-roll a chart, graph or map for this. Call ui_catalog "
                 "to see every component, then ui_embed for anything showing a "
                 "verdict and ui_component for anything you own outright."),
    }
    if public and pack.get("viz") is not None:
        out["map"] = {"tool": "ui_embed", "component": "hazard_map",
                      "receipt_id": rid,
                      # The address itself, not just the tool to call for it. A panel
                      # rendering this result cannot run a tool round-trip before it
                      # can offer the map, and a user who wants the map full size
                      # needs something to click.
                      "url": _embed_url("hazard_map", rid),
                      "note": "the recorded AOI, assets and hazard layer for this receipt"}
    if pack.get("vectors"):
        out["vectors"] = {"where": "the pack's `vectors` block (also insight.vectors from "
                                   "publish_answer): one record per contributed layer measured "
                                   "inside the area — total, by group, largest named; the "
                                   "numbers are in the matching citation [n]",
                          "note": "render as a table per layer; the receipt's replay recomputes "
                                  "each features hash (vectors_verified)"}
    if pack.get("layers"):
        out["layers"] = {"where": "the pack's `layers` block (also insight.layers from "
                                  "publish_answer)",
                         "layers": sorted(pack["layers"]),
                         "note": "one grid per layer, clipped to the pack's area, with its "
                                 "unit, source, vintage, validation and no-data; draw it with "
                                 "the declared range or legend, never an invented scale"}
    if public and "provenance_graph" in _offered(pack):
        out["provenance"] = {"tool": "ui_embed", "component": "provenance_graph",
                             "receipt_id": rid}
    elif public:
        out["provenance_note"] = ("provenance_graph is not offered for this pack: its pack row "
                                  "lists no such component (its lanes fit other evidence)")
    return out


def replay_view(receipt: dict) -> dict:
    """How to SHOW a receipt that is being re-resolved rather than minted.

    The map address and the render instructions are derived from the pack, so
    they were only ever returned at mint time and vanished on every later read —
    a receipt someone shared came back without its map, which is the opposite of
    a platform whose promise is that a verdict re-resolves. Deriving them here
    keeps them live rather than freezing them into the stored row.
    """
    rid = receipt.get("receipt_id")
    pack_id = receipt.get("pack_id")
    if not (rid and pack_id):
        return {}
    pack = store.load_pack(pack_id)
    if pack is None:
        return {"replay_note": ("the evidence pack behind this receipt is no longer "
                                "stored, so the map and evidence views cannot be rebuilt")}
    # A preview holds no link that reads the public routes until it is open to everyone.
    public = store.open_to_everyone(receipt)
    view = {"render_with": _render_with(pack, rid, public),
            **({"public_resolver": _resolver_url(rid)} if public else {}), **preview_now(receipt)}
    report = store.load_report(receipt["report_id"]) if receipt.get("report_id") else None
    if report is not None:
        view.update(gate_notes(report.get("checks")))
    if public and pack.get("viz") is not None:
        view["map_url"] = _embed_url("hazard_map", rid)
    if pack.get("layers"):
        # Recompute each layer's fingerprint from the stored pack alone: the values a
        # receipt names are checkable, not only recorded.
        from ..geo import layer_values
        view["layers_verified"] = {
            name: (rec.get("values_sha256") == layer_values.values_sha256(
                name, rec, rec.get("area_sha256")))
            for name, rec in pack["layers"].items()}
    if pack.get("vectors"):
        # Re-measure each contributed layer inside the stored boundary: a changed or
        # removed layer shows up here, in words, rather than passing as verified.
        from ..mcp import vectors as _vectors_step
        verified = _vectors_step.verify(pack)
        if verified:
            view["vectors_verified"] = verified
    return view


def insight(receipt: dict) -> dict | None:
    """The published insight (brief, series, map, layers, ...), recomputed from the stored
    pack and the report's draft; None for a receipt minted without a report."""
    report = store.load_report(receipt["report_id"]) if receipt.get("report_id") else None
    if report is None or not receipt.get("pack_id"):
        return None
    from . import publish
    ins = publish._insight(receipt["pack_id"], report.get("draft") or "")
    if receipt.get("staged_by"):         # a layer that was waiting says what became of it
        by_source = _waited_by_source(receipt)
        ins.update({k: _reviews_now(ins[k], by_source, "review") for k in ("layers", "vectors") if k in ins})
    return ins


@budget.snapshot()                              # one look: the receipt, its pack and its report
def section(receipt_id: str, name: str) -> dict:
    """One section of a receipt, whole — what a shaped reply points at: a stored key, a part
    of the published insight, or a replay-view key (computed last: it re-measures layers).
    An unknown id or section declines with the list."""
    r = store.load_receipt(receipt_id)
    if r is None:
        return {"status": "declined", "note": f"no receipt with id {receipt_id!r}"}
    r = {**r, **preview_now(r)}
    if name in r:
        return {name: r[name]}
    ins = insight(r)
    if ins is not None and (name == "insight" or name in ins):
        return {name: ins if name == "insight" else ins[name]}
    view = replay_view(r)
    if name in view:
        return {name: view[name]}
    return {"status": "declined", "section": name,
            "note": "unknown section — one of: " + ", ".join(
                sorted(set(r) | set(view) | ({"insight", *ins} if ins is not None else set())))}


def _embed_url(component: str, rid: str) -> str | None:
    """The platform's own embed address for a component and receipt, from the theme
    (so GRP_PUBLIC_BASE governs it, exactly as it governs the resolver)."""
    try:
        from ..ui import ui
        base = ui.tokens()["product"]["embed_base"]
        return base["url"] + base["path"].format(component=component, receipt_id=rid)
    except Exception:
        return None


def _default_question(pack: dict) -> str:
    t = pack.get("target") or {}
    if t:
        return " ".join(str(v) for v in t.values()
                        if v not in (None, "") and not isinstance(v, (list, dict)))
    return f"{pack.get('crop')} in {pack.get('country')}"


def _resolver_url(receipt_id: str) -> str:
    """Absolute so trust chrome resolves against the PLATFORM, never the consuming
    app's own origin. Config-driven: conf/ui_theme.json product.resolver."""
    r = ui.tokens()["product"]["resolver"]
    return r["base"] + r["receipt"].format(receipt_id=receipt_id)


_PULLED = ("conditions", "feed", "index")   # citation kinds fetched at pack time


def _retrieval(c: dict) -> str:
    """How this evidence came to exist — load-bearing for what a receipt attests.
    pulled-at-pack-time: a live value; re-running returns a different number.
    computed-at-pack-time: deterministic from named inputs; re-runnable.
    archived-document: bytes re-readable forever.  config: platform configuration.
    Stamped ON the citation at assembly since 2026-08-27; the kind-tuple fallback
    covers packs minted before that."""
    r = c.get("retrieval")
    if r:
        return r
    return "pulled-at-pack-time" if c.get("kind") in _PULLED else "archived-document"


def _is_pulled(c: dict) -> bool:
    return _retrieval(c) == "pulled-at-pack-time"


def _staged_review(c: dict) -> str:
    """A staged source's review in the gate's own words (UNREVIEWED PREVIEW — …): the
    citation's, else the marker rebuilt for each contribution it was waiting for."""
    from ..contrib import staging
    said = str(c.get("review_status") or "")
    return said if said.startswith(staging.PREVIEW) else "; ".join(
        staging.cited_review({"staged_by": c["staged_by"], "contribution_id": cid})
        for cid in staging.waited_for(c))


def _sources(pack: dict) -> list[dict]:
    """The full passport per source. Previously this kept 5 fields and dropped
    pub_date, url, the literal query and staleness — so a receipt resting on a
    cache-served index was indistinguishable from one resting on fresh data.
    Rule 7 makes the receipt the artifact that outlives everything; it cannot be
    the lossiest one."""
    out = []
    for c in pack.get("citations", []):
        entry = {"n": c.get("n"), "source": c.get("source"), "title": c.get("title"),
                 "validation": c.get("validation"),
                 "retrieval": _retrieval(c),
                 "archived_copy": c.get("archived_copy"),
                 # ABSOLUTE too. The relative form resolves against whatever origin
                 # is rendering — which for an MCP App iframe or a consumer's page is
                 # not us, so the archived copy 404s exactly where it matters most.
                 **({"archived_url": _abs(c["archived_copy"])}
                    if c.get("archived_copy") else {}),
                 "pub_date": c.get("pub_date"), "url": c.get("url"),
                 "temporal": c.get("temporal"), "score": c.get("score"),
                 "residency": c.get("residency"), "authority": c.get("authority"),
                 "usage_notes": c.get("usage_notes"),
                 # a layer-values source names its layer and fingerprints the values
                 # the pack returned, so they can be checked against this receipt
                 "layer": c.get("layer"), "values_sha256": c.get("values_sha256"),
                 # what ingest did to the file, and where a clip was cut from (url, box,
                 # member, sha256) — so the stored file can be cut again and compared
                 "prepared": c.get("prepared") or None, "fetched": c.get("fetched") or None,
                 # an auto-approved or otherwise annotated source says so in the receipt,
                 # not only a staged one — review is off by default for now
                 **({"review_status": c["review_status"]}
                    if c.get("review_status") and not c.get("staged_by") else {}),
                 # how this evidence was obtained, and whether it can be re-read
                 "query_receipt": c.get("query"),
                 # WHICH source is unreviewed. The receipt carried `staged_by` at the
                 # top level and then projected every source identically, so a reader
                 # could tell that SOMETHING in the answer was unreviewed and not
                 # which thing. That is the question a reviewer actually asks.
                 **({"staged_by": c["staged_by"],
                     "contribution_id": c.get("contribution_id"),
                     **({"contribution_ids": c["contribution_ids"]}
                        if c.get("contribution_ids") else {}),
                     "review_status": _staged_review(c)}
                    if c.get("staged_by") else {})}
        stale = c.get("stale_data")
        if stale:
            # Carried either way: cadence/retrieved_at are real provenance. But only a
            # genuine fallback earns the caveat — see feeds.is_stale for why presence
            # is not the signal.
            entry["stale_data"] = stale
            if feeds.is_stale(stale):
                entry["caveat"] = ("served from last-good cache, not a live read — this "
                                   "value may pre-date the question")
        out.append({k: v for k, v in entry.items() if v is not None})
    return out


def _freshness(pack: dict) -> dict:
    """Pulled / computed / archived, per source — with as_of for anything not
    re-readable. A receipt that cannot age its own evidence is prose."""
    pulled, computed, archived, stale, as_of = [], [], [], [], {}
    for c in pack.get("citations", []):
        n, r = c.get("n"), _retrieval(c)
        if r == "pulled-at-pack-time":
            pulled.append(n)
            if c.get("pub_date"):
                as_of[str(n)] = c["pub_date"]
            if feeds.is_stale(c.get("stale_data")):
                stale.append(n)
        elif r == "computed-at-pack-time":
            computed.append(n)
        else:
            archived.append(n)
    out = {"pulled_sources": pulled, "archived_sources": archived,
           "stale_sources": stale, "as_of": as_of,
           "note": ("Pulled sources were read at pack time and are a SNAPSHOT: "
                    "re-running the same query later can legitimately return "
                    "different values, so this receipt is not reproducible from "
                    "the upstream — only from the stored pack.")}
    if computed:
        out["computed_sources"] = computed
        out["note"] += (" Computed sources are deterministic from the named "
                        "inputs and method — re-runnable, not re-readable.")
    return out


def _claim_scope(pack: dict) -> str:
    """Scope wording that tells the truth about HOW the evidence was obtained."""
    base = ("verified = the draft was checked against this evidence pack at mint time "
            "for STRUCTURE AND CITATION MECHANICS: required sections present, every "
            "paragraph carrying a citation, every [n] resolving to a real pack item, "
            "and load-bearing figures matched to the evidence; NOT verified = that a "
            "cited source actually SUPPORTS the claim attached to it — the gate does "
            "not read for agreement, so a claim that contradicts its own citation can "
            "still pass; NOT verified = the truth of the underlying sources")
    if any(_is_pulled(c) for c in pack.get("citations", [])):
        base += ("; live-feed values are a snapshot taken at pack time and are attested "
                 "as WHAT THE FEED SAID THEN, not as current")
    return base


def _access_decisions(pack: dict) -> dict:
    """The authorization store's answer per cited contribution, for the publishing
    caller, with the store and model ids (absent when the store is off)."""
    from .. import authz
    if not authz.enabled():
        return {}
    ids = [c.get("contribution_id") for c in pack.get("citations", []) if c.get("contribution_id")]
    # a citation names its layer; the layer's row names its contribution
    try:
        from ..geo import tiffs
        rows = tiffs._base()
        for c in pack.get("citations", []):
            name = c.get("layer") if isinstance(c, dict) else None
            cid = (rows.get(str(name)) or {}).get("contribution_id") if name else None
            if cid:
                ids.append(str(cid))
        for name in (pack.get("target") or {}).get("layers") or []:
            cid = (rows.get(str(name)) or {}).get("contribution_id")
            if cid:
                ids.append(str(cid))
        stats = pack.get("stats") or {}
        for key in ("hazard", "risk_layer", "displayed_layer", "drawn_layer"):
            val = stats.get(key)
            name = val.get("layer") if isinstance(val, dict) else val
            cid = (rows.get(str(name)) or {}).get("contribution_id") if name else None
            if cid:
                ids.append(str(cid))
    except Exception:
        pass
    if not ids:
        return {}
    from ..contrib import identity
    try:
        return {"access_decisions": authz.decisions(identity.current(), ids)}
    except authz.AuthzUnavailable as exc:
        return {"access_decisions": [{"error": f"the authorization store did not answer: {exc}"}]}


@budget.snapshot()                              # one look: the receipt, its pack and its report
def record(pack_id: str | None = None, report_id: str | None = None,
           receipt_id: str | None = None, question: str | None = None,
           with_insight: bool = False) -> dict:
    """Resolve mode (receipt_id given) returns the stored receipt — with the recomputed
    insight when asked, so a spilled part comes back with no side effect. Mint mode
    (pack_id given) ties the pack + groundedness report into a receipt and
    persists it. A receipt minted without a report_id records an ungated pack
    (passed=null)."""
    if receipt_id:
        r = store.load_receipt(receipt_id)
        if r is None:
            return {"status": "declined", "note": f"no receipt with id {receipt_id!r}"}
        ins = insight(r) if with_insight else None
        return {"status": "ok", **r, **replay_view(r), **_not_served(r),
                **({"insight": ins} if ins else {})}

    pack = store.load_pack(pack_id) if pack_id else None
    if pack is None:
        return {"status": "declined",
                "note": "to mint a receipt pass a valid pack_id (from assemble_pack)"}
    report = store.load_report(report_id) if report_id else None
    receipt = {
        "question": question or _default_question(pack),
        "pack": pack.get("pack"), "target": pack.get("target"),
        **({"country": pack.get("country"), "crop": pack.get("crop")}
           if pack.get("country") or pack.get("crop") else {}),
        "pack_id": pack_id, "report_id": report_id,
        "passed": (report or {}).get("passed"),
        "evidence_tier": (report or {}).get("evidence_tier", "platform-registered"),
        # the fingerprint of the exact text that passed — hash a circulating copy
        # and compare to prove it IS the verified one (full text lives in the report)
        "draft_sha256": (report or {}).get("draft_sha256"),
        "verified_text": "full text stored in the linked report_id",
        "sources": _sources(pack),
        "evidence_freshness": _freshness(pack),
        "queries": pack.get("queries"), "gaps": pack.get("gaps"),
        **(gate_notes(report.get("checks")) if report else {}),
        "claim_scope": _claim_scope(pack),
        # What the authorization store said about each cited contribution for the
        # caller who published, with the store and model ids: the receipt can be
        # replayed as "this model, this question, this answer" later, even after a
        # grant changes. Absent when the store is off.
        **_access_decisions(pack),
        "minted_at": datetime.now(timezone.utc).isoformat(),
        **({"staged_by": pack["staged_by"], "staged_note": pack.get("staged_note")}
           if pack.get("staged_by") else {}),
    }
    rid = store.save_receipt(receipt)
    # A preview says so and holds no link that reads the public routes, under any key,
    # until it is open to everyone: the resolver and the embeds do not serve it.
    public = store.open_to_everyone(receipt)
    shown = _render_with(pack, rid, public)
    return {"status": "ok", "receipt_id": rid,
            "answer_status": loop.RECEIPT_NEEDS_SHOWING if public else loop.PREVIEW_NEEDS_SAYING,
            "next_step": loop.after_record(rid, shown["verdict"], preview=not public),
            "resolve_with": "record_receipt(receipt_id=...)",
            # The HTTP resolver a browser can reach. Consumers MUST point trust chrome
            # here: a verdict a consuming app serves about itself attests nothing.
            # Still a declared gap: this is a local/deployed platform URL, not yet a
            # public link that survives copy-paste outside the network.
            **({"public_resolver": _resolver_url(rid)} if public else {}),
            # The map as a link anyone can open in a browser tab, when the pack
            # recorded one. Same live-resolving surface as the embed, full size.
            **({"map_url": _embed_url("hazard_map", rid)}
               if public and (pack or {}).get("viz") is not None else {}),
            # HOW TO SHOW THIS, using the platform's own UI capability rather than
            # a visualisation the caller invents. `provenance_graph` is
            # receipt_bound and delivered as an EMBED, so it re-resolves its state
            # here at view time — which is the only way a verdict can be displayed
            # without being frozen into the page (rule 5).
            "render_with": shown,
            **_not_served(receipt),
            **receipt, **preview_now(receipt)}


def _not_served(receipt: dict) -> dict:
    """A receipt's gap list carries the one not-served line (G13); never stored with it."""
    gaps = receipt.get("gaps")
    return {"not_served": loop.not_served(gaps)} if gaps else {}
