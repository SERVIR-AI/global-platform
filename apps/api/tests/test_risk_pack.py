"""The RISK pack end to end, offline — the second domain riding the same loop.

Uses the hermetic Testville AOI (conftest): flood severity 3 on the west half;
1 of 2 hospitals, 1 of 3 schools, 1 of 2 buildings and part of one road exposed.
Numbers the gate can check, no network, no Drive."""

import pytest
import yaml

from app import store
from app.config import get_settings
from app.gate import publish, record
from app.geo import schema, viz
from app.mcp import assemble, packs
from app.packs.risk import synthesis as risk


@pytest.fixture
def offline_aoi(monkeypatch, aoi, offline_source_rasters):
    """Route the gatherer at Testville instead of Nominatim/Overpass/Drive."""
    monkeypatch.setattr(risk.ingest, "ensure_aoi",
                        lambda place=None, geometry=None, layers=None: dict(aoi))
    monkeypatch.setattr(risk.ingest, "hazard_clip",
                        lambda a, layer: a["hazard_flood"])
    return aoi


def test_the_risk_pack_assembles_with_real_numbers(offline_aoi, log):
    p = assemble.assemble(place="Testville", hazard="flood")
    assert p["status"] == "ok", p.get("note")
    log("OUTPUT", f"pack={p['pack']} citations={len(p['citations'])}")
    assert p["pack"] == "risk"
    assert p["target"] == {"place": "Testville", "hazard": "flood"}
    assert "country" not in p                       # FS keys stay FS-only
    assert p["required_sections"][0] == "## What the numbers show"
    by_title = {c["title"]: c for c in p["citations"]}
    hosp = by_title["hospitals vs hazard_flood"]
    log("OUTPUT", hosp["text"][:90])
    assert "1 of 2 hospitals" in hosp["text"]       # the number IS in the text
    assert hosp["retrieval"] == "computed-at-pack-time"
    assert hosp["series"]["categorical"] is True
    assert sum(pt["v"] for pt in hosp["series"]["points"]) == 1
    # the hazard layer passport declares flood lineage; method is config
    assert "JRC GLOFAS" in by_title["Flood hazard (severity classes)"]["text"] \
        if "Flood hazard (severity classes)" in by_title else True
    kinds = {c["kind"] for c in p["citations"]}
    assert {"exposure", "hazard_layer", "method"} <= kinds
    # gaps are content. The risk pack HAS a corpus like every other pack; what it
    # says about it depends on whether anyone has contributed to it yet, so assert
    # the contract (the pack accounts for its library) rather than a document count
    # that any real contribution changes. This test used to fail the moment someone
    # actually contributed a risk document, which is the wrong way round.
    corpus_gap = [g for g in p["gaps"]
                  if "risk document library" in g or "risk library holds" in g]
    assert corpus_gap or any(c.get("kind") == "document" for c in p["citations"]), \
        "the pack must either cite its document library or say why it cited nothing"


def test_the_pack_carries_a_resolvable_viz(offline_aoi, log):
    p = assemble.assemble(place="Testville", hazard="flood")
    stored = store.load_pack(p["pack_id"])
    viz = stored["viz"]
    log("OUTPUT", f"viz keys: {sorted(viz)[:6]}")
    assert viz["hazard"] == "hazard_flood"
    assert viz["aoi"]["type"] == "Feature"
    assert viz["legend"] and viz["bounds"]
    assert viz["hazard_layer"]["geojson"]["features"]     # vectorized polygons
    assert "viz" not in p["stats"]                        # not duplicated in stats


def test_a_risk_level_is_spelled_alike_in_the_citation_and_on_the_map(offline_aoi, log):
    """A computed risk grid's name carries its weights tag, so the catalog has no legend for it and
    the map uses the fallback labels."""
    p = assemble.assemble(place="Testville", hazard="flood")
    drawn = store.load_pack(p["pack_id"])["viz"]
    assert drawn["layer_kind"] == "risk_level"
    on_map = [drawn["legend"][str(level)]["label"] for level in range(1, 6)]
    cited = [[point["c"] for point in c["series"]["points"]] for c in p["citations"]
             if c["kind"] == "risk_level" and c.get("series")]
    log("OUTPUT", f"map {on_map} citations {cited}")
    assert cited and all(labels == on_map for labels in cited)


def test_the_catalogs_severity_legends_use_the_same_spelling(log):
    """Each 1 to 5 severity legend in conf/tiffs.yml, without the band a class may add in brackets."""
    prefixes = tuple(n["prefix"] for n in schema.namespaces().values() if n.get("classes") == [1, 5])
    with open(get_settings().tiffs_config_path) as f:
        legends = {layer: row["legend"] for layer, row in yaml.safe_load(f).items()
                   if layer.startswith(prefixes) and row.get("legend")}
    log("OUTPUT", sorted(legends))
    assert legends
    for layer, legend in legends.items():
        assert {level: label.split(" (")[0] for level, label in legend.items()} == viz._DEFAULT_LABELS, layer


