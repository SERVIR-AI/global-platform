"""The DOMAIN PACK registry — the seam that makes the second pack rows, not code.

ARCHITECTURE §2/§3: a new pack must add ZERO tools. Until now that was true for
feeds, adapters and compositions but false for the loop itself: `assemble_pack`
imported food_security.synthesis directly, so the assembler WAS the food-security
assembler. This registry is the fix: a pack is a row holding its gatherer, its
output contract (required_sections), its target schema and its manifest — and
assemble dispatches on the row.

Gatherers are LATE-BOUND (imported inside the function) because the domain modules
pull in llm/embedding dependencies that must not load just to read the registry —
same discipline as registry.pack_manifest's local import.
"""

from __future__ import annotations

import logging
from pathlib import Path

from . import budget

log = logging.getLogger(__name__)


def _gather_food_security(target: dict, focus: str, trace: list,
                          extras: dict) -> tuple[list, list, dict]:
    from ..packs.food_security import synthesis
    parsed = {"country": target.get("country", ""), "crop": target.get("crop", ""),
              "focus": focus}
    return synthesis.gather_evidence(
        parsed, trace,
        calendar_override=extras.get("override"),
        calendar_target=(extras.get("override_country"), extras.get("override_crop")))


def _fs_sections() -> list[str]:
    from ..packs.food_security import synthesis
    return list(synthesis.SECTIONS)


def _fs_unacknowledged_gaps(draft: str, gaps: list | None) -> list[str]:
    from ..packs.food_security import synthesis
    return synthesis.unacknowledged_gaps(draft, gaps)


def _gather_risk(target: dict, focus: str, trace: list,
                 extras: dict) -> tuple[list, list, dict]:
    from ..packs.risk import synthesis as risk_synthesis
    return risk_synthesis.gather_risk_evidence(target, focus, trace, extras)


def _risk_sections() -> list[str]:
    from ..packs.risk import synthesis as risk_synthesis
    return list(risk_synthesis.SECTIONS)


def corpus_state(name: str) -> dict:
    """Real state of a pack's document library, not a literal. Every pack's corpus
    is named, starts empty and fills by contribution."""
    try:
        from ..rag.store import Corpus
        docs = Corpus(name).documents()
    except Exception as exc:
        return {"status": "unavailable", "name": name,
                "reason": f"{type(exc).__name__}: {exc}"}
    if not docs:
        return {"status": "empty", "name": name, "documents": 0,
                "note": ("the library exists and accepts contributions; nothing has been "
                         "contributed yet, so no publication can be cited alongside the "
                         "computed numbers")}
    return {"status": "available", "name": name, "documents": len(docs)}


def _risk_corpus_state() -> dict:
    return corpus_state("risk")


def _gather_land_cover(target: dict, focus: str, trace: list,
                       extras: dict) -> tuple[list, list, dict]:
    from ..packs.land_cover import synthesis
    return synthesis.gather_land_cover_evidence(target, focus, trace, extras)


def _lc_sections() -> list[str]:
    from ..packs.land_cover import synthesis
    return list(synthesis.SECTIONS)


def _lc_manifest() -> dict:
    from ..packs.land_cover import synthesis
    return synthesis.manifest()


def _is_synthetic(row: dict) -> bool:
    """A demonstration layer, by its own declaration."""
    blob = " ".join(str(row.get(k) or "") for k in
                    ("title", "description", "source")).lower()
    return "synthetic" in blob or "demonstration layer" in blob


def text(spec: dict, key: str) -> str:
    """A pack row's text field, which may be a callable that reads live state —
    the catalog, the registry, the library — so the sentence a consumer model
    routes on names what the platform holds TODAY, not what it held the day the
    row was typed. Hand-typed summaries never advertised the seven return-period
    flood layers, flash flood, a contributed hazard, or any country a hub added
    documents for."""
    v = spec.get(key)
    if callable(v):
        try:
            return str(v() or "")
        except Exception:
            return ""
    return str(v or "")


def _risk_hazard_words() -> str:
    words = _risk_hazards()
    return budget.names(words, more="more hazards", rank=budget.ROUTE) if words else "mapped hazards"


@budget.once
def _risk_hazards() -> list[str]:
    """The hazards the catalog serves, in words: return-period floods collapsed to
    one clause, synthetic demonstration layers left out."""
    import re
    from ..geo import tiffs
    try:
        cat = tiffs.catalog()
    except Exception:
        return []
    stems, rps = [], []
    for k, row in cat.items():
        if not k.startswith("hazard_") or (row or {}).get("internal") or _is_synthetic(row or {}):
            continue
        stem = k[len("hazard_"):]
        m = re.match(r"^(.*)_rp(\d+)$", stem)
        if m:
            rps.append((_hazard_word(m.group(1), row), int(m.group(2))))
            continue
        word = _hazard_word(stem, row)
        if word not in stems:
            stems.append(word)
    words = list(stems)
    by_base: dict = {}
    for base, n in rps:
        by_base.setdefault(base, []).append(n)
    for base, ns in by_base.items():
        words.append(f"{base} at {min(ns)}- to {max(ns)}-year return periods" if min(ns) != max(ns)
                     else f"{base} at a {ns[0]}-year return period")
    return words


