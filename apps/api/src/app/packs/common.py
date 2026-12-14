"""What the domain packs share: the numbered evidence a pack's model reads, the Sources lines under
its brief, its reply when it ships none, and whether a source it cites is a time series."""

from __future__ import annotations

from ..rag.store import source_block


def numbered_evidence(citations):
    """The numbered evidence block: documents via the source_block seam (E3),
    the conditions feed in the same shape."""
    def _text(c):
        t = (f"[temporal={c['temporal']}] {c['text']}"
             if c.get("temporal") else c["text"])
        # contributor guidance rides WITH the evidence, where the drafter reads it
        if c.get("usage_notes"):
            t = f"[contributor guidance: {c['usage_notes']}] {t}"
        return t
    doc_like = [{"metadata": {k: c.get(k) for k in
                              ("source", "title", "pub_date", "validation", "url")},
                 "text": _text(c)}
                for c in citations]
    return source_block(doc_like)


def sources_list(citations):
    """The citations as the brief's Sources lines: who, title, date, link, archived copy, query."""
    lines = []
    for c in citations:
        bits = [str(c.get("source") or "unknown source")]
        bits += [str(c[k]) for k in ("title", "pub_date") if c.get(k)]
        if c.get("validation"):
            bits.append(f"validation: {c['validation']}")
        line = f"[{c['n']}] " + " — ".join(bits)
        if c.get("url"):
            line += f"\n    source: {c['url']}"
        if c.get("archived_copy"):
            line += f"\n    archived: {c['archived_copy']}"
        if c.get("query"):
            line += f"\n    query: {c['query']}"
        lines.append(line)
    return "\n".join(lines)


def declined_brief(reason, *, trace, usage, citations=None, check=None, stats=None):
    """A composition's reply when it ships no brief, in the shape of one that does."""
    return {"declined": True, "brief": None, "decline_reason": reason,
            "citations": citations or [], "evidence": stats or {},
            "grounded": check, "trace": trace, "usage": usage}


def is_time_series(spec: dict, records: list) -> tuple[bool, str | None]:
    """Does this source have a latest reading, or is it a lookup table?

    Three ways a row can be timestamped, and all three count: the NOAA series
    adapter is a time series by construction (one row per year-month); a feed can
    declare an `as_of_field`; or the records can simply carry year/month columns.
    Testing only for a declared field mislabelled the SOI and Nino 1+2 indices —
    real monthly series — as lookup tables, which is the same wrong-shape error in
    the opposite direction.
    """
    if spec.get("adapter") == "generic_table":
        return True, None
    af = ((spec.get("fetch") or {}).get("as_of_field") or spec.get("as_of_field"))
    if af and any(r.get(af) is not None for r in records):
        return True, af
    keys = set().union(*(set(r) for r in records)) if records else set()
    if {"year"} & keys or {"date"} & keys or {"month"} & keys and {"year"} & keys:
        return True, None
    return False, None
