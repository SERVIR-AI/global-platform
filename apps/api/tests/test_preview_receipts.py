"""An answer whose pack holds a contribution awaiting review is a preview. These tests are
about what such a pack names: every contribution it was waiting for when it was built.

The contributions are submitted through the gate in each test.
"""
import json

import numpy as np
import pytest
from shapely.geometry import box, mapping

from app import store
from app.contrib import fetch_policy, identity, staging
from app.gate import record
from app.geo import vectors as vector_registry
from app.mcp import assemble, compose, methods_step, packs
from app.packs.risk import synthesis as risk

from test_compose import _FakeClient, _FakeResp, _FakeToolCall, _wire
from test_contrib_methods import BOX, UNITS_CSV, _threshold, env as methods_env  # noqa: F401
from test_layer_values import POLY, _tif, world  # noqa: F401  (fixture reuse)

OWNER = identity.Caller("user_owner", "user_owner", False, "bound")        # contributes
REVIEWER = identity.Caller("user_rev", "user_rev", True, "bound")          # asks, and decides
ASK = {"country": "Kenya", "crop": "maize", "place": "Toyville", "hazard": "toyflood"}
# Every registered pack that analyses an area: its target names a place.
AREA_PACKS = sorted(pid for pid, row in packs.PACKS.items() if "place" in row["target_keys"])
VISIBLE_VECTORS = vector_registry.visible          # the toy world empties the vector registry


def _as(caller, fn):
    tok = identity.bind(caller)
    try:
        return fn()
    finally:
        identity.unbind(tok)


class Hub:
    """Submits through the contribution gate as OWNER; every upload is new to the platform."""

    def __init__(self, folder, monkeypatch):
        self.folder, self.monkeypatch = folder, monkeypatch
        monkeypatch.setattr(fetch_policy, "check_url", lambda url: [])

    def _submit(self, kind, manifest, fetched=None):
        if fetched is not None:
            self.monkeypatch.setattr(fetch_policy, "fetch", lambda url, max_bytes=None: fetched)
        out = _as(OWNER, lambda: staging.submit(kind, manifest, OWNER))
        assert out["status"] == "staged", out
        return out["contribution_id"]

    def layer(self, name, value=2, **sharing):
        """A 1 to 5 class layer over the toy area."""
        src = _tif(self.folder / f"{name}.tif", np.full((20, 20), value), "uint8")
        return self._submit("raster", {
            "layer": name, "url": f"https://example.org/{name}.tif", "title": f"Layer {name}",
            "description": "a class layer, 1 to 5", "source": "a hub", "license": "CC0-1.0",
            "vintage": "2026-09", "legend": {1: "Very Low", 3: "Moderate", 5: "Very High"},
            "declared": {"dtype": "uint8", "valid_min": 0, "valid_max": 5}, **sharing},
            (src.read_bytes(), src.name))

    def map_year(self, year, value):
        """One year of a land cover stack that is contributed year by year: `value` everywhere."""
        cells = np.full((20, 20), value)
        cells[0, :] = 15
        src = _tif(self.folder / f"landcover_hub_{year}.tif", cells, "uint8", nodata=15)
        return self._submit("raster", {
            "layer": f"landcover_hub_{year}", "stack": "landcover_hub", "year": year,
            "url": f"https://example.org/landcover-{year}.tif", "title": f"Hub land cover {year}",
            "stack_title": "Hub land cover", "description": "a yearly class map", "source": "a hub",
            "license": "CC0-1.0", "vintage": "2026-09", "authority": "a hub",
            "legend": {1: "Water", 2: "Trees", 3: "Crops"}, "outside_values": [15],
            "declared": {"dtype": "uint8", "valid_min": 0, "valid_max": 3, "nodata": 15}},
            (src.read_bytes(), src.name))

    def _vector(self, name, features, **sharing):
        self.monkeypatch.setattr(vector_registry, "visible", VISIBLE_VECTORS)
        self.monkeypatch.setattr(staging, "_STAGED_VECTORS_LOADED", True)
        return self._submit("vector", {
            "layer": name, "url": f"https://example.org/{name}.geojson", "title": f"Layer {name}",
            "description": "named features", "source": "a hub", "license": "CC0-1.0",
            "vintage": "2026-09", "name_field": "NAME", **sharing},
            (json.dumps({"type": "FeatureCollection", "features": features}).encode(), f"{name}.geojson"))

    def points(self, name, **sharing):
        """A point layer with four sites inside the toy polygon, which the risk pack counts."""
        return self._vector(name, [
            {"type": "Feature", "properties": {"NAME": f"Site {i}"},
             "geometry": {"type": "Point", "coordinates": [103.006 + i * 0.002, 13.010]}} for i in range(4)],
            **sharing)

    def zones(self, name, area="Zone West"):
        """A polygon layer with one named area: the west half of the toy polygon."""
        return self._vector(name, [{"type": "Feature", "properties": {"NAME": area},
                                    "geometry": mapping(box(103.004, 13.004, 103.010, 13.016))}])

    def weights(self, layers):
        """A recipe for the toy hazard over `layers`."""
        return self._submit("weights", {
            "hazard": "toyflood", "weights": {name: round(1 / len(layers), 4) for name in layers},
            "rationale": "the hub's own layers replace the toy one"})

    def table(self, name, pack="food-security", csv=None, columns=None, **sharing):
        """A small table bound to `pack`, with no country or box: it speaks everywhere."""
        return self._submit("table", {
            "dataset": name, "title": f"Table {name}", "description": "A synthetic table.",
            "source": "a hub", "validation": "unvalidated", "license": "CC0-1.0", "vintage": "2026",
            "cadence": "irregular", "units": "mixed", "pack": pack,
            "columns": columns or {"month": "Month", "stage_m": "Stage_m"},
            "csv_text": csv or "Month,Stage_m\n2026-06,3.9\n2026-07,4.8\n", **sharing})