def _hazard_word(stem: str, row) -> str:
    """A hazard layer's stem in words: a place-qualified stem keeps the words its title has and
    says its row's countries once ('earthquake_taiwan' -> 'earthquake (Taiwan)', 'cr_flood' titled
    'Flood depth' -> 'flood (Costa Rica)')."""
    import re
    words = [w for w in stem.split("_") if w]
    if len(words) < 2:
        return stem
    row = row or {}
    cs = [str(c) for c in (row.get("countries") or []) if str(c).strip()]
    title = str(row.get("title") or "").casefold()
    plain = [w for w in words if w.casefold() not in {c.casefold() for c in cs}] or words
    kept = [w for w in plain if re.search(rf"(?<![a-z]){re.escape(w.casefold())}(?![a-z])", title)]
    return " ".join(kept or plain) + (f" ({', '.join(cs)})" if cs else "")


@budget.once
def risk_coverage() -> dict:
    """Where the risk pack's hazard maps reach, from the catalog — never a typed
    region: {layer: {title, bounds [w, s, e, n] or None, countries}}. Bounds are the
    row's declared extent or bbox, else the file's own header when it is on this
    server; a layer with neither is unknown, not global."""
    from ..geo import stacks, tiffs
    try:
        cat = tiffs.catalog()
    except Exception:
        return {}
    out = {}
    for k, row in cat.items():
        if not k.startswith("hazard_") or (row or {}).get("kind") == "stack":
            continue
        row = row or {}
        try:
            bounds = stacks.bounds(k, row, cat)
        except Exception:
            bounds = None
        out[k] = {"title": row.get("title") or k, "bounds": bounds,
                  "countries": [str(c) for c in (row.get("countries") or []) if str(c).strip()]}
    return out


