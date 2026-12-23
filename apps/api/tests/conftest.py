"""Shared fixtures: a hermetic AOI bundle (real geojson + a tiny flood raster) and a
stub OpenAI client, so the graph/store can be tested without network or an API key.
"""
import atexit
import json
import shutil
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import os

import pytest
from dotenv import dotenv_values

# OAuth must be OFF for the bulk of the suite: with GRP_OAUTH_ENABLED=1 (and a
# client id) the app mounts the SessionGate and every gated /api call 401s. The
# developer's .env may enable it, so scrub it here rather than depend on it.
# Tests that exercise OAuth build their own apps with explicit settings.
os.environ["GRP_OAUTH_ENABLED"] = "0"
os.environ.pop("GRP_AUTHKIT_CLIENT_ID", None)
# Auto-approve is ON by default in the product for now; the suite exercises the human
# review path (stage -> preview -> approve/reject) unless a test switches it on.
os.environ["GRP_AUTO_APPROVE"] = "0"
# The suite never uses the database the developer's .env names (GRP_STORE_URL); it runs on
# the Postgres server GRP_TEST_STORE_URL names, or on SQLite in a temporary folder.
os.environ["GRP_STORE_URL"] = ""
import rasterio
from rasterio.transform import from_bounds

from app.config import get_settings
from app import store

# The suite never writes the developer's store: its default file is swapped here for one in a
# temporary folder, before any test module is imported (some reach the store when they are).
# A test that points the store elsewhere, by `store._db_path` or `cache_dir`, keeps its own.
_SUITE_STORE = Path(tempfile.mkdtemp(prefix="grp-suite-store-")) / "grp.db"
atexit.register(shutil.rmtree, _SUITE_STORE.parent, True)
_default_path = store._db_path
_DEVELOPERS = _default_path()


def _suite_path() -> Path:
    path = _default_path()
    return _SUITE_STORE if path == _DEVELOPERS else path


store._db_path = _suite_path

# On Postgres the suite gets a database of its own on that server, dropped at the end, and each
# store file a test points at (store._db_path) is a schema there, so a test that asks for an
# empty store still gets one. Only the suite's own schema and the newest keep connections open.
# The server is GRP_TEST_STORE_URL from the environment, then from apps/api/.env, and when it is
# set in neither, the compose.yaml Postgres. Set it empty to run the suite on SQLite.
_TEST_SERVER = os.environ.get("GRP_TEST_STORE_URL", dotenv_values(Path(__file__).parents[1] / ".env").get(
    "GRP_TEST_STORE_URL", "postgresql://grp:grp@localhost:5432/grp")) or ""
os.environ["GRP_TEST_STORE_URL"] = _TEST_SERVER
if _TEST_SERVER:
    import psycopg
    from psycopg.conninfo import make_conninfo
    from app.store import db as store_db

    _SUITE_DB = f"grp_suite_{os.getpid()}"
    try:
        with psycopg.connect(_TEST_SERVER, autocommit=True, connect_timeout=5) as _con:
            _con.execute(f'DROP DATABASE IF EXISTS "{_SUITE_DB}"')
            _con.execute(f'CREATE DATABASE "{_SUITE_DB}"')
    except psycopg.OperationalError as exc:
        raise pytest.UsageError(
            "the suite runs on Postgres and the server GRP_TEST_STORE_URL names does not answer: start "
            f"it with `docker compose up -d db`, or set GRP_TEST_STORE_URL= (empty) to run on SQLite.\n{exc}"
        ) from None
    _SUITE_URL = make_conninfo(_TEST_SERVER, dbname=_SUITE_DB)
    _schemas: dict[Path, store_db.Postgres] = {}
    _making = threading.Lock()

    def _schema_for(path: Path) -> store_db.Postgres:
        with _making:
            found = _schemas.get(path)
            if found is None:
                name = f"store_{len(_schemas)}"
                with psycopg.connect(_SUITE_URL, autocommit=True) as con:
                    con.execute(f'CREATE SCHEMA "{name}"')
                for other, adapter in _schemas.items():
                    if other != _SUITE_STORE:
                        adapter.close()
                found = _schemas[path] = store_db.Postgres(
                    make_conninfo(_SUITE_URL, options=f"-c search_path={name}"),
                    store.MIGRATIONS / "postgres")
            return found

    store._db = lambda: _schema_for(store._db_path())

    @atexit.register
    def _drop_suite_database():
        for adapter in _schemas.values():
            adapter.close()
        with psycopg.connect(_TEST_SERVER, autocommit=True) as con:
            con.execute(f'DROP DATABASE IF EXISTS "{_SUITE_DB}" WITH (FORCE)')


