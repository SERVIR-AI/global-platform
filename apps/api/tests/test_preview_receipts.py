"""An answer whose pack holds a contribution awaiting review is a preview: its pack, report and
receipt open for its asker and reviewers only. These tests follow such an answer after the
review: what its citations name, who may read it then, and what it says about itself.

Every read that decides something is made as nobody with OAuth on, the way a browser reaches a
deployed platform, or as a caller bound the way a signed-in MCP call resolves. With OAuth off
(the suite's default) a web request is the box's own operator, who reviews everything: the
links would open before any approval and a test would prove nothing.

The contributions are submitted through the gate in each test, and the packs, the resolver's
links and the sharing levels are read from the running registries.
"""
import json
import shutil
from urllib.parse import urlsplit

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from shapely.geometry import box, mapping

from app import authz, store
from app.api.routes import receipts as receipt_routes
from app.config import get_settings
from app.contrib import fetch_policy, identity, staging
from app.gate import publish, record
from app.geo import vectors as vector_registry
from app.mcp import assemble, compose, loop, methods_step, packs, registry, tooltext
from app.packs.food_security import synthesis as food_security
from app.packs.risk import synthesis as risk
from app.rag.embed import ProviderEmbedder
from app.ui import ui

from test_authz import fga_server  # noqa: F401  (a local in-memory OpenFGA, one per module)
from test_compose import _FakeClient, _FakeResp, _FakeToolCall, _wire
from test_contrib_methods import BOX, UNITS_CSV, _threshold, env as methods_env  # noqa: F401
from test_layer_values import POLY, _tif, world  # noqa: F401  (fixture reuse)
from test_staging import HashEmbedder

needs_openfga = pytest.mark.skipif(shutil.which("openfga") is None,
                                   reason="the openfga binary is not installed (brew install openfga)")

OWNER = identity.Caller("user_owner", "user_owner", False, "bound")        # contributes
REVIEWER = identity.Caller("user_rev", "user_rev", True, "bound")          # asks, and decides
HUBMATE = identity.Caller("user_a1", "user_a1", False, "bound")            # in the contributor's hub
OUTSIDER = identity.Caller("user_a2", "user_a2", False, "bound")           # signed in, no role, another hub
NOBODY = identity.Caller(identity.ANONYMOUS, identity.ANONYMOUS, False, "anonymous")
READERS = {"nobody": NOBODY, "signed in": OUTSIDER, "hub": HUBMATE, "owner": OWNER}
# Whom each sharing level admits to an approved contribution, beyond reviewers.
ADMITS = {"public": {"nobody", "signed in", "hub", "owner"}, "platform": {"signed in", "hub", "owner"},
          "hub": {"hub", "owner"}, "private": {"owner"}}

# The resolver's by-id links, from its own router: {receipt, report, pack: path}.
LINKS = {route.path.split("/")[2]: "/api" + route.path
         for route in receipt_routes.router.routes if route.path.endswith("_id}")}
HIDDEN, OPEN = dict.fromkeys(LINKS, 404), dict.fromkeys(LINKS, 200)
# Every registered pack, and one that exists only as a registry row (an extension pack).
EXTENSION = "toy"
PACK_IDS = [*sorted(packs.PACKS), EXTENSION]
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

    def document(self, key, **sharing):
        """A bulletin about maize in Kenya for the food security library."""
        text = (f"Bulletin {key}. The short rains season in Kenya started late in the maize zones. "
                f"Planting was delayed and the outlook for the harvest is uncertain ({key}).")
        return self._submit("document", {
            "pack": "food-security", "url": f"https://example.org/{key}.txt", "source": "a hub",
            "title": f"Bulletin {key}", "pub_date": "2026-09", "temporal": "forecast",
            "validation": "single-agency", "countries": ["Kenya"], **sharing},
            (text.encode(), f"{key}.txt"))


@pytest.fixture
def hub(tmp_path, monkeypatch):
    return Hub(tmp_path, monkeypatch)


@pytest.fixture
def platform(world, monkeypatch):
    """The toy risk world of test_layer_values and what the other packs need to answer offline:
    a hash embedder for the document library, no built-in feed and food security's two live
    readers switched off, so nothing reads the network; and one pack that is only a registry row."""
    s = get_settings()
    (world / "feeds").mkdir()
    monkeypatch.setattr(s, "feeds_conf_dir", world / "feeds")
    monkeypatch.setattr(s, "grp_fga_url", "")                      # the authorization store is off
    monkeypatch.setattr(s, "rag_min_relevance", -1.0)              # a hash embedder gives no real scores
    monkeypatch.setattr(ProviderEmbedder, "embed", lambda self, texts: HashEmbedder().embed(texts))
    monkeypatch.setattr(registry, "FEEDS", {})
    monkeypatch.setattr(food_security, "_conditions_citation", lambda crop, country, trace: (None, "none"))
    monkeypatch.setattr(food_security, "_driver_citations", lambda trace: ([], []))
    monkeypatch.setitem(packs.PACKS, EXTENSION, {
        "display_name": "Toy Pack", "version": "v0", "target_keys": ("place",),
        "target_doc": {"place": "site name"}, "corpus": None,
        "gather": lambda target, focus, trace, extras: (
            [{"n": 1, "kind": "measurement", "retrieval": "computed-at-pack-time",
              "source": "toy sensor", "title": "site reading", "text": "A reading at the site."}],
            [], {"queries": None}),
        "sections": lambda: ["## Reading", "## Caveats"],
        "default_focus": lambda target: target.get("place", "")})
    assert s.grp_auto_approve is False                              # the suite reviews by hand
    return world


