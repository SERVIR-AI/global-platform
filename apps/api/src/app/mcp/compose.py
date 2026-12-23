"""The compositions bone: run a pre-wired pack composition end-to-end for consumers
with NO LLM of their own (dashboards, cron, automated bulletins).

Unlike the assemble -> YOUR-LLM -> verify loop, this runs the PLATFORM's LLM
server-side — the metered composite path. It persists pack + report + receipt so
the no-LLM path is replayable too (rule 3). Compositions are registry rows, so new
ones add zero tools.
"""

from __future__ import annotations

import hashlib

from ..packs.food_security import synthesis
from ..gate import record
from ..llm import MissingAPIKey
from ..rag.store import CorpusError
from . import assemble, context, loop, registry
from .. import store


def _run_foodsecurity_brief(question, override, override_country, override_crop,
                            provider, model) -> dict:
    """Runner for `foodsecurity.brief`. Runners return a synthesize-shaped dict:
    {declined, brief, citations, parsed, evidence, gaps, grounded, provider, model,
    trace} — compose.run does the persistence generically."""
    return synthesis.synthesize(question, provider=provider, model=model,
                                calendar=override,
                                calendar_target=(override_country, override_crop))


def _run_risk_brief(question, override, override_country, override_crop,
                    provider, model) -> dict:
    """Runner for `risk.brief`. The calendar override params are food-security
    concepts and are ignored here — a risk target has no crop calendar."""
    from ..packs.risk import synthesis as risk_synthesis
    return risk_synthesis.synthesize(question, provider=provider, model=model)


# name -> runner. A composition needs BOTH a metadata entry (registry.COMPOSITIONS,
# for capabilities) and a runner here; a metadata entry without one is declined as
# not-implemented rather than silently running someone else's pipeline.
def _run_landcover_brief(question, override, override_country, override_crop,
                         provider, model) -> dict:
    """Runner for `landcover.brief`; the calendar params are food-security concepts
    and are ignored here."""
    from ..packs.land_cover import synthesis as lc_synthesis
    return lc_synthesis.synthesize(question, provider=provider, model=model)


_RUNNERS = {"foodsecurity.brief": _run_foodsecurity_brief,
            "risk.brief": _run_risk_brief,
            "landcover.brief": _run_landcover_brief}


def run(composition: str = "foodsecurity.brief", question: str = "",
        override: list[dict] | None = None, override_country: str | None = None,
        override_crop: str | None = None, provider: str | None = None,
        model: str | None = None) -> dict:
    """Run a composition by id. Returns the governed brief plus the ids that make
    it replayable (pack/report/receipt)."""
    # every decline at the seam assemble_pack uses: a caller's error or an outage says it is no
    # coverage gap; the runner's own decline names what is not served
    spec = registry.COMPOSITIONS.get(composition)
    if spec is None:
        return assemble.declined(f"unknown composition {composition!r}", coverage=False,
                                 available=sorted(registry.COMPOSITIONS))
    runner = _RUNNERS.get(composition)
    if runner is None:
        return assemble.declined(f"composition {composition!r} is registered but has no runner "
                                 "(not implemented)", coverage=False)
    if not (question or "").strip():
        return assemble.declined("question is required", coverage=False)
    if override is not None and not context._valid_override(override):
        return assemble.declined("override must be a list of {season, planting:[m,m], "
                                 "harvest:[m,m]}", coverage=False)
    try:
        out = runner(question, override, override_country, override_crop, provider, model)
    except MissingAPIKey as exc:
        return assemble.declined(f"LLM key missing: {exc}", coverage=False)
    except CorpusError as exc:
        return assemble.declined(str(exc), coverage=False)

    citations = out.get("citations") or []
    if out.get("declined"):
        return assemble.declined(out.get("decline_reason"), citations=citations,
                                 grounded=out.get("grounded"), trace=out.get("trace"))

    parsed, stats = out.get("parsed") or {}, out.get("evidence") or {}
    brief = out.get("brief") or ""
    # The output contract comes from the RUNNER (each domain owns its sections);
    # the FS constant is only the fallback for the historic FS runner shape.
    sections = out.get("required_sections") or list(synthesis.SECTIONS)
    viz = stats.pop("viz", None) if isinstance(stats, dict) else None
    from . import layers as _layers, vectors as _vectors
    area, _ = _layers.strip_reserved(stats)       # an area's coordinates must not ride stats
    # The area is evidence too: a layer still awaiting review that it was cut from is named
    # by a citation here, as assemble names it.
    citations = [*citations, *_vectors.cut_from_citations(
        (area or {}).get("cut_from"), (area or {}).get("name"), citations)]
    pack_id = store.save_pack({
        "country": parsed.get("country"), "crop": parsed.get("crop"),
        "focus": parsed.get("focus"), "citations": citations,
        "gaps": out.get("gaps") or [], "queries": stats.get("queries"),
        "required_sections": sections, "stats": stats,
        "trace": out.get("trace"), "composition": composition,
        **({"pack": out["pack"]} if out.get("pack") else {}),
        **({"target": out["target"]} if out.get("target") else {}),
        **({"viz": viz} if viz is not None else {})})
    grounded = out.get("grounded") or {}
    digest = hashlib.sha256(brief.encode("utf-8")).hexdigest()
    report_id = store.save_report({
        "pack_id": pack_id, "passed": grounded.get("passed"),
        "evidence_tier": "platform-registered", "checks": grounded,
        "draft": brief, "draft_sha256": digest, "draft_excerpt": brief[:280],
        "usage": out.get("usage")})
    rec = record.record(pack_id=pack_id, report_id=report_id, question=question)

    return {"status": "ok", "composition": composition, "brief": brief,
            "citations": citations, "gaps": out.get("gaps") or [],
            **({"not_served": loop.not_served(out["gaps"])} if out.get("gaps") else {}),
            "grounded": grounded, "pack_id": pack_id, "report_id": report_id,
            "receipt_id": rec.get("receipt_id"), "draft_sha256": digest,
            # parity with /chat: the step trace and token usage must not be lost
            "trace": out.get("trace"), "usage": out.get("usage"),
            "provider": out.get("provider"), "model": out.get("model"),
            "note": "this composition ran the PLATFORM's LLM server-side (metered); "
                    "the assemble -> your-LLM -> verify loop uses YOUR model instead"}