@pytest.fixture
def aoi(tmp_path):
    """A 0..0.01° square with the left half (lon < 0.005) at flood severity 3.

    hospitals: 2 (1 in flood) | schools: 3 (1 in flood) | one road crossing both halves.
    """
    def write(name, features):
        path = tmp_path / f"{name}.geojson"
        path.write_text(json.dumps({"type": "FeatureCollection", "features": features}))
        return str(path)

    def point(lon, lat):
        return {"type": "Feature", "properties": {}, "geometry": {"type": "Point", "coordinates": [lon, lat]}}

    admin = [{"type": "Feature", "properties": {"name": "Testville"}, "geometry": {
        "type": "Polygon", "coordinates": [[[0, 0], [0.01, 0], [0.01, 0.01], [0, 0.01], [0, 0]]]}}]
    roads = [{"type": "Feature", "properties": {}, "geometry": {"type": "LineString", "coordinates": [
        [0.001, 0.005], [0.003, 0.005], [0.0049, 0.005], [0.007, 0.005], [0.009, 0.005]]}}]
    hospitals = [point(0.002, 0.005), point(0.008, 0.005)]            # 1 left (flood), 1 right (dry)
    schools = [point(0.003, 0.003), point(0.007, 0.007), point(0.009, 0.002)]  # 1 left, 2 right
    buildings = [point(0.002, 0.006), point(0.008, 0.006)]            # 1 left (flood), 1 right (dry)

    flood = tmp_path / "flood.tif"
    arr = np.zeros((10, 10), dtype="int16")
    arr[:, :5] = 3
    with rasterio.open(flood, "w", driver="GTiff", height=10, width=10, count=1, dtype="int16",
                       crs="EPSG:4326", transform=from_bounds(0, 0, 0.01, 0.01, 10, 10)) as dst:
        dst.write(arr, 1)

    return {"name": "Testville", "area_km2": 1, "counts": {},
            "admin": write("admin", admin), "roads": write("roads", roads),
            "hospitals": write("hospitals", hospitals), "schools": write("schools", schools),
            "buildings": write("buildings", buildings), "hazard_flood": str(flood)}


@pytest.fixture
def offline_source_rasters(monkeypatch, aoi, tmp_path):
    """For a test that points the risk gatherer at Testville: a source raster a download
    would have fetched is the area's flood grid instead, stored in the dtype the layer
    declares, in a raster cache of the test's own."""
    from app.geo import schema

    def download(id, output, quiet=True):
        layer = os.path.splitext(os.path.basename(output))[0]
        with rasterio.open(aoi["hazard_flood"]) as src:
            grid, profile = src.read(1), dict(src.profile)
        profile["dtype"] = (schema.schema_for(layer) or {}).get("dtype", profile["dtype"])
        with rasterio.open(output, "w", **profile) as dst:
            dst.write(grid.astype(profile["dtype"]), 1)

    monkeypatch.setattr(get_settings(), "tiffs_dir", tmp_path / "tiffs")
    monkeypatch.setattr("gdown.download", download)


class StubClient:
    """Mimics the slice of the OpenAI SDK the nodes use. `route_response` is either
    ("text", content) for a decline or ("tool", name, args) for a tool call; the
    finalize call echoes the tool result so the number is quoted (grounded)."""

    def __init__(self, route_response):
        self.route_response = route_response
        self.calls = 0
        self.chat = SimpleNamespace(completions=self)

    def create(self, model, messages, **kwargs):
        self.calls += 1
        usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5)
        if "tools" in kwargs:  # the route call
            kind = self.route_response[0]
            if kind == "text":
                msg = SimpleNamespace(content=self.route_response[1], tool_calls=None)
            else:
                _, name, args = self.route_response
                tc = SimpleNamespace(id="c1", type="function",
                                     function=SimpleNamespace(name=name, arguments=json.dumps(args)))
                msg = SimpleNamespace(content=None, tool_calls=[tc])
        else:  # the finalize call — echo the handed-over result (now plain content, no tool role)
            msg = SimpleNamespace(content=f"Result: {messages[-1]['content']}", tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=usage)


@pytest.fixture
def make_client():
    return StubClient


@pytest.fixture(autouse=True)
def _no_reverse_geocode(monkeypatch):
    """ensure_aoi asks Nominatim for an area's country once; the suite never does."""
    from app.geo import ingest
    monkeypatch.setattr(ingest, "_reverse_country", lambda lon, lat: None)


@pytest.fixture(autouse=True)
def _no_drive_download(monkeypatch):
    """A source raster missing from the cache is downloaded from Google Drive; the suite
    never does. A test that reaches for one fails here, not on the day Drive stops answering."""
    def refuse(id=None, output=None, **kwargs):
        pytest.fail(f"this test reached for Google Drive ({os.path.basename(str(output))}): ask "
                    "for the offline_source_rasters fixture, or give the test its own raster")

    monkeypatch.setattr("gdown.download", refuse)