@pytest.fixture
def hub(tmp_path, monkeypatch):
    return Hub(tmp_path, monkeypatch)


def _ask(pack_id="food-security", caller=REVIEWER, **more):
    """Assemble a pack of `pack_id` as `caller`, with the target its registry row asks for."""
    args = {k: ASK[k] for k in packs.PACKS[pack_id]["target_keys"] if k in ASK}
    p = _as(caller, lambda: assemble.assemble(pack=pack_id, **{**args, **more}))
    assert p["status"] == "ok", p.get("note")
    return p


def _approve(cid):
    return _as(REVIEWER, lambda: staging.approve(cid, REVIEWER))["status"] == "approved"


# --------------------------------------------------------------------------- what a pack names

def test_the_risk_pack_names_each_waiting_layer_of_its_recipe(world, hub):
    """One citation renders every vulnerability layer of the recipe. With two of them awaiting
    review and the caller naming another layer to read, that citation is the only place the
    second one appears, so it names both."""
    alpha, beta = hub.layer("vulnerability_alpha", 2), hub.layer("vulnerability_beta", 4)
    weights = hub.weights(["vulnerability_alpha", "vulnerability_beta"])
    p = _ask("risk", geometry=POLY, layers=["vulnerability_toy"])
    rows = next(c for c in p["citations"] if c["kind"] == "vulnerability_layers")
    assert rows["staged_by"] == OWNER.id and rows["contribution_id"] == alpha
    assert rows["contribution_ids"] == [alpha, beta]
    named = {cid for c in p["citations"] if c.get("staged_by") for cid in staging.waited_for(c)}
    assert named == {alpha, beta, weights}
    elsewhere = [c for c in p["citations"] if c is not rows and beta in staging.waited_for(c)]
    assert elsewhere == []                         # nothing else in the pack names the second layer
    source = next(s for s in record._sources(_as(REVIEWER, lambda: store.load_pack(p["pack_id"])))
                  if s["n"] == rows["n"])
    assert source["contribution_ids"] == [alpha, beta]
    assert alpha in source["review_status"] and beta in source["review_status"]


def test_a_pack_stored_before_names_its_second_waiting_layer_in_its_review_words(world, hub):
    """A stored pack's vulnerability citation carries the first layer's id only. Each waiting
    row's review words are in its text, and they name the others."""
    alpha, beta = hub.layer("vulnerability_alpha", 2), hub.layer("vulnerability_beta", 4)
    hub.weights(["vulnerability_alpha", "vulnerability_beta"])
    p = _ask("risk", geometry=POLY, layers=["vulnerability_toy"])
    rows = next(c for c in p["citations"] if c["kind"] == "vulnerability_layers")
    as_stored_before = {k: v for k, v in rows.items() if k != "contribution_ids"}
    assert staging.waited_for(as_stored_before) == [alpha, beta]
    assert staging.waited_for({"n": 1, "text": "x", "staged_by": OWNER.id}) == [None]   # it left no id
    assert staging.waited_for({"n": 2, "text": "a reviewed source"}) == []
    words = staging.cited_review({"staged_by": OWNER.id, "contribution_id": beta})
    assert staging.waited_for({"n": 3, "text": "a row", "review_status": words}) == [beta]


def test_a_land_cover_series_names_every_year_it_reads(world, hub):
    """A second pack. A class series states a figure for each year of the stack between the
    two asked, and only those two have a citation of their own. With every year contributed
    on its own and awaiting review, the series is the only place a middle year appears."""
    first, middle, last = (hub.map_year(year, value) for year, value in ((2020, 2), (2021, 3), (2022, 2)))
    p = _ask("land-cover", geometry=POLY, year=2020, year_to=2022, classes=["Trees"])
    series = next(c for c in p["citations"] if c["kind"] == "class_series")
    assert "2021:" in series["text"]
    assert series["staged_by"] == OWNER.id and series["contribution_ids"] == [first, middle, last]
    elsewhere = {cid for c in p["citations"] if c is not series for cid in staging.waited_for(c)}
    assert elsewhere == {first, last}              # nothing else in the pack names the middle year