def test_the_full_risk_loop_gates_and_receipts(offline_aoi, log):
    p = assemble.assemble(place="Testville", hazard="flood")
    draft = (
        "## What the numbers show\n\n"
        "1 of 2 hospitals and 1 of 3 schools fall in flood hazard class 3 [1][2].\n\n"
        "## Method and validation\n\n"
        "Assets are sampled against the clipped hazard raster; severity classes are "
        "the provider's [6].\n\n"
        "## What's missing and how to weigh it\n\n"
        "No risk document corpus exists yet, and raster vintages are unrecorded [5].\n\n"
        "## Reading the severity scale\n\n"
        "Classes run 1 to 5; exposed assets here sit in class 3 [5].")
    out = publish.answer(p["pack_id"], draft, question="flood exposure in Testville")
    log("OUTPUT", f"passed={out.get('passed')} failures={out.get('failures')}")
    assert out["status"] == "ok" and out["passed"] is True
    assert out["target"] == {"place": "Testville", "hazard": "flood"}
    f = out["evidence_freshness"]
    # Risk can now carry live feeds (any feed bound to the pack), so the old
    # "nothing live in risk" invariant is gone. What must hold is that the pack's
    # own computed evidence is there and is attributed as computed.
    assert len(f["computed_sources"]) >= 9
    # 4 exposure + 4 risk-level + the vulnerability-layer passport + hazard layer, and a
    # reading of each layer the recipe weighs; the count alone no longer proves the risk level
    risk_level = {c["n"] for c in p["citations"] if c["kind"] == "risk_level"}
    assert risk_level and risk_level <= set(f["computed_sources"])
    assert out["insight"]["series"]                      # categorical series flow
    assert out["insight"]["pack"] == "risk"


def test_unknown_hazard_declines_with_the_menu(offline_aoi, log):
    p = assemble.assemble(place="Testville", hazard="volcano")
    log("OUTPUT", p.get("note", "")[:90])
    assert p["status"] == "declined"
    assert "available" in p["note"] and "flood" in p["note"]


def test_a_clip_straddling_the_raster_extent_is_georeferenced_correctly(tif_writer, tmp_path, log):
    """CRITICAL, from adversarial review: read() crops the array to the raster's
    extent but window_transform described the uncropped request, shifting the
    whole clip by the out-of-extent margin — every exposure lookup then sampled
    the wrong pixel, silently."""
    import json as _json
    import numpy as np
    import rasterio
    from app.geo import ingest

    # raster spans lon 100.0-100.1; AOI requests from 99.95 (straddles the west edge)
    data = np.arange(100, dtype="int16").reshape(10, 10) % 5 + 1
    src = tif_writer(data, bounds=(100.0, 13.0, 100.1, 13.1), name="src_x.tif")
    adir = tmp_path / "aoi"; adir.mkdir(exist_ok=True)
    admin = adir / "admin.geojson"
    admin.write_text(_json.dumps({"type": "FeatureCollection", "features": [{
        "type": "Feature", "properties": {},
        "geometry": {"type": "Polygon", "coordinates": [[
            [99.95, 13.02], [100.05, 13.02], [100.05, 13.08],
            [99.95, 13.08], [99.95, 13.02]]]}}]}))
    aoi = {"admin": str(admin), "name": "edge-case"}

    import app.geo.ingest as ing
    orig = ing.source_raster
    ing.source_raster = lambda layer: src
    try:
        clip = ingest.hazard_clip(aoi, "hazard_x")
    finally:
        ing.source_raster = orig
    with rasterio.open(clip) as c:
        left = c.transform.c
        log("OUTPUT", f"clip left edge lon = {left}")
        # the clip must START at the raster's true edge, not the requested 99.95-ish
        assert left >= 100.0 - 1e-9, "clip georeferenced into the void west of the raster"


def test_fully_outside_the_raster_declines_rather_than_tracebacks(tif_writer, tmp_path, log):
    import json as _json
    import numpy as np
    from app.geo import ingest
    data = np.ones((4, 4), dtype="int16")
    src = tif_writer(data, bounds=(100.0, 13.0, 100.1, 13.1), name="src_y.tif")
    adir = tmp_path / "aoi"; adir.mkdir(exist_ok=True)
    admin = adir / "admin.geojson"
    admin.write_text(_json.dumps({"type": "FeatureCollection", "features": [{
        "type": "Feature", "properties": {},
        "geometry": {"type": "Polygon", "coordinates": [[
            [36.7, -1.4], [36.9, -1.4], [36.9, -1.2], [36.7, -1.2], [36.7, -1.4]]]}}]}))
    aoi = {"admin": str(admin), "name": "Nairobi-ish"}
    import app.geo.ingest as ing
    orig = ing.source_raster
    ing.source_raster = lambda layer: src
    try:
        import pytest as _pytest
        with _pytest.raises(ValueError, match="outside"):
            ingest.hazard_clip(aoi, "hazard_y")
    finally:
        ing.source_raster = orig
    log("CHECK", "outside-coverage raises ValueError -> governed decline upstream")


def test_a_risk_receipt_carries_the_map_as_an_openable_link(offline_aoi, monkeypatch, log):
    """A panel is small and a hazard map is the thing people want full size. The
    receipt hands back the embed address itself, not only the tool to call for it."""
    monkeypatch.setenv("GRP_PUBLIC_BASE", "https://example.org")
    p = assemble.assemble(place="Testville", hazard="flood")
    r = record.record(pack_id=p["pack_id"], question="flood in Testville")
    log("OUTPUT", f"{r.get('map_url')}")
    assert r["map_url"] == f"https://example.org/?embed=hazard_map&receipt_id={r['receipt_id']}"
    assert r["render_with"]["map"]["url"] == r["map_url"]
    assert r["public_resolver"].startswith("https://example.org/api/resolve/receipt/")