def _turn_the_store_on(fga_server, monkeypatch):
    """A fresh authorization store with the reviewer's role and two hubs, as tests/test_authz.py
    writes them."""
    s = get_settings()
    monkeypatch.setattr(s, "grp_fga_url", fga_server)
    monkeypatch.setattr(s, "grp_fga_store_id", "")
    monkeypatch.setattr(s, "grp_fga_model_id", "")
    authz._CLIENT.clear()
    authz.bootstrap()
    authz.write([(f"user:{REVIEWER.id}", "reviewer", authz.PLATFORM),
                 (f"user:{OWNER.id}", "member", "hub:mekong"),
                 (f"user:{HUBMATE.id}", "member", "hub:mekong"),
                 (f"user:{OUTSIDER.id}", "member", "hub:lower")])


@pytest.fixture
def store_on(platform, fga_server, monkeypatch):
    """The same platform with the authorization store on."""
    _turn_the_store_on(fga_server, monkeypatch)
    yield platform
    authz._CLIENT.clear()


@pytest.fixture
def switch_on(platform, fga_server, monkeypatch):
    """For a test that starts with the authorization store off: turns it on when called."""
    yield lambda: _turn_the_store_on(fga_server, monkeypatch)
    authz._CLIENT.clear()


class Web:
    """A browser on a deployment under OAuth: no sign-in, so nobody in particular."""

    def __init__(self, monkeypatch):
        self.monkeypatch = monkeypatch
        app = FastAPI()
        app.include_router(receipt_routes.router, prefix="/api")
        self.client = TestClient(app)

    def get(self, path):
        self.monkeypatch.setattr(get_settings(), "grp_oauth_enabled", True)
        try:
            return self.client.get(path)
        finally:
            self.monkeypatch.setattr(get_settings(), "grp_oauth_enabled", False)

    def links(self, out):
        """{receipt, report, pack: the response} for a published answer."""
        return {kind: self.get(path.format(**{f"{kind}_id": out[f"{kind}_id"]}))
                for kind, path in LINKS.items()}

    def codes(self, out):
        return {kind: r.status_code for kind, r in self.links(out).items()}

    def hidden_as_unknown(self, out):
        """Each link answers 404 in exactly the words it uses for an id the store never held."""
        never = "0" * 16
        for kind, path in LINKS.items():
            got = self.get(path.format(**{f"{kind}_id": out[f"{kind}_id"]}))
            unknown = self.get(path.format(**{f"{kind}_id": never}))
            assert (got.status_code, got.text) == (404, unknown.text.replace(never, out[f"{kind}_id"]))
        return True


@pytest.fixture
def web(monkeypatch):
    return Web(monkeypatch)


def _ask(pack_id="food-security", caller=REVIEWER, **more):
    """Assemble a pack of `pack_id` as `caller`, with the target its registry row asks for."""
    args = {k: ASK[k] for k in packs.PACKS[pack_id]["target_keys"] if k in ASK}
    p = _as(caller, lambda: assemble.assemble(pack=pack_id, **{**args, **more}))
    assert p["status"] == "ok", p.get("note")
    return p


def _publish(p, caller=REVIEWER, cite=None):
    """Publish an answer written from pack `p`; it cites the first waiting source unless told."""
    n = cite if cite is not None else next(c["n"] for c in p["citations"] if c.get("staged_by"))
    draft = "\n\n".join(f"{section}\n\nEvidence for this section is cited here [{n}]."
                        for section in p["required_sections"])
    out = _as(caller, lambda: publish.answer(p["pack_id"], draft, question="What does the evidence say?"))
    assert out["status"] == "ok" and out["passed"] is True, out.get("failures") or out
    return out


def _approve(cid):
    return _as(REVIEWER, lambda: staging.approve(cid, REVIEWER))["status"] == "approved"


def _reject(cid):
    return _as(REVIEWER, lambda: staging.reject(cid, "not for this platform", REVIEWER))["status"] == "rejected"


def _withdraw(cid):
    """Its contributor takes it back: before approval, or (a take-down) after it."""
    return _as(OWNER, lambda: staging.withdraw(cid, OWNER))["status"] == "withdrawn"


def _remove(cid):
    """An operator at the server's command line takes down what was approved."""
    operator = identity.cli_operator()
    done = _as(operator, lambda: staging.reject(cid, "removed after approval", operator, take_down=True))
    return done["status"] == "rejected"


def _over_mcp(caller, tool=None, args=None, resource=None):
    """A call of the MCP server's own tool, or a read of its resource, as `caller`."""
    import asyncio

    from fastmcp import Client

    from app.mcp.server import mcp

    async def go():
        async with Client(mcp) as c:
            if resource:
                return json.loads((await c.read_resource(resource))[0].text)
            return (await c.call_tool(tool, args or {})).structured_content
    return _as(caller, lambda: asyncio.run(go()))


def _opens(reader, out):
    """Does the gate resolve this answer's receipt for `reader`, as record_receipt does?"""
    return _as(reader, lambda: record.record(receipt_id=out["receipt_id"]))["status"] == "ok"


def _who(out):
    """The readers, of those who neither asked nor review, the receipt resolves for over MCP."""
    return {name for name, reader in READERS.items() if _opens(reader, out)}


def _listed(out):
    """Do the two lists a page reads show the newest receipt of its pack? They give one answer
    whoever asks: a preview is listed once it is open to everyone, also to those who can read it."""
    seen = {shown for caller in (NOBODY, REVIEWER) for shown in (
        out["receipt_id"] in [r["receipt_id"] for r in _as(caller, store.list_receipts)],
        out["receipt_id"] == _as(caller, lambda: store.latest_receipt_id(out["pack"])))}
    assert len(seen) == 1, "the two lists agree, for nobody and for a reviewer"
    return seen.pop()