def test_a_methods_result_names_the_method_and_each_input_still_awaiting_review(methods_env, hub):
    """The shared step every pack runs: a result computed from a table that awaits review rests
    on it, whether or not the method itself has been approved."""
    table = hub.table("test_restoration_units", csv=UNITS_CSV, columns={
        "unit": "Unit", "lon": "Lon", "lat": "Lat", "pct_restorable": "PctRestorable",
        "restorable_ha": "RestorableHa", "class": "Class"})    # bound to another pack than the method runs in
    method = hub._submit("method", _threshold())

    def result():
        citations = [{"n": 1, "kind": "area", "text": "the area"}]
        methods_step.attach("risk", {"place": "Box"}, {"_area": {"name": "Box", "geometry": BOX}},
                            citations, [], [], {})
        return citations[-1]
    both = _as(OWNER, result)
    assert both["kind"] == "method_result" and both["staged_by"] == OWNER.id
    assert both["contribution_ids"] == [method, table]
    # as results were stored: the method's own id and nothing about its inputs, so one of
    # them may have been waiting too and the reader counts a contribution it cannot name
    as_stored_before = {k: v for k, v in both.items() if k != "contribution_ids"}
    assert staging.waited_for(as_stored_before) == [method, None]

    assert _approve(method)
    only_the_table = _as(OWNER, result)
    assert only_the_table["contribution_id"] == method           # the method's own, as before
    assert only_the_table["staged_by"] == OWNER.id
    assert only_the_table["contribution_ids"] == [table]
    assert staging.waited_for(only_the_table) == [table]


def test_a_count_of_a_waiting_point_layer_names_that_layer_and_nothing_it_cannot_name(world, hub):
    """Other citations say how they were computed too (`method`). The risk pack's count of a
    point layer that awaits review is no contributed method's result: it names the layer, and
    no input that cannot be read back."""
    points = hub.points("hub_sites")
    p = _ask("risk", geometry=POLY, layers=["vulnerability_toy"])
    counted = [c for c in p["citations"] if c.get("staged_by")]
    assert counted and all(c.get("method") for c in counted)
    assert [staging.waited_for(c) for c in counted] == [[points]] * len(counted)


@pytest.mark.parametrize("pack_id", AREA_PACKS)
@pytest.mark.parametrize("cut", ["within the layer", "a place the layer names",
                                 "within the layer, of a place another layer names"])
def test_a_pack_names_the_waiting_layer_its_area_was_cut_from(world, hub, pack_id, cut):
    """The area is evidence too. Whether it is the part of a polygon inside a layer that awaits
    review or one of that layer's named areas, the pack rests on the layer though nothing of
    it is measured: one citation names it, and the pack is a preview."""
    waiting = {"hub_zones": hub.zones("hub_zones")}
    area = {"geometry": POLY, "within": "hub_zones"} if cut == "within the layer" else {"place": "Zone West"}
    if cut.endswith("another layer names"):
        waiting["hub_parks"] = hub.zones("hub_parks", area="Park West")
        area["within"] = "hub_parks"
    p = _ask(pack_id, layers=["vulnerability_toy"], **area)
    named = {c["layer"]: c for c in p["citations"] if c.get("staged_by")}
    assert {layer: c["contribution_id"] for layer, c in named.items()} == waiting
    for layer, c in named.items():
        assert staging.waited_for(c) == [waiting[layer]] and c["staged_by"] == OWNER.id
        assert layer in c["text"] and c["review_status"].startswith(staging.PREVIEW)
    assert p["staged_by"] == REVIEWER.id and "vectors" not in p      # a preview; nothing was measured
    assert all(_approve(cid) for cid in waiting.values())
    again = _ask(pack_id, layers=["vulnerability_toy"], **area)       # approved: nothing to name
    assert "staged_by" not in again
    assert not {c["kind"] for c in named.values()} & {c["kind"] for c in again["citations"]}


def test_a_composed_answer_names_the_waiting_layer_its_area_was_cut_from(world, hub, monkeypatch):
    """The accompanied path stores its pack without assemble's steps. Its place is found in a
    layer that awaits review, so its pack names that layer the same way."""
    zones = hub.zones("hub_zones")
    draft = "\n\n".join(f"{section}\n\nWhat the evidence shows is cited here [1]." for section in risk.SECTIONS)
    asked = _FakeToolCall(json.dumps({"place": "Zone West", "hazard": ASK["hazard"]}))
    _wire(monkeypatch, _FakeClient(_FakeResp(tool_calls=[asked]), _FakeResp(content=draft)))
    out = _as(REVIEWER, lambda: compose.run(composition="risk.brief", question="How exposed is Zone West?"))
    assert out["status"] == "ok", out.get("note")
    pack = _as(REVIEWER, lambda: store.load_pack(out["pack_id"]))
    assert pack["staged_by"] == REVIEWER.id
    assert [(c["layer"], c["contribution_id"]) for c in pack["citations"] if c.get("staged_by")] == [
        ("hub_zones", zones)]
