"""The PACKS registry — the seam that makes a second domain rows, not code.

The acceptance test is the last one: a pack registered as a pure registry row
(no imports changed, no tool code touched) flows the ENTIRE loop — assemble ->
verify -> publish -> receipt — under its own output contract. That is the
ARCHITECTURE §2/§3 promise, previously true for feeds and compositions and false
for the loop itself.
"""

import ast
import asyncio
import importlib.util
from pathlib import Path

import pytest

from app.gate import grounded, publish, record, verify
from app.mcp import assemble, packs
from app import store


@pytest.fixture
def toy_pack(monkeypatch):
    """A domain pack that exists ONLY as a registry row."""
    def gather(target, focus, trace, extras):
        trace.append(f"toy[{target['place']}]")
        citations = [
            {"n": 1, "kind": "measurement", "retrieval": "computed-at-pack-time",
             "source": "toy sensor", "title": "site reading",
             "text": f"Reading at {target['place']}: 42 units."},
            {"n": 2, "kind": "reference", "retrieval": "archived-document",
             "source": "toy archive", "title": "site history",
             "pub_date": "2026-01", "text": "Historically 40 units."},
        ]
        return citations, ["no toy corpus exists"], {"queries": None, "sites": 1}
    monkeypatch.setitem(packs.PACKS, "toy", {
        "display_name": "Toy Pack", "version": "v0",
        "target_keys": ("place",), "target_doc": {"place": "site name"},
        "gather": gather,
        "sections": lambda: ["## Reading", "## Caveats"],
        "corpus": None,
        "default_focus": lambda t: t.get("place", ""),
    })
    return "toy"


def test_fs_still_rides_the_registry_unchanged(monkeypatch, log):
    """Back-compat is load-bearing: bare (country, crop) calls must stay
    food-security with the historic top-level keys — Desktop configs and the
    embed resolver read pack.country/pack.crop."""
    seen = {}
    def fake_gather(target, focus, trace, extras):
        seen.update(target=target, focus=focus, extras=extras)
        return [{"n": 1, "kind": "document", "retrieval": "archived-document",
                 "source": "s", "title": "t", "text": "x [1]"}], [], {"queries": {}}
    monkeypatch.setitem(packs.PACKS, "food-security",
                        {**packs.PACKS["food-security"], "gather": fake_gather})
    out = assemble.assemble(country="Kenya", crop="maize")
    log("OUTPUT", f"pack={out['pack']} country={out['country']}")
    assert out["status"] == "ok" and out["pack"] == "food-security"
    assert out["country"] == "Kenya" and out["crop"] == "maize"     # historic keys
    assert out["target"] == {"country": "Kenya", "crop": "maize"}
    assert out["required_sections"][0] == "## What history says"


def test_params_no_pack_claims_resolve_to_no_pack(log):
    """place/hazard are claimed by risk now, so the unclaimed case needs a param
    that never existed — infer must return None, and assemble turns None into a
    decline listing every pack (covered by the toy-pack test's decline path)."""
    assert packs.infer(None, frobnicate="x") is None
    # `place` now serves two packs; the required keys decide, and a bare place
    # satisfies neither fully -> ambiguous -> decline listing the packs.
    assert packs.infer(None, place="battambang") is None
    assert packs.infer(None, place="battambang", hazard="flood") == "risk"
    assert packs.infer(None, place="Bagmati Province", year="2022") == "land-cover"
    assert packs.infer(None, country="Kenya") == "food-security"
    assert packs.infer(None) == "food-security"          # bare call stays FS
    log("CHECK", "inference: claimed params route, unclaimed decline, bare = FS")


def test_a_row_only_pack_flows_the_entire_loop(toy_pack, log):
    """THE acceptance test: no tool code was edited for this pack to exist."""
    p = assemble.assemble(pack="toy")
    assert p["status"] == "declined"                    # place missing: honest
    p = assemble.assemble(pack="toy", place="siteA")
    assert p["status"] == "ok", p.get("note")
    log("OUTPUT", f"sections={p['required_sections']}")
    assert p["required_sections"] == ["## Reading", "## Caveats"]
    assert p["target"] == {"place": "siteA"}
    assert "country" not in p                            # FS keys only on FS packs

    draft = ("## Reading\n\nThe reading is 42 units [1].\n\n"
             "## Caveats\n\nHistorically 40 units [2].")
    out = publish.answer(p["pack_id"], draft, question="toy site check")
    assert out["status"] == "ok" and out["passed"] is True
    assert out["target"] == {"place": "siteA"}
    fresh = out["evidence_freshness"]
    log("OUTPUT", f"computed={fresh.get('computed_sources')}")
    assert fresh["computed_sources"] == [1]              # third retrieval grade
    # [3] is the auto-appended gaps citation (retrieval "config" -> archived bucket)
    assert fresh["archived_sources"] == [2, 3]
    assert fresh["pulled_sources"] == []
    src = {s["n"]: s for s in out["sources"]}
    assert src[1]["retrieval"] == "computed-at-pack-time"
    assert src[3]["retrieval"] == "config"


def test_verify_decline_no_longer_leaks_fs_sections(log):
    v = verify.groundedness("draft", "0000000000000000")
    log("OUTPUT", str(v.get("available_packs")))
    assert v["status"] == "declined"
    assert "required_sections" not in v
    assert "food-security" in v["available_packs"]