class Case:
    """One kind of answer on one kind of freshly contributed input."""

    def __init__(self, what, hub):
        self.what, self.hub, self.n = what, hub, 0

    def contribute(self, **sharing):
        """A new contribution through the gate, awaiting review; its id."""
        self.n += 1
        if self.what == "a document":
            return self.hub.document(f"bulletin{self.n}", **sharing)
        if self.what == "a table":
            return self.hub.table(f"fresh_table_{self.n}", **sharing)
        if self.what == "points the risk pack counts":
            return self.hub.points(f"fresh_sites_{self.n}", **sharing)
        return self.hub.layer(f"vulnerability_fresh_{self.n}", **sharing)

    def ask(self):
        """The pack a reviewer's question gets while that contribution waits."""
        if self.what.startswith("a layer read by "):
            return _ask(self.what.removeprefix("a layer read by "), geometry=POLY,
                        layers=[f"vulnerability_fresh_{self.n}"])
        if self.what == "points the risk pack counts":
            return _ask("risk", geometry=POLY, layers=["vulnerability_toy"])
        return _ask("food-security")


@pytest.fixture(params=["a document", "a table", "points the risk pack counts",
                        *(f"a layer read by {pid}" for pid in PACK_IDS)])
def case(request, platform, hub):
    return Case(request.param, hub)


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


# --------------------------------------------------------------------------- who may read it

def test_an_answer_follows_the_review_of_the_contribution_it_waited_for(case, web):
    """Authorization store off. Rejected or withdrawn before approval, the answer never opens
    and its asker still replays it; approved, it opens at all three links, in the lists and
    over MCP; taken down after that, it stays open, because removal does not rewrite history."""
    for end in (_reject, _withdraw):
        cid = case.contribute()
        out = _publish(case.ask())
        assert web.codes(out) == HIDDEN and _who(out) == set() and not _listed(out)
        assert end(cid)
        assert web.hidden_as_unknown(out) and _who(out) == set() and not _listed(out)
        assert _opens(REVIEWER, out)                              # replayable for its asker

    for take_down in (_withdraw, _remove):                        # by its contributor, by an operator
        cid = case.contribute()
        out = _publish(case.ask())
        assert out["staged_by"] == REVIEWER.id                    # the mark is the asker
        assert web.hidden_as_unknown(out) and _who(out) == set() and not _listed(out)
        assert _approve(cid)
        assert web.codes(out) == OPEN and _who(out) == set(READERS) and _listed(out)
        assert take_down(cid)                                     # after approval
        assert web.codes(out) == OPEN and _who(out) == set(READERS) and _listed(out)


@needs_openfga
def test_approved_at_a_level_an_answer_opens_for_the_readers_that_level_admits(store_on, case, web):
    """Authorization store on. Approval alone is not enough: each reader must be admitted to
    the contribution, so only a public one opens the links. Taken down after approval, a public
    one stays open; one below public returns to the answer's asker and reviewers."""
    assert set(ADMITS) == set(authz.VISIBILITIES)                 # a new level says whom it admits
    for end in (_reject, _withdraw):
        cid = case.contribute(visibility="public")
        out = _publish(case.ask())
        assert end(cid)
        assert web.codes(out) == HIDDEN and _who(out) == set() and _opens(REVIEWER, out)
    for level in authz.VISIBILITIES:
        cid = case.contribute(visibility=level)
        out = _publish(case.ask())
        assert web.codes(out) == HIDDEN and _who(out) == set(), level
        assert _approve(cid)
        assert _who(out) == ADMITS[level], level
        assert web.codes(out) == (OPEN if level == "public" else HIDDEN), level
        assert _listed(out) is (level == "public"), level
        assert _withdraw(cid)                                     # the authorization store forgets it
        assert _who(out) == (ADMITS[level] if level == "public" else set()), level
        assert web.codes(out) == (OPEN if level == "public" else HIDDEN), level
        assert _opens(REVIEWER, out)


def test_the_mcp_tool_and_its_resources_follow_the_same_rule(platform, hub):
    """Through the MCP server itself, for a signed-in person with no role: record_receipt, and
    the receipt and pack resources a shaped reply points at. Hidden, each answers as it does
    for an id the store never held."""
    cid = hub.document("overmcp")
    out = _publish(_ask())
    rid, never = out["receipt_id"], "0" * 16
    sections = {f"servirplatform://receipt/{rid}/sources": "sources",
                f"servirplatform://pack/{out['pack_id']}/citations": "citations"}

    def unknown(reply, ident):
        return json.dumps(reply).replace(never, ident)
    hidden = _over_mcp(OUTSIDER, "record_receipt", {"receipt_id": rid})
    assert hidden["status"] == "declined"
    assert json.dumps(hidden) == unknown(_over_mcp(OUTSIDER, "record_receipt", {"receipt_id": never}), rid)
    for uri in sections:
        ident = uri.split("/")[3]
        assert json.dumps(_over_mcp(OUTSIDER, resource=uri)) == unknown(
            _over_mcp(OUTSIDER, resource=uri.replace(ident, never)), ident)
    assert _over_mcp(REVIEWER, "record_receipt", {"receipt_id": rid})["status"] == "ok"    # its asker
    assert _approve(cid)
    opened = _over_mcp(OUTSIDER, "record_receipt", {"receipt_id": rid})
    assert opened["status"] == "ok" and opened["receipt_id"] == rid
    for uri, section in sections.items():
        assert section in _over_mcp(OUTSIDER, resource=uri)


def test_an_answer_that_cites_none_of_the_waiting_sources_opens_once_they_are_approved(platform, hub, web):
    """The pack is the unit: it lists the waiting source whether or not the answer cites it."""
    cid = hub.document("uncited")
    p = _ask()
    waiting = [c["n"] for c in p["citations"] if c.get("staged_by")]
    out = _publish(p, cite=next(c["n"] for c in p["citations"] if not c.get("staged_by")))
    cited = _as(REVIEWER, lambda: store.load_report(out["report_id"]))["checks"]["cited"]
    assert waiting and not set(cited) & set(waiting)
    assert web.codes(out) == HIDDEN
    assert _approve(cid)
    assert web.codes(out) == OPEN


