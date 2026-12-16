"""The assemble bone: a deterministic, citable evidence pack with a pack_id — the
seam where the consumer's own LLM takes over (flow B). Structured target in (no
LLM in the tool path); dispatches on the PACKS registry so a second domain arrives
as a row, not an import; persists the pack so verify/record resolve it by id.
Declared gaps are content, not omissions.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone

from .. import authz
from ..llm import MissingAPIKey
from ..rag.store import CorpusError
from . import context, layers as layers_step, loop, methods_step, packs, vectors as vectors_step
from .. import store

log = logging.getLogger(__name__)

# Persisted with the pack for the embed and the replay, never returned to the model.
NOT_RETURNED = ("viz", "layers_area", "vectors_area")


def shared_gaps(gaps: list) -> list:
    """The gaps every pack declares after its gather, through this one seam, whatever the
    pack: a published catalog (GRP_CATALOG_URL) that could not be read, and an
    authorization store that did not answer while the catalog and the layers were read.
    The readers below the pack fail closed by hiding every contributed layer, so without
    this line the pack would look complete, minus evidence nobody was told about."""
    try:
        from ..geo import stac_catalog
        gaps.extend(line for line in stac_catalog.gap_lines() if line not in gaps)
    except Exception as exc:                 # the gap line itself never breaks a pack
        gaps.append(f"published catalog status unknown ({type(exc).__name__}: {exc})")
    why = authz.outage()
    if why:
        gaps.append(f"authorization store did not answer ({why}): contributed layers are hidden "
                    "from this pack until it does")


def declined(note: str, coverage: bool = True, **extra) -> dict:
    """Every decline at this seam: its note, then one line (G13). A coverage decline names the
    kinds its note names and asks for the source; a caller's error or an outage
    (`coverage=False`), or a note naming no kind, says it is no coverage gap."""
    return {"status": "declined", "note": note, **extra,
            "not_served": loop.not_served(note, gap=False) if coverage else loop.NOT_A_GAP}


def assemble(country: str | None = None, crop: str | None = None,
             focus: str | None = None, pack: str | None = None,
             place: str | None = None, hazard: str | None = None,
             min_severity: int | None = None,
             override: list[dict] | None = None,
             override_country: str | None = None,
             override_crop: str | None = None,
             geometry: dict | list | None = None,
             map_layer: str | None = None,
             year: int | str | None = None, year_to: int | str | None = None,
             classes: list[str] | None = None,
             stack: str | None = None,
             layers: list[str] | None = None,
             vectors: list[str] | None = None,
             within: str | None = None) -> dict:
    """Gather one pack's evidence into a numbered, gap-declaring pack; mint and
    persist a pack_id. Back-compat: bare (country, crop) calls stay food-security,
    and FS packs keep top-level country/crop keys — Desktop configs and the embed
    resolver read them."""
    if override is not None and not context._valid_override(override):
        return declined("override must be a list of {season, planting:[m,m], harvest:[m,m]}",
                        coverage=False)
    params = {"country": (country or "").strip(), "crop": (crop or "").strip(),
              "place": (place or "").strip(), "hazard": (hazard or "").strip(),
              "min_severity": min_severity,
              "year": str(year).strip() if year not in (None, "") else "",
              "year_to": str(year_to).strip() if year_to not in (None, "") else "",
              "classes": list(classes) if classes else [],
              "stack": (stack or "").strip()}
    pack_id_name = packs.infer(pack, **params)
    if pack_id_name is None or pack_id_name not in packs.PACKS:
        return declined(f"unknown pack {pack_id_name or pack!r} — available: "
                        + ", ".join(packs.available())
                        + ". Name one, or pass its target params: "
                        + "; ".join(f"{pid}: {', '.join(sp['target_keys'])}"
                                    for pid, sp in sorted(packs.PACKS.items())),
                        coverage=False, available_packs=packs.available())
    spec = packs.PACKS[pack_id_name]
    # a pack row may let a call param stand in for a required key (its `satisfied_by`):
    # a geometry for a place, a vector or layer measure for a map year
    target, why = packs.build_target(pack_id_name, {**params, "geometry": geometry,
                                                    "vectors": vectors, "layers": layers})
    if target is None:
        return declined(why, coverage=False, available_packs=packs.available())
    # Layer names are checked before the gather — an unknown name is a decline, said
    # with the registered list, never a slow pack with a silent hole in it.
    bad_layers = layers_step.check(layers)
    if bad_layers:
        return declined(bad_layers)
    bad_vectors = vectors_step.check(vectors)
    if bad_vectors:
        return declined(bad_vectors)
    within_how = None
    if within:
        # Any pack with an area: the area becomes the part of it inside a contributed
        # polygon layer — mangrove inside protected areas, exposure inside a watershed.
        if not any(k in spec["target_keys"] for k in ("place",)):
            return declined(f"within needs a pack that analyses an area; {pack_id_name} has none",
                            coverage=False)
        from ..geo import ingest as _ingest
        from shapely.geometry import mapping as _mapping
        try:
            if geometry is not None:
                base = _ingest._to_polygon(geometry)
                base_label = place or "the area you supplied"
            else:
                if not place:
                    return declined("within needs a place or a geometry to restrict", coverage=False)
                _km2, base_label, base, _how = _ingest._boundary(place, 250_000.0)
            restricted, label, within_how = vectors_step.restrict_within(str(within).strip(), base, base_label)
        except ValueError as exc:
            return declined(str(exc))
        geometry = _mapping(restricted)
        place = label
        target = {**target, "place": label, "within": str(within).strip()}
    focus = (focus or spec["default_focus"](target)).strip()
    trace: list[str] = []
    extras = {"override": override, "override_country": override_country,
              "override_crop": override_crop, "min_severity": min_severity}
    if geometry is not None:
        extras["geometry"] = geometry   # the caller's own boundary; see gather_risk_evidence
    if within_how:
        extras["within_how"] = within_how
    if map_layer:
        extras["map_layer"] = map_layer  # which counted point layer the map should draw
    # what the seam will measure after the gather: a gatherer with no map of the area
    # can still hand back the area itself for these (land-cover outside every stack)
    extras["vectors"], extras["layers"] = vectors, layers
    t_gather = time.perf_counter()
    try:
        citations, gaps, stats = spec["gather"](target, focus, trace, extras)
    except MissingAPIKey as exc:
        return declined(f"embedding key missing: {exc}", coverage=False)
    except ImportError as exc:
        # A contributed pack may import a module that has moved; a built-in one is missing a
        # dependency on this server, an error. A failed `from x import y` ends its message with
        # the file's path on this server: that goes to the log, not into the reply.
        log.log(logging.WARNING if pack_id_name in packs.EXT_PACKS else logging.ERROR,
                "pack %s cannot import a module", pack_id_name, exc_info=True)
        return declined(f"pack {pack_id_name!r} cannot run: {str(exc).split(' (')[0]}. If the module "
                        "moved, the runbook (section E) has its new path; if not, it has to be "
                        "installed on the server.", coverage=False)
    except ValueError as exc:
        # A gatherer refusing its target (unknown hazard, bad month...) is a
        # GOVERNED decline, not a transport error — rule 2, at the dispatch seam
        # so it holds for every pack.
        return declined(str(exc))
    except (OSError, RuntimeError) as exc:
        # Upstream infrastructure failing mid-gather (geocoder down, mirrors
        # exhausted, raster unreadable) must also decline with the cause. OSError
        # covers requests' connection errors and rasterio's IO errors alike.
        return declined(f"evidence gathering failed: {type(exc).__name__}: {exc}. "
                        "This is an upstream/infrastructure failure, not a coverage "
                        "gap — retrying later may succeed.", coverage=False)
    except CorpusError as exc:
        return declined(str(exc), coverage=False)
    # Contributed vector layers measured inside the area this pack used, then the
    # values of registered raster layers over it — the same two steps for every pack;
    # each numbers its citations after the last, before the gaps. The vector step
    # reads the gatherer's `_area`; the layer step pops it.
    vector_block, vector_area = vectors_step.attach(spec, target, stats, citations, gaps,
                                                    vectors, extras)
    # Contributed methods: logic contributed like data, computed here for every pack
    # over the same area (before the layer step pops it) and cited like evidence.
    method_block = methods_step.attach(pack_id_name, target, stats, citations, gaps,
                                       trace, extras)
    layer_block, layer_area = layers_step.attach(spec, target, stats, citations, gaps,
                                                 layers, extras)
    shared_gaps(gaps)
    if layers is not None:
        target = {**target, "layers": [n for n in dict.fromkeys(
            str(x).strip() for x in layers) if n]}
    if vectors is not None:
        target = {**target, "vectors": [n for n in dict.fromkeys(
            str(x).strip() for x in vectors) if n]}
    gaps_cit = packs.gaps_citation(citations, gaps)
    citations = [*citations, gaps_cit]
    pack_body = {"pack": pack_id_name, "target": target, "focus": focus,
                 # FS keeps its historic top-level keys; other packs carry only
                 # `target` (the embed resolver reads pack.country/crop for FS)
                 **({"country": target.get("country"), "crop": target.get("crop")}
                    if pack_id_name == "food-security" else {}),
                 "citations": citations, "gaps": gaps,
                 "queries": stats.get("queries"),
                 # the sections verify_groundedness will require come from the
                 # PACK ROW — the contract is pack data, not imported code
                 "required_sections": list(spec["sections"]()),
                 "stats": {k: v for k, v in stats.items() if k != "queries"},
                 "trace": trace,
                 # execution provenance for the loop trace publish_answer surfaces
                 "exec": {"assembled_at": datetime.now(timezone.utc).isoformat(),
                          "gather_ms": round((time.perf_counter() - t_gather) * 1000, 1)}}
    if layer_block:
        # Values per layer, beside the citations that state them. Kept out of
        # `stats`: the gate scans stats for numbers (see mcp/layers.py).
        pack_body["layers"] = layer_block
        pack_body["layers_area"] = layer_area      # persisted with the pack, not returned
    if vector_block:
        pack_body["vectors"] = vector_block        # measures per layer, beside their citations
        pack_body["vectors_area"] = vector_area    # persisted with the pack, not returned
    if method_block:
        pack_body["methods"] = method_block        # results per contributed method, beside their citations
    if stats.get("viz") is not None:                # a pack may carry embed data
        pack_body["viz"] = stats["viz"]
        pack_body["stats"].pop("viz", None)
    if any(c.get("staged_by") for c in citations):
        # A pack resting on a staged contribution is that contributor's PREVIEW:
        # it, and every report and receipt minted from it, stay visible only to
        # them and to reviewers (app/store gates the loads; identity.py decides).
        from ..contrib import identity
        pack_body["staged_by"] = identity.current().id
        pack_body["staged_note"] = ("PREVIEW — this pack cites a staged contribution "
                                    "awaiting review; it is visible only to its "
                                    "contributor and to reviewers and is not a platform "
                                    "answer until the contribution is approved")
    pack_id = store.save_pack(pack_body)
    # The viz payload is PERSISTED for the embed resolver, never returned inline:
    # 850 KB of hazard polygons in a tool result is 850 KB in the consumer LLM's
    # context, paying tokens to carry pixels it cannot see (adversarial review).
    response = {k: v for k, v in pack_body.items() if k not in NOT_RETURNED}
    if "viz" in pack_body:
        response["viz_recorded"] = ("map payload recorded with the pack — rendered "
                                    "by the hazard_map embed for this receipt")
    return {"status": "ok", "pack_id": pack_id,
            "answer_status": loop.PACK_IS_NOT_AN_ANSWER,
            "next_step": loop.after_assemble(pack_id, pack_body["required_sections"],
                                             gaps_citation_n=gaps_cit["n"]),
            # pack-level contributor guidance, read at the moment of use
            **({"usage_notes": packs.text(spec, "usage_notes")}
               if packs.text(spec, "usage_notes") else {}),
            # Seen live: a model averaged a pack's rows itself. One contextual line; the
            # rule in full is in the instructions and the tool's description.
            "no_arithmetic": loop.NO_ARITHMETIC,
            # G13: the declared gaps say what is missing; this says what to do about it.
            "not_served": loop.not_served(gaps),
            **response,
            "your_next_output": loop.YOUR_NEXT_OUTPUT.format(pack_id=pack_id)}