def test_nothing_in_the_gate_imports_a_pack(log):
    """The gate takes what it needs of a pack from the pack's registry row, so a built-in pack
    and a contributed one are gated alike."""
    found = []
    for path in sorted(Path(verify.__file__).parent.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            names = [a.name for a in node.names] if isinstance(node, (ast.Import, ast.ImportFrom)) else []
            if isinstance(node, ast.ImportFrom):
                base = importlib.util.resolve_name("." * node.level + (node.module or ""), "app.gate")
                names = [f"{base}.{n}" for n in names]
            found += [f"{path.name}:{node.lineno} {n}" for n in names if f"{n}.".startswith("app.packs.")]
    log("OUTPUT", found)
    assert found == []


def test_the_checker_has_no_default_sections(log):
    """A caller that forgets its pack's sections fails, rather than being held to food security's."""
    with pytest.raises(TypeError):
        grounded.check_grounded("It reads 42 units [1].", [{"n": 1, "text": "42 units"}])


@pytest.mark.parametrize("name", [None, *packs.available()])
def test_a_pack_stored_without_sections_is_held_to_its_rows(name, log):
    """Packs stored before 2026-08-27 carry no sections; food security's composition stores no name."""
    pack_id = store.save_pack({"citations": [{"n": 1, "text": "42 units"}], "gaps": [],
                               **({"pack": name} if name else {})})
    out = verify.groundedness("It reads 42 units [1].", pack_id)
    log("OUTPUT", out["missing_sections"])
    assert out["missing_sections"] == out["required_sections"] \
        == packs.PACKS[name or "food-security"]["sections"]()


def test_a_pack_stored_with_empty_sections_is_declined(log):
    """Empty is a storage fault, never a pack that requires nothing."""
    pack_id = store.save_pack({"pack": "risk", "citations": [{"n": 1, "text": "42 units"}],
                               "required_sections": []})
    out = verify.groundedness("It reads 42 units [1].", pack_id)
    log("OUTPUT", out["note"])
    assert out["status"] == "declined" and "EMPTY required_sections" in out["note"]


@pytest.mark.parametrize("name", [None, "food-security"])
def test_a_draft_that_writes_past_food_securitys_gap_is_warned_about(name, log):
    """The pack says when no document covers the country asked for. A draft that goes on about it
    without saying so passes with a warning; one that says so gets none."""
    pack_id = store.save_pack({
        "citations": [{"n": 1, "text": "Maize was planted late."}], "required_sections": ["## A"],
        "gaps": ["NO DOCUMENT IN THE LIBRARY IS ABOUT ETHIOPIA. Its closest matches are about Kenya."],
        **({"pack": name} if name else {})})
    out = verify.groundedness("## A\n\nMaize was planted late in Ethiopia [1].", pack_id)
    log("OUTPUT", out["warnings"])
    assert out["passed"] is True and "no document about Ethiopia" in out["gaps_not_acknowledged"][0]
    assert out["warnings"] == [f"claim about an uncovered target: {out['gaps_not_acknowledged'][0]}"]
    said = verify.groundedness("## A\n\nNo document covers Ethiopia. Maize was planted late [1].", pack_id)
    assert said["gaps_not_acknowledged"] == said["warnings"] == []


def test_any_packs_row_can_check_its_own_gaps(toy_pack, monkeypatch, log):
    """Its warnings reach the reply and the receipt, and the draft still passes."""
    monkeypatch.setitem(packs.PACKS[toy_pack], "unacknowledged_gaps",
                        lambda draft, gaps: [g for g in gaps if g not in draft])
    p = assemble.assemble(pack=toy_pack, place="siteA")
    out = publish.answer(p["pack_id"], "## Reading\n\nIt reads 42 units [1].\n\n## Caveats\n\nIt read "
                                       "40 units before [2].", question="toy site check")
    log("OUTPUT", out["warnings"])
    assert out["passed"] is True
    assert out["warnings"] == record.record(receipt_id=out["receipt_id"])["warnings"] \
        == ["claim about an uncovered target: no toy corpus exists"]


def test_a_climate_index_cited_by_another_pack_keeps_its_warning(log):
    """The words come with the feed, in its contributor's notes, whichever pack the feed is bound to."""
    pack_id = store.save_pack({"pack": "risk", "gaps": [], "required_sections": ["## A"], "citations": [
        {"n": 1, "text": "Nino 1+2 is warm. Contributor guidance: Driver signal only: a Pacific index."}]})
    out = verify.groundedness("## A\n\nFlooding will follow in Battambang [1].", pack_id)
    log("OUTPUT", out["warnings"])
    assert out["passed"] is True
    assert [c["cites"] for c in out["local_claims_on_driver_evidence"]] == [[1]]


def test_legacy_packs_without_retrieval_still_classify(log):
    """Packs minted before 2026-08-27 have no retrieval field — the kind-tuple
    fallback must keep their receipts honest."""
    pid = store.save_pack({"pack": "food-security", "country": "Kenya",
                           "crop": "maize", "citations": [
                               {"n": 1, "kind": "index", "source": "NOAA"},
                               {"n": 2, "kind": "document", "source": "FEWS"}],
                           "gaps": [], "required_sections": ["## A"]})
    r = record.record(pack_id=pid, question="q")
    log("OUTPUT", str(r["evidence_freshness"]["pulled_sources"]))
    assert r["evidence_freshness"]["pulled_sources"] == [1]
    assert r["evidence_freshness"]["archived_sources"] == [2]


def test_every_pack_gets_a_manifest_resource(log):
    from app.mcp.server import mcp
    uris = [str(r.uri) for r in asyncio.run(mcp.list_resources())]
    log("OUTPUT", str([u for u in uris if "/pack/" in u]))
    for pid in packs.available():
        assert f"servirplatform://pack/{pid}" in uris


def test_assemble_description_names_every_pack(log):
    from app.mcp import registry
    d = registry.describe_assemble()
    for pid, spec in packs.PACKS.items():
        assert pid in d, pid
        for k in spec["target_keys"]:
            assert k in d
    log("CHECK", "all packs and target params advertised")