def test_with_two_waiting_contributions_an_answer_opens_only_when_both_are_approved(platform, hub, web):
    """Each contribution the pack waited for counts: one approval of two changes nothing."""
    first, second = hub.document("first"), hub.document("second")
    out = _publish(_ask())
    assert _approve(first)
    assert web.hidden_as_unknown(out) and _who(out) == set() and not _listed(out)
    assert _approve(second)
    assert web.codes(out) == OPEN and _who(out) == set(READERS) and _listed(out)
    assert {row["contribution_id"]: row["state"] for row in store.waited_for(out)} == {
        first: "approved", second: "approved"}


@pytest.mark.parametrize("stored", ["now", "before the citation named each layer"])
def test_the_risk_packs_two_waiting_layers_keep_it_hidden_until_both_are_approved(platform, hub, web, stored):
    """A recipe over two waiting layers, asked with another layer named: the second layer is
    in one citation only. Approving the recipe and the first layer must not open the answer."""
    alpha, beta = hub.layer("vulnerability_alpha", 2), hub.layer("vulnerability_beta", 4)
    weights = hub.weights(["vulnerability_alpha", "vulnerability_beta"])
    p = _ask("risk", geometry=POLY, layers=["vulnerability_toy"])
    if stored != "now":                            # as packs were stored: the first layer's id only
        old = _as(REVIEWER, lambda: store.load_pack(p["pack_id"]))
        old["citations"] = [{k: v for k, v in c.items() if k != "contribution_ids"} for c in old["citations"]]
        p = {**p, "pack_id": _as(REVIEWER, lambda: store.save_pack(old))}
    out = _publish(p, cite=p["layers"]["vulnerability_toy"]["n"])
    assert _approve(alpha) and _approve(weights)
    assert web.hidden_as_unknown(out) and _who(out) == set()      # the second layer still waits
    assert _approve(beta)
    assert web.codes(out) == OPEN and _who(out) == set(READERS)
    assert {row["contribution_id"] for row in store.waited_for(out)} == {alpha, beta, weights}


def test_a_land_cover_series_keeps_its_answer_hidden_until_every_year_it_read_is_approved(platform, hub, web):
    """A stack contributed year by year: the two years asked have citations of their own, the
    year between them is read for the series only. Approving the two must not open the answer."""
    first, middle, last = (hub.map_year(year, value) for year, value in ((2020, 2), (2021, 3), (2022, 2)))
    out = _publish(_ask("land-cover", geometry=POLY, year=2020, year_to=2022, classes=["Trees"]))
    assert _approve(first) and _approve(last)
    assert web.hidden_as_unknown(out) and _who(out) == set() and not _listed(out)   # the middle year waits
    assert _approve(middle)
    assert web.codes(out) == OPEN and _who(out) == set(READERS) and _listed(out)


@pytest.mark.parametrize("pack_id,cut", [*((pid, "within the layer") for pid in (*AREA_PACKS, EXTENSION)),
                                         *((pid, "a place the layer names") for pid in AREA_PACKS)])
def test_an_answer_stays_hidden_while_the_layer_its_area_was_cut_from_waits(platform, hub, web, pack_id, cut):
    """The area of the answer is the inside of a polygon layer that awaits review, or one of
    its named areas, and a second contribution waits too. Approving that one must not open the
    answer: rejected, the layer keeps it closed for good; approved, it opens."""
    for i, end in enumerate((_reject, _approve)):
        zones, grid = hub.zones(f"hub_zones_{i}", area=f"Zone {i}"), hub.layer(f"vulnerability_fresh_{i}", 3)
        area = ({"geometry": POLY, "within": f"hub_zones_{i}"} if cut == "within the layer"
                else {"place": f"Zone {i}"})
        out = _publish(_ask(pack_id, layers=[f"vulnerability_fresh_{i}"], **area))
        assert {row["contribution_id"] for row in store.waited_for(out)} == {zones, grid}
        assert _approve(grid)
        assert web.hidden_as_unknown(out) and _who(out) == set() and not _listed(out)   # the layer waits
        assert end(zones)
        opened = end is _approve
        assert web.codes(out) == (OPEN if opened else HIDDEN) and _listed(out) is opened
        assert _who(out) == (set(READERS) if opened else set()) and _opens(REVIEWER, out)