@pytest.fixture(autouse=True)
def _isolate_methods(tmp_path, monkeypatch):
    """Contributed methods land in a per-test folder, never the repo's conf/methods."""
    from app.contrib import methods, staging
    monkeypatch.setattr(get_settings(), "methods_conf_dir", tmp_path / "methods")
    methods.reload()
    staging.STAGED_METHODS.clear()
    yield
    methods.reload()
    staging.STAGED_METHODS.clear()


@pytest.fixture(autouse=True)
def _staged_contributions_end_with_the_test():
    """The staged indexes are one per process: what a test stages is taken out again when it
    ends, so no later test's caller finds another test's waiting upload in its pack."""
    from app.contrib import staging
    indexes = {name: index for name, index in vars(staging).items()
               if name.startswith("STAGED_") and isinstance(index, dict)}
    before = {name: dict(index) for name, index in indexes.items()}
    yield
    for name, index in indexes.items():
        index.clear()
        index.update(before[name])


@pytest.fixture(autouse=True)
def _redirect_traces(tmp_path, monkeypatch):
    """Keep trace writes out of the repo's cache/ during tests."""
    monkeypatch.setattr(get_settings(), "traces_dir", tmp_path / "traces")


@pytest.fixture
def tif_writer(tmp_path):
    """Factory used across the BYOD tests: write a tiny real GeoTIFF and return its path."""
    def _write(data, *, crs="EPSG:4326", count=1, dtype="int16", nodata=None,
               bounds=(103.0, 13.0, 103.1, 13.1), name="t.tif"):
        h, w = data.shape
        path = tmp_path / name
        with rasterio.open(path, "w", driver="GTiff", height=h, width=w, count=count,
                           dtype=dtype, crs=crs, transform=from_bounds(*bounds, w, h),
                           nodata=nodata) as dst:
            for band in range(1, count + 1):
                dst.write(data.astype(dtype), band)
        return str(path)
    return _write


@pytest.fixture
def byod_env(tmp_path, monkeypatch):
    """Isolate BYOD state for a test: a tmp tiff cache + a cleared per-thread registry."""
    from app.geo import byod_registry
    monkeypatch.setattr(get_settings(), "tiffs_dir", tmp_path / "tiffs")
    byod_registry.clear()
    yield tmp_path / "tiffs"
    byod_registry.clear()


@pytest.fixture
def log(request):
    """Narrate a test (visible with `pytest -s`): its purpose, the calls it makes,
    and the outputs it gets. Use log("CALL", ...), log("OUTPUT", ...), log("CHECK", ...)."""
    why = " ".join((request.node.function.__doc__ or "").split())
    print(f"\n{'─' * 74}\nTEST   {request.node.name}\nWHY    {why}")

    def _log(kind, msg=""):
        print(f"  {kind:<8}{msg}")

    return _log


@pytest.fixture(autouse=True)
def _fetch_to_file_follows_fetch(monkeypatch):
    """Tests stub the network at fetch_policy.fetch (bytes). The raster path now streams
    with fetch_to_file; when a test has replaced fetch(), honour that stub there too."""
    from app.contrib import fetch_policy
    real_fetch, real_to_file = fetch_policy.fetch, fetch_policy.fetch_to_file

    def to_file(url, dest, max_bytes=None, deadline=None):
        if fetch_policy.fetch is not real_fetch:
            raw, name = fetch_policy.fetch(url, max_bytes)
            with open(dest, "wb") as f:
                f.write(raw)
            return len(raw), name
        return real_to_file(url, dest, max_bytes=max_bytes, deadline=deadline)

    monkeypatch.setattr(fetch_policy, "fetch_to_file", to_file)


@pytest.fixture(autouse=True)
def _fresh_feed_caches():
    """Each test starts with empty per-worker table and address-check caches: a verdict
    or a parsed table kept from another test's files must not answer for this one's."""
    from app.feeds import feeds
    feeds._TABLE_CACHE.clear()
    feeds._URL_CHECKS.clear()
    yield


@pytest.fixture(autouse=True)
def _connect_text_settles():
    """Each test is served connect-time text built under its own state: before and after it,
    a background rebuild in flight is waited for and the served text dropped (the server
    rebuilds it in line on the next request)."""
    import sys

    def settle():
        server = sys.modules.get("app.mcp.server")
        if server is not None:
            server.LIVE.wait()
            server.LIVE.invalidate()
    settle()
    yield
    settle()


@pytest.fixture(autouse=True)
def _fresh_authz_outage():
    """The store-outage flag is a ContextVar the server starts clean per request; a pytest process
    has one context, so a test that provoked an outage must not leave it set for the next."""
    from app import authz
    authz._OUTAGE.set(None)
    yield
    authz._OUTAGE.set(None)