def _in_risk_region(entry: dict, cov: dict) -> bool:
    """Is a contributed point layer inside the region the risk pack's hazard maps
    cover? Its box's centre must lie in one of their boxes, or its declared countries
    among theirs. A layer that can be placed nowhere stays listed, as before."""
    boxes = [c["bounds"] for c in cov.values() if c.get("bounds")]
    countries = sorted({x for c in cov.values() for x in c.get("countries") or []})
    bbox = entry.get("bbox")
    if boxes and isinstance(bbox, (list, tuple)) and len(bbox) == 4:
        cx, cy = (bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2
        if any(b[0] <= cx <= b[2] and b[1] <= cy <= b[3] for b in boxes):
            return True
        if not countries:
            return False
    declared = [str(c) for c in (entry.get("countries") or []) if str(c).strip()]
    if declared and countries:
        from ..geo import vectors
        return any(vectors.country_matches(countries, c) for c in declared)
    return not boxes or not isinstance(bbox, (list, tuple))


def _risk_builtin_assets() -> list[str]:
    """People when a count grid is landed, then the built-in OSM classes."""
    from ..geo import ingest, tiffs
    try:
        people = any(k.startswith("population_") for k in tiffs.catalog())
    except Exception:
        people = False
    return (["people"] if people else []) + list(ingest.ASSET_LAYERS)


@budget.once
def _risk_assets() -> list[str]:
    """What can be counted under a hazard: the built-in assets, and every contributed point
    layer inside the region the hazard maps cover, by its title. A Costa Rica occurrence
    layer was being offered as a hazard-exposure asset for Southeast Asia."""
    from ..geo import registry as geo_registry, vectors
    words = _risk_builtin_assets()
    try:
        vis = vectors.visible()
        cov = risk_coverage()
        for layer in geo_registry.countable():
            if layer in vis and _in_risk_region(vis[layer], cov):
                words.append(str(vis[layer].get("title") or layer).lower())
    except Exception:
        pass
    return words


def _risk_asset_words() -> str:
    """The built-in assets always; the contributed ones as fit() has room (budget.LIST)."""
    return budget.names(_risk_assets(), last=" and ", more="more asset layers",
                        keep=len(_risk_builtin_assets()))


def _risk_where() -> str:
    return budget.names(_risk_places(), sep="; ", more="more regions", rank=budget.PLACE)


@budget.once
def _risk_places() -> list[str]:
    """Where the risk pack's hazard maps reach, in words, from risk_coverage(): each
    map's declared countries; else the region its title's brackets open with when
    other maps' titles share it ('Flood hazard (Southeast Asia)', '10-year flood
    hazard (Southeast Asia, JRC)') — one title alone may bracket its producer or its
    cell size; else its box. Each place once. It used to be typed 'Southeast Asia',
    and stayed so when a hub's hazard map of another region landed."""
    import re
    from ..geo import tiffs
    try:
        cov, cat = risk_coverage(), tiffs.catalog()
    except Exception:
        return []

    def bracket(title):
        m = re.search(r"\(([^()]+)\)\s*$", str(title or ""))
        part = m.group(1).split(",")[0].strip() if m else ""
        return "" if re.search(r"\d", part) else part

    maps = [(c, bracket(c.get("title"))) for k, c in cov.items()
            if not ((cat.get(k) or {}).get("internal") or _is_synthetic(cat.get(k) or {}))]
    shared = {}
    for _c, b in maps:
        if b:
            shared[b] = shared.get(b, 0) + 1
    places = []
    for c, b in maps:
        box = c.get("bounds")
        where = (", ".join(c["countries"]) if c.get("countries") else
                 b if b and shared[b] > 1 else
                 f"lon {box[0]:.1f} to {box[2]:.1f}, lat {box[1]:.1f} to {box[3]:.1f}" if box else "")
        if where and where not in places:
            places.append(where)
    return places


def _risk_summary() -> str:
    where = _risk_where()
    return (f"HAZARD RISK — {_risk_asset_words()} exposed to a mapped hazard ({_risk_hazard_words()}) "
            + (f"for any place in {where}" if where else "where a hazard map in the catalog reaches")
            + ", plus vulnerability-weighted risk levels")


def _risk_covers() -> str:
    """Counts and a region, never a layer name: the connect-time opening is budgeted."""
    from ..geo import tiffs
    try:
        cov, cat = risk_coverage(), tiffs.catalog()
    except Exception:
        cov, cat = {}, {}
    maps = [k for k in cov if not ((cat.get(k) or {}).get("internal") or _is_synthetic(cat.get(k) or {}))]
    where = _risk_where()
    n_m, n_a = len(maps), len(_risk_assets())
    region = (f", {where}" if where and len(where) <= 60 else
              f", {where.count(';') + 1} regions" if where else "")
    return (f"{n_m} hazard map{'s' if n_m != 1 else ''}, "
            f"{n_a} asset layer{'s' if n_a != 1 else ''}{region}")


def _risk_keywords() -> str:
    """The hazards and where they are mapped first (what a question routes on), the assets after."""
    where = _risk_where()
    return (f"hazard exposure and risk in {_risk_hazard_words()} zones"
            + (f" ({where})" if where else "") + f": {_risk_asset_words()}")


def _fs_coverage() -> tuple[str, str]:
    """(crops, countries) in words from the library and the crop calendar (_fs_values): the same
    list start_here routes on, so a calendar crop is named before any document lands."""
    crops = budget.names(_fs_values("crops"), more="more crops", rank=budget.ROUTE) or "crop"
    where = (budget.names(_fs_values("countries"), last=" and ", more="more countries",
                          rank=budget.PLACE) or "the countries hubs contribute documents for")
    return crops, where


def _fs_summary() -> str:
    crops, where = _fs_coverage()
    return (f"FOOD SECURITY — {crops} outlooks for {where} and the climate drivers behind them "
            "(ENSO, IOD, live indices, a governed document library)")


def _fs_covers() -> str:
    """Counts only (countries, crops, documents) for the budgeted opening."""
    from . import registry
    try:
        c = registry.coverage()
    except Exception:
        c = {}
    try:
        docs = int(registry._corpus_summary().get("documents") or 0)
    except Exception:
        docs = 0
    n_c, n_k = len(c.get("countries") or []), len(c.get("crops") or [])
    return (f"{n_c} countr{'y' if n_c == 1 else 'ies'}, {n_k} crop{'' if n_k == 1 else 's'}"
            + (f", {docs} documents" if docs else ", no documents yet"))


def _fs_keywords() -> str:
    crops, where = _fs_coverage()
    return f"food security, {crops} outlooks, El Niño / ENSO and IOD drivers ({where})"


@budget.once
def _lc_classes() -> list[str]:
    """Every class name in the registered stacks' legends, each once, the most shared first
    (read once per rebuild: every render of a fitted text asks for it)."""
    try:
        from ..packs.land_cover.synthesis import _fold, landcover_stacks
        rows = landcover_stacks()
    except Exception:
        return []
    shared, named = {}, {}
    for row in rows.values():
        for _k, lab in sorted(((int(k), v) for k, v in (row.get("legend") or {}).items()),
                              key=lambda kv: kv[0]):
            f = _fold(str(lab))
            named.setdefault(f, str(lab).lower())
            shared[f] = shared.get(f, 0) + 1
    order = list(named)
    return [named[f] for f in sorted(named, key=lambda f: (-shared[f], order.index(f)))]


def _lc_stacks_words() -> tuple[str, str]:
    """(classes, where) from the registered stacks: the class names most stacks share,
    and each stack by title, span and class count, grouped by the countries its row
    declares — a contributed national mangrove stack names its country here the
    moment it lands. Every contributed legend run together read as one product's
    seventy classes."""
    try:
        from ..packs.land_cover.synthesis import landcover_stacks
        from ..geo import stacks as _stacks
        rows = landcover_stacks()
    except Exception:
        rows = {}
    if not rows:
        return "land-cover classes", "no land-cover stack is registered yet"
    groups = {}
    for sid, row in rows.items():
        n_leg = len(row.get("legend") or {})
        try:
            ys = _stacks.years(row)
            span = (f"{min(ys)}-{max(ys)}" if min(ys) != max(ys) else str(ys[0])) if ys else ""
        except Exception:
            span = ""
        title = str(row.get("title") or sid)
        n_cls = f"{n_leg} class{'' if n_leg == 1 else 'es'}"
        countries = ", ".join(str(c) for c in (row.get("countries") or []) if str(c).strip())
        groups.setdefault(countries, []).append(
            title + (f", {span}" if span and span not in title else "")
            + (f" ({n_cls})" if n_cls not in title else ""))
    ranked = _lc_classes()
    classes = ", ".join(ranked[:10]) + (
        " and the other classes of each stack's own legend" if len(ranked) > 10 else "")
    where = budget.names(((f"{c}: " if c else "") + ", ".join(titles) for c, titles in groups.items()),
                         sep="; ", more="more stacks", rank=budget.ROUTE)
    return classes, where


def _lc_where() -> list[str]:
    """Where the land-cover pack answers, from the registered stacks' declared
    countries (else their titles) — never a typed list."""
    try:
        from ..packs.land_cover.synthesis import landcover_stacks
        rows = landcover_stacks()
    except Exception:
        rows = {}
    out = []
    for sid, row in rows.items():
        countries = [str(c) for c in (row.get("countries") or []) if str(c).strip()]
        out.append(", ".join(countries) if countries else str(row.get("title") or sid))
    return out or ["no land-cover stack is registered yet"]


def _lc_summary() -> str:
    classes, where = _lc_stacks_words()
    return (f"LAND COVER — how much of a district, province, park or country is {classes} in a "
            f"mapped year; change and transitions between years; fire detections by class; "
            f"today over {where}")


def _lc_covers() -> str:
    """Counts only (stacks, classes, span, countries) for the budgeted opening."""
    try:
        from ..packs.land_cover.synthesis import _fold, landcover_stacks
        from ..geo import stacks as _stacks
        rows = landcover_stacks()
    except Exception:
        rows = {}
    if not rows:
        return "no land-cover stack registered yet"
    classes, years, countries = set(), [], set()
    for row in rows.values():
        classes.update(_fold(str(v)) for v in (row.get("legend") or {}).values())
        countries.update(str(c) for c in (row.get("countries") or []) if str(c).strip())
        try:
            years += [int(y) for y in _stacks.years(row)]
        except Exception:
            pass
    n = len(rows)
    return (f"{n} stack{'s' if n != 1 else ''}, {len(classes)} classes"
            + (f", {min(years)}-{max(years)}" if years else "")
            + (f", {len(countries)} countr{'y' if len(countries) == 1 else 'ies'}" if countries else ""))


# Words a product name never ends on once its years and sizes are gone ('masks 1985 and 2014').
_TRAILING = {"and", "or", "to", "of", "the", "for", "in", "on", "at", "by", "with", "from", "/",
             "-", "–", "—", "&", "+"}


def map_product(title: str, countries=()) -> str:
    """A map's product as a question names it: its title's first clause without its own
    countries, years, cell size or version ('MapBiomas Brazil 10 m land cover, Collection 4'
    -> 'MapBiomas land cover'), at most 48 chars, never ending on 'and'."""
    import re
    head = re.split(r"\s[—–-]\s|[(,;:\[]", str(title or ""), maxsplit=1)[0]
    for c in countries:
        head = re.sub(rf"(?<!\w){re.escape(str(c))}(?!\w)", " ", head, flags=re.IGNORECASE)
    head = re.sub(r"\b(?:19|20)\d\d(?:\s*[-–]\s*(?:19|20)?\d\d)?\b", " ", head)
    head = re.sub(r"\b\d+(?:\.\d+)?\s?k?m\b|\bv\d+(?:\.\d+)*\b", " ", head, flags=re.IGNORECASE)
    words = head.split()
    while len(" ".join(words)) > 48:
        words.pop()
    while words and words[-1].casefold() in _TRAILING:
        words.pop()
    return " ".join(words) or str(title or "")[:48]


def _brand(word: str) -> bool:
    """A word that names a product by itself: an acronym or coined name (MapBiomas, ESA,
    GWL_FCS30D), not a plain word ('Global', 'Mangrove')."""
    return any(ch.isupper() for ch in word[1:]) or any(ch.isdigit() or ch == "_" for ch in word)


def _family_groups(named: list[tuple[str, list[str]]]) -> list[tuple[str, list[int]]]:
    """[(product, its countries)] -> [(family, indices of its products)], broadest first: products
    sharing a coined first word (else their first two words) are one family, named by the words they
    all open with ('MapBiomas Collection 4.0', 'MapBiomas land cover' -> 'MapBiomas')."""
    fams: dict = {}                           # key -> [words, stacks, countries, first seen, members]
    for i, (name, cs) in enumerate(named):
        words = name.split()
        key = " ".join(w.casefold() for w in (words[:1] if _brand(words[0]) else words[:2]))
        f = fams.setdefault(key, [words, 0, [], len(fams), []])
        n = 0
        while n < min(len(f[0]), len(words)) and f[0][n].casefold() == words[n].casefold():
            n += 1
        f[0] = f[0][:n]
        f[1] += 1
        f[2] += [c for c in cs if c not in f[2]]
        f[4].append(i)
    out = []
    for words, _n, _cs, _i, members in sorted(fams.values(), key=lambda f: (-len(f[2]), -f[1], f[3])):
        while len(words) > 1 and words[-1].casefold() in _TRAILING:
            words = words[:-1]
        out.append((" ".join(words), members))
    return out


def _families(named: list[tuple[str, list[str]]]) -> list[str]:
    """One name per product family, the broadest first (_family_groups)."""
    return [name for name, _members in _family_groups(named)]


def _lc_maps() -> tuple[list[str], list[str]]:
    """(product families, countries) of the registered land-cover stacks, each once — what a
    land-cover question is routed on (budget.ROUTE, budget.PLACE): the family covering the most
    countries first; an untitled stack adds its countries, never its id."""
    try:
        from ..packs.land_cover.synthesis import landcover_stacks
        rows = landcover_stacks()
    except Exception:
        rows = {}
    named, countries = [], []
    for row in rows.values():
        cs = [str(c) for c in (row.get("countries") or []) if str(c).strip()]
        if str(row.get("title") or "").strip():
            named.append((map_product(row["title"], cs), cs))
        countries += [c for c in cs if c not in countries]
    return _families(named), countries


def _lc_keywords() -> str:
    """'subjects from the maps <products> (<countries>): <classes>' — the routing head before the
    colon, the classes (budget.LIST, counted before the maps are) after it."""
    classes = budget.names(_lc_classes(), more="more classes", keep=3) or "land-cover classes"
    products, countries = _lc_maps()
    maps = budget.names(products, more="more maps", rank=budget.ROUTE)
    where = budget.names(countries, more="more countries", rank=budget.PLACE)
    subj = "land cover, land-cover change, deforestation and forest gain, fire detections"
    head = (f"{subj} from the maps {maps}" + (f" ({where})" if where else "") if maps else
            f"{subj} from maps over {where}" if where else
            f"{subj} (no land-cover stack is registered yet)")
    return f"{head}: {classes}"


def span(years) -> str:
    """'1990-2025', '2021', or '' for no years."""
    ys = sorted(int(y) for y in years or ())
    return (f"{ys[0]}-{ys[-1]}" if len(ys) > 1 else str(ys[0])) if ys else ""


@budget.once
def _lc_stack_choices() -> list[dict]:
    """Each registered land-cover stack as `stack` takes it (a `choices` row): the words a
    question names it by (its product family, its product), countries, years, extent, and the
    `classes` its legend then takes."""
    try:
        from ..packs.land_cover.synthesis import landcover_stacks
        from ..geo import stacks as _stacks
        rows = landcover_stacks()
    except Exception:
        rows = {}
    out, named = [], []
    for sid, row in rows.items():
        cs = [str(c) for c in (row.get("countries") or []) if str(c).strip()]
        title = str(row.get("title") or "").strip()
        try:
            ys = sorted(int(y) for y in _stacks.years(row))
        except Exception:
            ys = []
        try:
            box = _stacks.bounds(sid, row)
        except Exception:
            box = None
        product = map_product(title, cs) if title else ""
        if product:
            named.append(((product, cs), len(out)))
        out.append({"value": sid, "product": product, "names": [product] if product else [],
                    "words": title, "countries": cs, "years": ys, "bbox": box,
                    "contributed": bool(row.get("contributed")),
                    "values": {"classes": [str(v) for v in (row.get("legend") or {}).values()]}})
    for family, members in _family_groups([p for p, _i in named]):
        for m in members:
            row = out[named[m][1]]
            if family.casefold() != row["product"].casefold():
                row["names"].insert(0, family)
    return out


def _lc_stack_values() -> str:
    """Each registered stack as `stack` takes it, with its product, countries and years, the
    contributed ones newest first (budget.LIST: counted past what fits, so the stack landed last is
    never the one counted away; every one is in the coverage section)."""
    said, rows = [], _lc_stack_choices()
    for c in [c for c in reversed(rows) if c.get("contributed")] + [c for c in rows if not c.get("contributed")]:
        parts = [p for p in (c["product"], ", ".join(c["countries"]), span(c["years"])) if p]
        said.append(f"{c['value']} ({'; '.join(parts)})" if parts else c["value"])
    if not said:
        return ""
    return "registered stacks: " + budget.names(
        said, sep=", ", more="more stacks (platform_capabilities(section='coverage'))",
        counted="{n} stacks (platform_capabilities(section='coverage'))")


@budget.once
def _risk_hazard_choices() -> list[dict]:
    """Each hazard map the catalog serves as `hazard` takes it (its stem), named by its hazard
    words and, for a return period, 'N-year <hazard>'; synthetic demonstration layers left out."""
    import re
    from ..geo import tiffs
    try:
        cat, cov = tiffs.catalog(), risk_coverage()
    except Exception:
        return []
    out = []
    for k, row in cat.items():
        row = row or {}
        if (not k.startswith("hazard_") or row.get("internal") or row.get("kind") == "stack"
                or _is_synthetic(row)):
            continue
        stem = k[len("hazard_"):]
        m = re.match(r"^(.*)_rp(\d+)$", stem)
        word = _hazard_word(m.group(1) if m else stem, row)
        plain = re.sub(r"\s*\([^()]*\)$", "", word)
        rp = m.group(2) if m else None
        c = cov.get(k) or {}
        out.append({"value": stem,
                    "product": word + (f" at a {rp}-year return period" if rp else ""),
                    "names": [plain] + ([f"{rp}-year {plain}", f"1-in-{rp}"] if rp else []),
                    "words": str(row.get("title") or ""), "countries": list(c.get("countries") or []),
                    "bbox": c.get("bounds")})
    return out


@budget.once
def _fs_values(key: str) -> list[str]:
    """The food-security library's crops or countries and the calendar's, each once."""
    from . import registry
    try:
        said = list(registry.coverage().get(key) or [])
    except Exception:
        said = []
    try:
        from ..packs.food_security import calendar
        cal = calendar.load() or {}
        more = ([str(c) for c in cal] if key == "countries" else
                [str(k) for crops in cal.values() for k in (crops or {})])
    except Exception:
        more = []
    seen = {s.casefold() for s in said}
    for v in more:
        v = v.replace("_", " ")
        if v.casefold() not in seen:
            seen.add(v.casefold())
            said.append(v.title() if key == "countries" and v.islower() else v)
    return said


def _fs_choices(key: str) -> list[dict]:
    return [{"value": v, "product": v, "names": [v],
             "countries": [v] if key == "countries" else []} for v in _fs_values(key)]


def target_shapes(sep: str = " | ") -> str:
    """'country+crop | place+hazard | place+year' — generated from every pack's
    required target keys, so a fourth pack appears without an edit."""
    parts = []
    for _pid, sp in PACKS.items():          # declaration order: the order the packs introduce themselves
        req = [k for k in sp["target_keys"] if k not in sp.get("optional_keys", ())]
        parts.append("+".join(req))
    return sep.join(parts)


def target_shapes_long() -> str:
    """'food security: country + crop; risk: place + hazard; land cover: place + year
    [+ year_to, classes, stack]' — generated."""
    parts = []
    for _pid, sp in PACKS.items():
        req = [k for k in sp["target_keys"] if k not in sp.get("optional_keys", ())]
        opt = [k for k in sp["target_keys"] if k in sp.get("optional_keys", ())]
        parts.append(f"{sp.get('display_name', _pid).replace(' Platform', '').lower()}: "
                     + " + ".join(req) + (f" [+ {', '.join(opt)}]" if opt else ""))
    return "; ".join(parts)


def _vulnerability_coverage_line() -> str:
    """How much of the regional indicator scheme the recipes in force represent —
    read from the recipe, so a hub's wider recipe changes this sentence."""
    from ..geo import combine
    try:
        recipes = combine._recipe().get("weights") or {}
        layers = sorted({l for w in recipes.values() for l in (w or {})})
        covered, absent, _outside = combine.families_covered({l: 1 for l in layers})
        n = len(combine.indicator_families())
        return (f"vulnerability recipes use {len(layers)} layer(s) across hazards, representing "
                f"{len(covered)} of the {n} indicator families the regional scheme names"
                + (f" (absent: {', '.join(absent)})" if absent else ""))
    except Exception as exc:
        return f"vulnerability coverage could not be read from the recipe ({type(exc).__name__})"


def _risk_manifest() -> dict:
    """Honest v0: what the risk pack ships and what it does not. Real state where
    derivable, gaps declared in one place."""
    from ..geo import tiffs
    cat = tiffs.catalog()
    all_hazards = sorted(k.removeprefix("hazard_") for k in cat if k.startswith("hazard_"))
    # A synthetic demonstration layer must not sit in a hazard MENU looking like a
    # mapped hazard. Its own description says "SYNTHETIC DEMONSTRATION LAYER — not a
    # scientific product", but a consumer reading a list of names cannot see that:
    # UAT caught a brief offering `heatdays` to an air-quality officer as one of
    # "all 16 mapped hazards" for their city.
    synthetic = {h for h in all_hazards if _is_synthetic(cat.get(f"hazard_{h}") or {})}
    hazards = [h for h in all_hazards if h not in synthetic]
    return {
        "id": "risk", "display_name": "Risk Platform", "version": "v0",
        "profile": "v0 — hazard exposure, vulnerability-weighted risk levels, and a "
                   "document library that starts empty and grows by contribution",
        "built_for": "asset exposure to a mapped hazard for one place, replayable",
        "output_contract": {
            "required_sections": _risk_sections(),
            "gate": "verify_groundedness — same blocking rules as every pack",
            "receipt": "record_receipt / publish_answer — pack carries the map viz",
        },
        "sources": {
            "corpus": _risk_corpus_state(),
            "rasters": {"status": "available", "hazards": hazards,
                        **({"demonstration_only": sorted(synthetic),
                            "demonstration_note": (
                                "synthetic layers built to exercise the contribution "
                                "gate. They are NOT scientific products and are not "
                                "offered as hazards; naming one explicitly still "
                                "works and the brief says what it is.")}
                           if synthetic else {}),
                        "note": ("only hazard_flood states lineage (ADPC, derived "
                                 "from JRC GLOFAS v2.1); vintages/licences are "
                                 "unrecorded for all — declared in every pack")},
            "assets": {"status": "available", "source": "OSM via Overpass",
                       "note": "no retrieval date recorded in the AOI bundle"},
        },
        "target": {"place": "geocodable place name", "hazard": "one of: " + ", ".join(hazards),
                   "min_severity": "optional, 1-5, default 1"},
        "gaps": [
            "L1 precomputed risk layers exist in the catalog but are not offered here",
            _vulnerability_coverage_line(),
            "raster vintages/licences unrecorded for the layers that predate the "
            "contribution gate",
            "BYOD uploads are session-scoped and cannot enter a pack",
        ],
        "compositions": {"risk.brief": "available via compose_run — the platform "
                                        "LLM parses, drafts and gates server-side; "
                                        "or run the assemble -> publish_answer "
                                        "loop with your own model"},
    }


# id -> the pack row. `target_keys` name the assemble_pack parameters that select
# this pack; `build_target` validates them into the generic target dict every
# downstream consumer (record, publish, embeds) reads instead of country/crop.
# `choices` {key: callable -> [{value, product, names, words, countries, years, bbox, values}]}:
# a key's values as data, each with the words a question names it by (start_here routes on them).
# `unacknowledged_gaps` (draft, gaps) -> [sentence]: the declared gaps a draft writes past, told by
# the pack that words them; the gate warns with each and never blocks on one. Optional.
PACKS: dict[str, dict] = {
    "food-security": {
        "display_name": "Food Security Platform",
        "version": "v0",
        "target_keys": ("country", "crop"),
        "target_doc": {"country": "country name", "crop": "crop name"},
        "gather": _gather_food_security,
        "sections": _fs_sections,
        "unacknowledged_gaps": _fs_unacknowledged_gaps,
        "corpus": "food-security",
        "cites_sources": ("feeds", "tables"),
        "summary": lambda: _fs_summary(),
        "covers": lambda: _fs_covers(),
        "audience": "food-security analysts, hub teams and ministry advisors deciding whether to act months ahead",
        "keywords": lambda: _fs_keywords(),
        # what assemble_pack is used for with this pack, said in its description's routing lead
        "use_for": "crop outlooks and the climate drivers behind them",
        # a target key's values, each with the words a question names it by (start_here)
        "choices": {"crop": lambda: _fs_choices("crops"), "country": lambda: _fs_choices("countries")},
        "default_focus": lambda t: f"{t.get('country', '')} {t.get('crop', '')}".strip(),
        "doctor_target": {"country": "kenya", "crop": "maize"},
        # receipt components whose lanes fit this pack's evidence (record.render_with offers them)
        "components": ("provenance_graph",),
    },
    "risk": {
        "display_name": "Risk Platform",
        "version": "v0",
        "target_keys": ("place", "hazard"),
        "target_doc": {"place": "geocodable place name",
                       "hazard": "hazard name, e.g. flood, fire, drought"},
        "gather": _gather_risk,
        "sections": _risk_sections,
        # Domain packs are meant to be parallel. Food security accepts documents and
        # risk did not, purely because this field said None — not for want of data or
        # any technical limit. Named, so the same contribution path works for both.
        "corpus": "risk",
        "manifest": _risk_manifest,
        "cites_sources": ("feeds", "tables"),
        "summary": lambda: _risk_summary(),
        "covers": lambda: _risk_covers(),
        "audience": "disaster-risk and preparedness planners and the hubs that support them",
        "keywords": lambda: _risk_keywords(),
        "use_for": "people and assets exposed to a hazard, and their risk levels",
        "choices": {"hazard": lambda: _risk_hazard_choices()},
        "default_focus": lambda t: f"{t.get('hazard', '')} exposure in {t.get('place', '')}".strip(),
        "default_layers_doc": "its recipe's vulnerability layers",
        "doctor_target": {"place": "battambang", "hazard": "flood"},
    },
    "land-cover": {
        "display_name": "Land Cover Platform",
        "version": "v0",
        # `year` is required: without it a bare `place` would satisfy this pack too
        # and every risk call without a hazard would become ambiguous.
        "target_keys": ("place", "year", "year_to", "classes", "stack"),
        "optional_keys": ("year_to", "classes", "stack"),
        # ...but a caller's polygon stands in for a place, and a call that only measures
        # contributed vectors or layers needs no map year (build_target reads this).
        "satisfied_by": {"place": ("geometry",), "year": ("vectors", "layers")},
        "target_doc": {"place": "district, province or park name inside a registered "
                                "land-cover stack's footprint (or pass geometry; place is then its label)",
                       "year": "a mapped year, e.g. 2022 — may be left out when the call only "
                               "measures vectors=[...] or layers=[...]; outside every stack such "
                               "a call still answers, for the area alone",
                       "year_to": "optional later year — adds change and transitions between the two "
                                  "years ('since 2020': year=2020, year_to=the stack's latest year)",
                       "classes": "optional class names to detail, e.g. [\"Forest\"]",
                       "stack": "optional: which registered stack to read when more than one "
                                "covers the place (the pack names the alternatives in its gaps); a "
                                "question naming a product ('according to ...') is read from that "
                                "product's stack"},
        # a target key's accepted values, derived, appended to its parameter's description
        "target_values": {"stack": lambda: _lc_stack_values()},
        "choices": {"stack": lambda: _lc_stack_choices()},
        "gather": _gather_land_cover,
        "sections": _lc_sections,
        "corpus": "land-cover",
        # Contributed TABLES bound to this pack are read: one whose columns map
        # `class` and `factor` is applied to the class areas (and loss/gain) the
        # pack counts — carbon per hectare, a value per hectare, any per-hectare
        # coefficient — and cited with the arithmetic shown. Any other table bound
        # here is cited as context.
        "cites_sources": ("tables",),
        "manifest": _lc_manifest,
        "summary": lambda: _lc_summary(),
        "covers": lambda: _lc_covers(),
        "audience": "foresters, land-use and conservation planners, and the hubs that map land cover",
        "keywords": lambda: _lc_keywords(),
        "use_for": "class areas, and change and transitions between years from the maps (which "
                   "class became which)",
        "subjects": ["land cover by class", "forest, cropland, grassland and built-up change "
                     "between mapped years"],
        "where": _lc_where,
        "default_focus": lambda t: (f"land cover of {t.get('place') or 'the area you supplied'}"
                                    + (f" in {t['year']}" if t.get("year") else "")
                                    + (f" against {t['year_to']}" if t.get("year_to") else "")).strip(),
        "doctor_target": {"place": "Bagmati Province, Nepal", "year": "2022"},
        "default_layers_doc": "the year maps its class areas are counted from",
        # read by the layer step's per-class split (stats `_class_grid`) and said in
        # assemble_pack's text
        "class_split_doc": "the year map its class areas are counted from, the later year "
                           "with year_to",
        "usage_notes": lambda: _lc_usage_notes(),
    },
}


def _lc_usage_notes() -> str:
    """The land-cover pack's guidance, from the stacks registered today: their cell
    sizes and whether any declares an accuracy — two sentences that were typed for
    the first stack and stayed wrong for every stack after it."""
    try:
        from ..packs.land_cover.synthesis import landcover_stacks, stack_cell_deg
        rows = landcover_stacks()
    except Exception:
        rows = {}
    cells, declared = [], []
    for sid, row in rows.items():
        px = stack_cell_deg(sid, row)          # the first year's file header — cheap, and true
        if px:
            cells.append(f"{round(float(px) * 111_320)} m")
        acc = str(row.get("accuracy") or "").strip()
        if acc and acc.lower() not in ("unstated", "unknown", "none"):
            declared.append(str(row.get("title") or sid))
    cell = ("Pixel counts of land-cover maps (cells of " + ", ".join(sorted(set(cells))) + ")"
            if cells else "Pixel counts of registered land-cover maps")
    acc = (f"Accuracy is declared by {len(declared)} stack(s) ({'; '.join(declared[:3])}) and "
           "stated in the pack's gaps; where a stack declares none, say so."
           if declared else "No stack declares an accuracy figure: say so.")
    return (f"{cell}, not a model. Quote the figures with their year and the mask the pack "
            "declares; change between two years includes classifier disagreement, so read "
            f"trends over several years. {acc}")

# Load errors from dropped-in pack modules, in the server's log at start-up and in the doctor —
# a broken contribution must be visible, never a silent absence or a dead server.
EXT_ERRORS: dict[str, str] = {}
# The contributed packs that loaded, by id, with their module's name; every other pack is built in.
EXT_PACKS: dict[str, str] = {}

# Where contributed packs were read from until 23 November 2026.
_OLD_EXT_FOLDER = Path(__file__).resolve().parents[1] / "packs_ext"


def _load_ext_packs() -> None:
    """Merge app.packs.packs_ext.<id> modules (each exporting SPEC) into PACKS.
    Contributed packs are droppable files, like declarative feeds. A module that
    fails to import or collides records an error and is skipped. The log names it,
    and each file still in the old folder."""
    import importlib
    import pkgutil

    for path in sorted(_OLD_EXT_FOLDER.glob("*.py")):
        if path.name != "__init__.py":
            log.warning("contributed pack not loaded: %s is in the old folder; move it to "
                        "app/packs/packs_ext and check its imports (runbook, section E)", path)
    try:
        from ..packs import packs_ext
    except ImportError:
        return
    for info in pkgutil.iter_modules(packs_ext.__path__):
        name = info.name
        try:
            mod = importlib.import_module(f"..packs.packs_ext.{name}", __package__)
            spec = getattr(mod, "SPEC", None)
            if not isinstance(spec, dict):
                EXT_ERRORS[name] = "module has no SPEC dict"
                continue
            pack_id = spec.get("id") or name
            if pack_id in PACKS:
                EXT_ERRORS[name] = (f"pack id {pack_id!r} collides with an existing "
                                    "pack — contributed packs cannot shadow")
                continue
            PACKS[pack_id] = {k: v for k, v in spec.items() if k != "id"}
            EXT_PACKS[pack_id] = name
        except Exception as exc:                    # never crash the server for one bad module
            EXT_ERRORS[name] = f"{type(exc).__name__}: {exc}"
    for name, why in EXT_ERRORS.items():
        log.warning("contributed pack not loaded: %s: %s", name, why)


_load_ext_packs()


def available() -> list[str]:
    return sorted(PACKS)


def pack_row(pack: dict) -> dict:
    """The registry row of a stored pack; {} when no registered pack has its name. One stored
    without a name is food security's: the first packs, and those its composition stores."""
    return PACKS.get(pack.get("pack") or "food-security") or {}


def infer(pack: str | None, **params) -> str | None:
    """Which pack does this call want? Explicit `pack` wins; otherwise the pack
    whose target params were supplied. Ambiguous or empty -> None (decline)."""
    if pack:
        return pack
    supplied = {k for k, v in params.items() if v}
    hits = [pid for pid, spec in PACKS.items()
            if supplied & set(spec["target_keys"])]
    if len(hits) > 1:
        # Packs may share a key (`place` serves risk and land cover). The call that
        # supplies every REQUIRED key of exactly one pack meant that pack; a call
        # that fully satisfies none, or several, stays ambiguous and declines.
        full = [pid for pid in hits
                if all(k in supplied for k in PACKS[pid]["target_keys"]
                       if k not in PACKS[pid].get("optional_keys", ()))]
        if len(full) == 1:
            return full[0]
    if len(hits) == 1:
        return hits[0]
    claimed = {k for spec in PACKS.values() for k in spec["target_keys"]}
    if supplied and not (supplied & claimed):
        return None                     # params no registered pack claims: say so
    if not hits and "food-security" in PACKS:
        return "food-security"          # historic default: bare calls meant FS
    return None


def build_target(pack_id: str, params: dict) -> tuple[dict | None, str | None]:
    """The generic target dict, or (None, reason) when required params are absent.
    A row's `satisfied_by` names the call params that may stand in for a required
    key — a geometry for a place, a vector or layer measure for a year — so a pack
    with an area answers for the caller's polygon without a label, and measures
    contributed layers without a map year it would not read."""
    spec = PACKS[pack_id]
    target = {k: params.get(k) for k in spec["target_keys"] if params.get(k)}
    alt = spec.get("satisfied_by") or {}
    missing = [k for k in spec["target_keys"] if not target.get(k)
               and k not in spec.get("optional_keys", ())
               and not any(params.get(a) not in (None, "", [], ()) for a in alt.get(k, ()))]
    if missing:
        return None, (f"pack {pack_id!r} needs "
                      + ", ".join(k + (f" (or {' / '.join(alt[k])})" if alt.get(k) else "")
                                  for k in missing)
                      + f" (target params: {', '.join(spec['target_keys'])})")
    return target, None


def gaps_citation(citations: list, gaps: list) -> dict:
    """Declared gaps as the pack's LAST numbered citation, so the what's-missing
    section has something real to cite. Models kept writing honest gap paragraphs
    the gate then blocked as uncited — the pack declared gaps as content but gave
    them no citable identity. ALWAYS present: a zero-gap pack still needs the
    entry, because "no gaps were identified" is itself a declaration a model will
    honestly write (observed blocking an FS draft) — and absence of declared gaps
    must never read as proof of completeness. Any numbers inside a gap statement
    ride the citation text, so the number-scan can verify them like any other
    evidence."""
    n = max((int(c.get("n") or 0) for c in citations), default=0) + 1
    text = ("Declared gaps in this evidence pack: "
            + " ".join(f"({i}) {g}" for i, g in enumerate(gaps, 1))
            if gaps else
            "No evidence gaps were declared at assembly time for this pack's "
            "scope. Absence of declared gaps is not a completeness guarantee.")
    return {"n": n, "kind": "gaps", "source": "platform pack assembly",
            "title": "declared evidence gaps", "text": text,
            "validation": "declared-by-platform", "retrieval": "config"}