def test_records_stored_before_the_change_follow_the_rule_from_their_packs_citations(platform, hub, web):
    """A pack, report and receipt as they were stored: a mark, and on the waiting citation the
    contributor's id and the contribution's. No migration: the rule reads what they hold."""
    cid = hub.document("stored")
    mark = {"staged_by": REVIEWER.id,
            "staged_note": "PREVIEW — this pack cites a staged contribution awaiting review"}
    pack_id = store._save("packs", {
        "pack": "food-security", "citations": [
            {"n": 1, "kind": "document", "text": "a bulletin", "staged_by": OWNER.id, "contribution_id": cid},
            {"n": 2, "kind": "gaps", "text": "none"}], **mark}, "pack_id")
    report_id = store._save("reports", {"pack_id": pack_id, "passed": True, "draft": "d", **mark}, "report_id")
    receipt_id = store._save("receipts", {"pack": "food-security", "pack_id": pack_id,
                                          "report_id": report_id, "passed": True, **mark}, "receipt_id")
    out = {"pack": "food-security", "pack_id": pack_id, "report_id": report_id, "receipt_id": receipt_id}
    # a mark whose waiting citation left no id, and one whose pack is not stored: nothing can
    # be decided, so neither ever opens
    nameless = store._save("packs", {"citations": [{"n": 1, "text": "x", "staged_by": OWNER.id}], **mark},
                           "pack_id")
    orphan = store._save("receipts", {"pack": "food-security", "pack_id": "f" * 16, **mark}, "receipt_id")
    # a method's result as it was stored names the method alone: a table it read may have been
    # waiting too and cannot be read back, so approving the method does not open it
    result = store._save("packs", {"citations": [
        {"n": 1, "kind": "method_result", "method": "share_above", "text": "a result",
         "staged_by": OWNER.id, "contribution_id": cid}], **mark}, "pack_id")
    # and a contribution whose staging failed was never reviewed at all
    failed = hub.document("failed")
    store.update_contribution(failed, {"status": "failed"})
    unreviewed = store._save("packs", {"citations": [
        {"n": 1, "kind": "document", "text": "x", "staged_by": OWNER.id, "contribution_id": failed}], **mark},
        "pack_id")
    assert web.codes(out) == HIDDEN and _who(out) == set() and not _listed(out)
    assert _approve(cid)
    assert web.codes(out) == OPEN and _who(out) == set(READERS) and _listed(out)
    for ident in (nameless, result, unreviewed):
        assert web.get(LINKS["pack"].format(pack_id=ident)).status_code == 404
        assert _as(REVIEWER, lambda: store.load_pack(ident)) is not None
        assert _as(OUTSIDER, lambda: store.load_pack(ident)) is None
    assert web.get(LINKS["receipt"].format(receipt_id=orphan)).status_code == 404
    assert _as(REVIEWER, lambda: store.load_receipt(orphan)) is not None
    assert _as(OUTSIDER, lambda: store.load_receipt(orphan)) is None


def _signed_in_store(monkeypatch, admits=lambda user, cid: True):
    """An authorization layer that is on and answers every check from `admits`; returns the
    checks it was asked, as (user, contribution id). No server: the rule's own questions."""
    asked = []

    def check(user, relation, obj):
        asked.append((user, obj.split(":", 1)[1]))
        return admits(*asked[-1])
    monkeypatch.setattr(authz, "enabled", lambda: True)
    monkeypatch.setattr(authz, "check", check)
    monkeypatch.setattr(authz, "decisions", lambda caller, ids: [])      # what a mint records of the store
    return asked


def test_a_read_asks_once_about_each_contribution_and_an_unmarked_record_asks_nothing(platform, hub, web,
                                                                                    monkeypatch):
    """The cost. A stored pack never changes, so which contributions it names is read once,
    when one of its records is first decided. After that a receipt, its pack and its report,
    three loads of one request, read each contribution's record once and ask the authorization
    layer one check per contribution, as nobody; so does a list, however many of its previews
    name the same contributions. Only when nobody is refused is a signed-in reader asked about
    by name. A record that was never a preview pays nothing."""
    cids = [hub.document(f"cost{i}") for i in range(3)]
    marked, twin = _publish(_ask()), _publish(_ask())             # two packs that waited for the same three
    assert all(_approve(cid) for cid in cids)
    assert web.codes(marked) == OPEN and web.codes(twin) == OPEN
    plain = _publish(_ask(caller=OUTSIDER), caller=OUTSIDER, cite=1)   # asked after approval: never marked
    assert "staged_by" not in plain

    admitted = {"anon:guest", f"user:{OUTSIDER.id}"}
    asked = _signed_in_store(monkeypatch, lambda user, _cid: user in admitted)
    reads = []
    real_stored, real_contribution = store._stored, store.load_contribution
    monkeypatch.setattr(store, "_stored", lambda table, ident: reads.append(table) or real_stored(table, ident))
    monkeypatch.setattr(store, "load_contribution",
                        lambda ident: reads.append("contributions") or real_contribution(ident))
    link = LINKS["receipt"]

    assert web.get(link.format(receipt_id=plain["receipt_id"])).status_code == 200
    assert asked == [] and sorted(reads) == ["packs", "receipts", "reports"]
    reads.clear()
    assert web.get(link.format(receipt_id=marked["receipt_id"])).status_code == 200
    assert sorted(asked) == sorted(("anon:guest", cid) for cid in cids)
    assert sorted(reads) == ["contributions"] * 3 + ["packs", "receipts", "reports"]
    reads.clear(), asked.clear()
    listed = [r["receipt_id"] for r in _as(NOBODY, store.list_receipts)]     # two previews among three
    assert {marked["receipt_id"], twin["receipt_id"], plain["receipt_id"]} == set(listed)
    assert sorted(reads) == ["contributions"] * 3            # no pack is read again for a list
    assert sorted(asked) == sorted(("anon:guest", cid) for cid in cids)
    asked.clear()
    assert _opens(OUTSIDER, marked)                 # over MCP, signed in: open to everyone is enough
    assert sorted(asked) == sorted(("anon:guest", cid) for cid in cids)

    admitted.discard("anon:guest")                  # below public: the first refusal settles nobody
    asked.clear()
    assert web.get(link.format(receipt_id=marked["receipt_id"])).status_code == 404
    assert asked == [("anon:guest", store.waited_for(marked)[0]["contribution_id"])]
    asked.clear()
    assert _opens(OUTSIDER, marked)                 # then the reader, one check per contribution
    assert sorted(asked) == sorted([("anon:guest", store.waited_for(marked)[0]["contribution_id"]),
                                    *((f"user:{OUTSIDER.id}", cid) for cid in cids)])

    # Each of these is one request too, however many records it loads: no question twice.
    draft = _as(OUTSIDER, lambda: record.record(receipt_id=marked["receipt_id"], with_insight=True))["insight"]["brief"]

    def mint():                                     # the newest receipts are then previews too
        return publish.answer(marked["pack_id"], draft, "Again?")
    for one_request in (mint, mint, lambda: record.section(marked["receipt_id"], "render_with"),
                        lambda: store.latest_receipt_id(marked["pack"]), store.list_receipts):
        asked.clear()
        assert _as(OUTSIDER, one_request)
        assert asked and len(asked) == len(set(asked))


def test_an_opened_answer_closes_again_for_a_reader_the_authorization_layer_no_longer_admits(
        platform, hub, web, monkeypatch):
    """The rule is asked at every read: a reader who loses the right to one contribution loses
    the answer, and while the authorization store does not answer the answer is hidden. A store
    that did not answer is not asked again in the same request, so a list of previews waits
    for it once; and a list for one pack asks nothing about the previews of another."""
    cid = hub.document("narrowed")
    out = _publish(_ask())
    layer = hub.layer("vulnerability_fresh", 3)                   # a second preview, on another contribution
    other = _publish(_ask("risk", geometry=POLY, layers=["vulnerability_fresh"]))
    assert _approve(cid) and _approve(layer)
    admitted = {"anon:guest", f"user:{OUTSIDER.id}"}
    _signed_in_store(monkeypatch, lambda user, _cid: user in admitted)
    assert web.codes(out) == OPEN and _opens(OUTSIDER, out)
    admitted.discard("anon:guest")                                # narrowed below public
    assert web.hidden_as_unknown(out) and _opens(OUTSIDER, out) and not _listed(out)
    note = _read(out)["staged_note"]                              # its asker is told who else opens it
    assert "opens for a signed-in reader who may view each of them." in note

    waits = []

    def down(user, relation, obj):
        waits.append(obj)
        raise authz._unavailable("the store does not answer")     # as the client reports an outage
    monkeypatch.setattr(authz, "check", down)
    assert web.hidden_as_unknown(out) and not _opens(OUTSIDER, out) and not _listed(out)
    assert web.hidden_as_unknown(other)
    note = _read(out)["staged_note"]                              # ... and that nobody else does for now
    assert "the authorization store did not answer at this read, so nobody else is admitted" in note
    waits.clear()
    assert _as(NOBODY, store.list_receipts) == [] and len(waits) == 1     # two previews, one wait
    waits.clear()
    assert _as(NOBODY, lambda: store.latest_receipt_id(EXTENSION)) is None and waits == []


@needs_openfga
def test_taken_down_a_contribution_older_than_the_authorization_store_keeps_its_answer_open(
        platform, switch_on, hub, web):
    """A contribution submitted while the authorization store was off holds no sharing level
    on its record, also after `migrate` has made it public in the store. When it is taken
    down, the level the store held goes onto its record before the store forgets it, so an
    answer it had opened to everyone stays open."""
    cid = hub.document("older")
    out = _publish(_ask())
    assert _approve(cid) and web.codes(out) == OPEN
    assert "sharing" not in store.load_contribution(cid)
    switch_on()
    assert web.codes(out) == HIDDEN                               # the store holds nothing for it yet
    assert authz.main(["migrate", "--visibility", "public"]) == 0    # what an operator runs at the switch
    assert web.codes(out) == OPEN and _who(out) == ADMITS["public"]
    assert "sharing" not in store.load_contribution(cid)
    assert _withdraw(cid)                                         # the store forgets it
    assert store.load_contribution(cid)["sharing"]["visibility"] == "public"
    assert web.codes(out) == OPEN and _who(out) == ADMITS["public"] and _listed(out)


@needs_openfga
def test_a_level_narrowed_after_the_answer_opened_closes_it_again(store_on, hub, web):
    """With the real store: its contributor narrows the level, then widens it again."""
    cid = hub.document("level", visibility="public")
    out = _publish(_ask())
    assert _approve(cid)
    assert web.codes(out) == OPEN and _who(out) == ADMITS["public"]
    for level in ("hub", "public"):
        done = _as(OWNER, lambda: staging.share(cid, action="visibility", visibility=level, caller=OWNER))
        assert done["status"] == "ok", done
        assert _who(out) == ADMITS[level]
        assert web.codes(out) == (OPEN if level == "public" else HIDDEN)


@needs_openfga
def test_what_a_reader_mints_from_an_opened_pack_stays_a_preview(store_on, hub, web):
    """An opened pack comes back as it is stored, mark included. A report and a receipt minted
    from it by a reader its level admits therefore inherit the mark and follow the same rule:
    without it they would be stored as an ordinary answer, open to everyone for good."""
    cid = hub.document("minted", visibility="platform")
    p = _ask()
    first = _publish(p)
    assert _approve(cid)
    opened = _as(OUTSIDER, lambda: store.load_pack(p["pack_id"]))
    assert opened is not None and opened["staged_by"] == REVIEWER.id
    assert opened == store._stored("packs", p["pack_id"])
    second = _publish(p, caller=OUTSIDER)                         # a signed-in reader the level admits
    for table, ident in (("reports", second["report_id"]), ("receipts", second["receipt_id"])):
        assert store._stored(table, ident)["staged_by"] == REVIEWER.id
    assert second["receipt_id"] != first["receipt_id"]
    assert web.codes(second) == HIDDEN and _who(second) == ADMITS["platform"]


# --------------------------------------------------------------------------- what it says when read

def _read(out, reader=REVIEWER):
    """The receipt as record_receipt resolves it for `reader` (the asker, unless told)."""
    return _as(reader, lambda: record.record(receipt_id=out["receipt_id"], with_insight=True))


def _review_of(receipt, cid):
    return next(s["review_status"] for s in receipt["sources"] if s.get("contribution_id") == cid)


def test_a_previews_note_and_sources_say_what_became_of_each_contribution(platform, hub, web):
    """The note and each waiting source's review line are worked out when the record is read.
    The note names who can open the answer: its asker and reviewers, not its contributor."""
    for end, became, source in ((_reject, "was rejected in review", "rejected"),
                                (_withdraw, "was withdrawn before approval", "withdrawn")):
        cid = hub.document(source)
        p = _ask()
        out = _publish(p)
        for note in (p["staged_note"], out["staged_note"], _read(out)["staged_note"]):
            assert note.startswith("PREVIEW") and "its asker and to reviewers" in note
            assert "contributor" not in note
        assert f"contribution {cid} is awaiting review" in _read(out)["staged_note"]
        assert _review_of(_read(out), cid).startswith(staging.PREVIEW + " — staged contribution")
        assert end(cid)
        after = _read(out)                                        # its asker is told why it will not open
        assert after["staged_note"].startswith("PREVIEW that will not open")
        assert f"contribution {cid} {became}" in after["staged_note"]
        assert "awaiting review" not in after["staged_note"]
        assert _review_of(after, cid).endswith(f"contribution {cid} {became}")

    cid = hub.document("approved")
    p = _ask()
    out = _publish(p)
    assert _approve(cid)
    stored = {kind: store._stored(f"{kind}s", out[f"{kind}_id"])["staged_note"] for kind in LINKS}
    assert set(stored.values()) == {store.PREVIEW_NOTE}           # what is stored is not rewritten
    says = f"contribution {cid} is approved"
    where = f"{says} (source {next(c['n'] for c in p['citations'] if c.get('contribution_id') == cid)})"
    for kind, reply in web.links(out).items():                    # the three links, as nobody
        note = reply.json()["staged_note"]
        assert note.startswith("Open to everyone") and where in note, kind
    for reader in (REVIEWER, OUTSIDER):                           # and over MCP
        got = _read(out, reader)
        assert got["staged_note"].startswith("Open to everyone") and where in got["staged_note"]
        assert _review_of(got, cid).endswith(says) and "not yet approved" not in _review_of(got, cid)
    for uri in (f"servirplatform://receipt/{out['receipt_id']}/staged_note",   # the spilled sections
                f"servirplatform://pack/{out['pack_id']}/staged_note"):
        assert _over_mcp(OUTSIDER, resource=uri) == {"staged_note": _read(out)["staged_note"]}


def test_a_layer_that_was_waiting_says_what_became_of_it_in_the_evidence_view(platform, hub):
    """The insight a resolve returns for the evidence panel: its rows for a raster layer that
    was read and for a vector layer that was measured carry the review too."""
    cid, sites = hub.layer("vulnerability_fresh", 3), hub.points("fresh_sites")
    out = _publish(_ask("risk", geometry=POLY, layers=["vulnerability_fresh"], vectors=["fresh_sites"]))
    row, measured = (_read(out)["insight"][rows][0] for rows in ("layers", "vectors"))
    assert row["staged"] is True and row["review"].startswith(staging.PREVIEW + " — staged contribution")
    assert measured["layer"] == "fresh_sites" and measured["review"].startswith(staging.PREVIEW)
    assert _approve(cid) and _approve(sites)
    row, measured = (_read(out)["insight"][rows][0] for rows in ("layers", "vectors"))
    assert row["staged"] is False and row["review"].endswith(f"contribution {cid} is approved")
    assert measured["review"].endswith(f"contribution {sites} is approved")


def test_a_methods_result_that_was_waiting_says_what_became_of_it_in_both_its_lines(platform, hub, web):
    """A method's result repeats its review words in its validation line. Once the method and
    the table it read are approved, the source says so in both lines, to every reader."""
    table = hub.table("test_restoration_units", columns={
        "unit": "Unit", "lon": "Lon", "lat": "Lat", "pct_restorable": "PctRestorable",
        "restorable_ha": "RestorableHa"}, csv=("Unit,Lon,Lat,PctRestorable,RestorableHa\n"
                                              "A,103.010,13.010,99,343\nB,103.012,13.012,98,1528\n"))
    method = hub._submit("method", _threshold(packs=["risk"]))
    registry.reload_declarative_feeds()
    p = _ask("risk", geometry=POLY)
    result = next(c for c in p["citations"] if c["kind"] == "method_result")
    out = _publish(p, cite=result["n"])

    def source(reader=REVIEWER):
        return next(s for s in _read(out, reader)["sources"] if s["n"] == result["n"])
    for line in (source()["review_status"], source()["validation"]):
        assert staging.PREVIEW in line and "not yet approved" in line
    assert _approve(table) and _approve(method)
    assert web.codes(out) == OPEN
    now = f"since then: contribution {method} is approved; contribution {table} is approved"
    for line in (source(OUTSIDER)["review_status"], source(OUTSIDER)["validation"]):
        assert line.endswith(now) and "not yet approved" not in line
    assert source(OUTSIDER)["validation"].startswith("contributed method; its worked examples were re-run")


def test_taken_down_with_no_level_on_its_record_the_note_says_why_the_answer_is_closed(platform, hub, web,
                                                                                     monkeypatch):
    """A contribution taken down while the authorization store was off left no sharing level
    on its record, and the store never held one. With the store on nobody can be admitted to
    it, and the note says that instead of promising the answer to a signed-in reader."""
    cid = hub.document("no level")
    out = _publish(_ask())
    assert _approve(cid) and _withdraw(cid)
    assert web.codes(out) == OPEN and _read(out)["staged_note"].startswith("Open to everyone")
    _signed_in_store(monkeypatch)                                 # on, and it admits whoever it is asked about
    assert web.hidden_as_unknown(out) and _who(out) == set()
    note = _read(out)["staged_note"]
    assert "back with its asker and reviewers only" in note
    assert "holds no sharing level on its record" in note and "signed-in reader" not in note
    assert f"contribution {cid} was approved, then taken down" in note


@needs_openfga
def test_approved_below_public_the_note_says_why_the_answer_is_not_open_to_everyone(store_on, hub, web):
    """A level below public keeps the answer from the public link, and the note says so. That
    covers a kind that applies to every caller once approved: weights submitted with no level
    get the platform's default one, and an answer that waited for them stays closed to nobody
    in particular until their contributor shares them as public."""
    weights = hub.weights(["vulnerability_toy", "vulnerability_flat_index"])
    p = _ask("risk", geometry=POLY)
    out = _publish(p)
    assert _approve(weights)
    level = get_settings().grp_default_visibility
    assert level != "public" and _who(out) == ADMITS[level] and web.codes(out) == HIDDEN
    assert [row["contribution_id"] for row in store.waited_for(out)] == [weights]
    note = _read(out)["staged_note"]
    assert note.startswith("PREVIEW") and "not open to everyone" in note
    assert f"contribution {weights} is approved at the {level} level" in note
    assert _withdraw(weights)                                     # taken down from below public
    note = _read(out)["staged_note"]
    assert "back with its asker and reviewers only" in note
    assert f"contribution {weights} was approved at the {level} level, then taken down" in note
    assert _who(out) == set()


# --------------------------------------------------------------------------- what its reply holds

# What a link to the public routes looks like, from the resolver's router and the theme's embed address.
PUBLIC_ROUTES = ("/api" + receipt_routes.router.prefix + "/",
                 ui.tokens()["product"]["embed_base"]["path"].split("{")[0])


def _public_links(reply, path=""):
    """Every place in a reply that hands out a way to the public routes: an address of the
    resolver or of an embed, under whatever key, and a ui_embed call."""
    found = []
    if isinstance(reply, dict):
        if reply.get("tool") == "ui_embed":
            found.append(path)
        for key, value in reply.items():
            found += _public_links(value, f"{path}.{key}" if path else key)
    elif isinstance(reply, list):
        for i, value in enumerate(reply):
            found += _public_links(value, f"{path}[{i}]")
    elif isinstance(reply, str) and any(route in reply for route in PUBLIC_ROUTES):
        found.append(path)
    return found


def test_a_previews_reply_says_so_and_holds_no_link_to_the_public_routes(case, web):
    """At publish and at every resolve. The resolver and the embeds read the public routes,
    which do not serve a preview, so a link to them fails for its own asker too."""
    cid = case.contribute()
    out = _publish(case.ask())
    assert web.codes(out) == HIDDEN
    assert out["answer_status"].startswith("PREVIEW") and "not open to everyone" in out["answer_status"]
    record_step = out["trace"]["steps"][-1]["summary"]
    assert "PREVIEW" in record_step and "publicly resolvable" not in record_step
    for reply in (out, _read(out)):                               # the publish reply, then a resolve
        assert _public_links(reply) == [], reply.get("staged_note")
        assert not {"public_resolver", "map_url"} & set(reply)
        assert reply["staged_note"].startswith("PREVIEW") and "PREVIEW" in reply["render_with"]["verdict"]["note"]
        assert not {"map", "provenance", "provenance_note"} & set(reply["render_with"])
    assert "PREVIEW" in out["next_step"]["if_building_a_web_page"]["note"]

    assert _approve(cid)                                          # open to everyone: the links are back
    opened = _read(out, OUTSIDER)
    link = web.get(urlsplit(opened["public_resolver"]).path)
    assert link.status_code == 200 and link.json()["receipt_id"] == out["receipt_id"]
    assert {"public_resolver", "render_with.verdict"} <= {p.rsplit(".url", 1)[0] for p in _public_links(opened)}
    assert (store._stored("packs", out["pack_id"]).get("viz") is None) is ("map_url" not in opened)
    assert _public_links(link.json()) == _public_links(opened)
    # a receipt minted from the opened pack is marked like it and open like it: its reply says so
    minted = _as(OUTSIDER, lambda: publish.answer(out["pack_id"], opened["insight"]["brief"], "Again?"))
    assert minted["status"] == "ok" and minted["staged_by"] == REVIEWER.id
    assert minted["staged_note"].startswith("Open to everyone")
    assert minted["answer_status"] == loop.RECEIPT_NEEDS_SHOWING
    assert minted["trace"]["steps"][-1]["summary"].endswith("replayable and publicly resolvable")
    assert web.get(urlsplit(minted["public_resolver"]).path).json()["receipt_id"] == minted["receipt_id"]

    again = _publish(case.ask(), cite=1)                          # asked again now: never a preview
    assert "staged_by" not in again and "staged_note" not in again
    assert again["answer_status"] == loop.RECEIPT_NEEDS_SHOWING
    assert again["trace"]["steps"][-1]["summary"].endswith("replayable and publicly resolvable")
    assert again["public_resolver"].endswith(LINKS["receipt"].format(receipt_id=again["receipt_id"]))


@needs_openfga
def test_a_receipt_opened_below_public_still_says_it_is_a_preview(store_on, hub, web):
    """Open for the readers its level admits, it is not open to everyone: the public routes
    still refuse it, so its reply to those readers holds no link to them either."""
    cid = hub.document("below", visibility="platform")
    out = _publish(_ask())
    assert _approve(cid)
    reply = _read(out, OUTSIDER)
    assert reply["status"] == "ok" and web.codes(out) == HIDDEN
    assert _public_links(reply) == [] and reply["staged_note"].startswith("PREVIEW")
    again = _as(OUTSIDER, lambda: publish.answer(out["pack_id"], reply["insight"]["brief"], "Again?"))
    assert again["status"] == "ok" and again["answer_status"] == loop.PREVIEW_NEEDS_SAYING
    assert _public_links(again) == [] and web.codes(again) == HIDDEN


def test_the_record_receipt_description_says_who_opens_a_preview():
    """The tool's description is where a client learns the exception to a public link."""
    said = tooltext.receipt()
    assert "PREVIEW" in said and "for its asker and reviewers" in said
    assert "contributor and reviewers only" not in said
    assert "no `public_resolver` and no embed" in said and "`staged_note`" in said
