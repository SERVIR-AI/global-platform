"""Application settings, loaded from the environment (and an optional .env file).

Everything here is overridable via environment variables, so the same image runs
locally and in production without code changes.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

Provider = Literal["claude", "openai", "gemini"]
# Vertex is embeddings-only here: it serves them on its native endpoint and
# authenticates with short-lived tokens, so it is not an OpenAI-compat chat provider.
EmbeddingProvider = Literal["claude", "openai", "gemini", "vertex", "onprem"]

# Paths derived from this file's location (apps/api/src/app/config.py) so the app
# resolves config/data no matter which directory uvicorn is launched from.
_API_ROOT = Path(__file__).resolve().parents[2]   # apps/api
_REPO_ROOT = Path(__file__).resolve().parents[4]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_API_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Service ---
    app_name: str = "servirplatform-api"
    # --- Build identity ---
    # The image bakes GRP_BUILD_COMMIT at build time; the deployer sets GRP_IMAGE_DIGEST to
    # the digest it resolved. /api/health reports both, so what is running is confirmed
    # over HTTPS instead of by reading the host. Both are empty on a checkout.
    grp_build_commit: str = ""
    grp_image_digest: str = ""
    # Origins allowed to call the API from a browser. Accepts `*`, a
    # comma-separated list, or a JSON array.
    # localhost and 127.0.0.1 are DIFFERENT origins to a browser: omitting either
    # blocks the trust chrome's resolver fetch, and it fails closed to "unverified".
    # Deployed, '*' is legitimate: a consuming app on ITS own origin has to be able
    # to resolve our receipts.
    # NoDecode: without it pydantic-settings JSON-decodes the env value before any
    # validator runs, so CORS_ORIGINS=* crashes the app at import rather than
    # reaching the parser below.
    cors_origins: Annotated[list[str], NoDecode] = Field(
        default=[
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:8080",
            "http://127.0.0.1:8080",
        ]
    )

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_origins(cls, v):
        """Accept `*`, a comma-separated list, or a JSON array. Every one of these
        is a plausible thing to type into a deploy config, and the wrong guess is a
        crash at import rather than a bad value."""
        if not isinstance(v, str):
            return v
        v = v.strip()
        if v.startswith("["):
            return json.loads(v)
        return [o.strip() for o in v.split(",") if o.strip()]

    # --- Workspace paths ---
    # conf/ and cache/ live at the repo root. Defaults are absolute (resolved from
    # _REPO_ROOT) so launch directory doesn't matter; override via env if needed.
    cache_dir: Path = _REPO_ROOT / "cache"
    # The store's database: a postgresql:// URL, or empty for the SQLite file under cache_dir,
    # which stays only as the way back while the platform moves to Postgres.
    grp_store_url: str = ""
    tiffs_dir: Path = cache_dir / "tiffs"
    traces_dir: Path = cache_dir / "traces"
    prompts_path: Path = _REPO_ROOT / "conf" / "prompts.yml"
    tiffs_config_path: Path = _REPO_ROOT / "conf" / "tiffs.yml"
    tiffs_contrib_path: Path = _REPO_ROOT / "conf" / "tiffs.contrib.yml"
    raster_schema_path: Path = _REPO_ROOT / "conf" / "raster_schema.yml"
    raster_schema_contrib_path: Path = _REPO_ROOT / "conf" / "raster_schema.contrib.yml"
    risk_l2_config_path: Path = _REPO_ROOT / "conf" / "risk_l2.yml"
    # Machine-owned overlay: hub-adjusted vulnerability weights, written by the
    # weights tool. The hand-authored recipe above is never rewritten by code.
    risk_l2_contrib_path: Path = _REPO_ROOT / "conf" / "risk_l2.contrib.yml"

    # --- Food security ---
    # Hub-adjustable crop calendars (the Call-2 ministry ask); per-request
    # overrides are cited in the brief as ADJUSTED.
    crop_calendar_path: Path = _REPO_ROOT / "conf" / "crop_calendar.yml"
    feeds_conf_dir: Path = _REPO_ROOT / "conf" / "feeds"
    # contributed methods (contrib/methods.py): one file per approved method
    methods_conf_dir: Path = _REPO_ROOT / "conf" / "methods"
    # the groundedness gate's code lists: ISO country domains and currencies (data, not code)
    gate_codes_path: Path = _REPO_ROOT / "conf" / "gate_codes.yml"

    # --- Food security (GEOGLAM Crop Monitor) ---
    # The CMET Global_SHP FeatureServer: per-region crop-condition expert
    # assessments, one layer per month. Layer ids are discovered live, never derived.
    cropmonitor_url: str = (
        "https://data.cropmonitor.org/arcgis/rest/services/CMET/Global_SHP/FeatureServer")
    # Hours a cached service response stays fresh (0 disables caching). Assessments
    # are monthly, so a long TTL keeps repeat demo runs off the service entirely.
    cropmonitor_cache_ttl_hours: float = 24.0
    # The host sends a leaf-only TLS chain, so plain certifi can't build a path.
    # This published intermediate is appended to the certifi bundle at runtime to
    # complete the chain; if the file is absent, plain certifi is used. Setting
    # CROPMONITOR_VERIFY_TLS=false is the last-ditch fallback, never the default.
    cropmonitor_ca_extra: Path = _REPO_ROOT / "conf" / "cropmonitor_ca.pem"
    cropmonitor_verify_tls: bool = True

    # --- RAG engine (the shared document library) ---
    # Embeddings go through a provider's OpenAI-compat /embeddings endpoint.
    # Separate from default_provider because claude serves no embeddings; swap
    # the backend entirely by handing Corpus any object with .embed(texts).
    embedding_provider: EmbeddingProvider = "gemini"
    embedding_model: str = "gemini-embedding-001"
    # Truncate the embedding to this width (Vertex `outputDimensionality`). Pinning
    # 1536 keeps the stored matrix the same size as the previous corpus instead of
    # doubling it; 0/None means "whatever the model returns".
    embedding_dimensions: int | None = 1536

    # --- Vertex AI (embeddings) ---
    # Project defaults to whatever ADC resolves to (the runtime service account when
    # deployed), so this only needs setting when they differ.
    vertex_project: str | None = None
    vertex_location: str = "us-central1"
    # Cosine floor below which retrieval returns nothing and the caller declines
    # ("no relevant document") — never a weak match dressed up as an answer.
    #
    # THE FLOOR IS MODEL-SPECIFIC AND MUST BE RE-MEASURED WHEN THE EMBEDDER CHANGES.
    # Measured 2026-07-28 against the food-security corpus on
    # vertex:gemini-embedding-001 @1536d — in-corpus top-1 0.744-0.789, off-corpus
    # 0.505-0.607, so 0.68 sits in the gap. The previous 0.5 was calibrated for
    # openai:text-embedding-3-small, whose range runs lower; left at 0.5 under
    # Gemini, 3 of 5 deliberately off-topic queries came back ABOVE the floor —
    # i.e. the decline guarantee silently stops working.
    # Still a small sample: widen it when the corpus grows (A4).
    rag_min_relevance: float = 0.68

    # --- LLM defaults ---
    # Which provider to use when a request doesn't specify one.
    default_provider: Provider = "gemini"

    # Default model per provider; a request may override `model` per call.
    claude_model: str = "claude-opus-4-8"
    openai_model: str = "gpt-4o"
    gemini_model: str = "gemini-3.1-flash-lite"

    # Each provider is reached through its OpenAI-compatible endpoint, so it's one
    # SDK with a different base_url per provider. Override to add a custom endpoint.
    claude_base_url: str = "https://api.anthropic.com/v1/"
    openai_base_url: str = "https://api.openai.com/v1"
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/"
    # A locally hosted OpenAI-compatible server. Nothing leaves the network when this
    # is the configured embedding provider.
    onprem_base_url: str = "http://127.0.0.1:8081/v1"
    onprem_model: str = "BAAI/bge-small-en-v1.5"

    # --- Figma (live design tokens) ---
    # Read-only. Variables API needs Enterprise; on this plan we read the document
    # tree instead, so ui/figma.py reports what it cannot resolve.
    figma_token: str | None = None
    figma_file_key: str = "Fq6ffqege1xqUeCDyLYTfK"

    # --- Provider credentials ---
    # Only the provider actually requested needs its key set.
    anthropic_api_key: str | None = None
    openai_api_key: str | None = None
    google_api_key: str | None = None

    # USD per million tokens, for the per-query cost line in the trace. 0 = unpriced.
    price_in: float = 0.0
    price_out: float = 0.0

    # Whether trace events carry the full text of the prompts sent to the model. Off keeps
    # the shape — one entry per message, with its role — and nulls every body, so the trace
    # still reports how many messages were sent without carrying their contents.
    trace_prompts: bool = True

    # --- OAuth (mcp/auth.py, web_auth.py) ---
    # Off and empty by default; provider values are per-deployment.
    grp_oauth_enabled: bool = False
    grp_authkit_domain: str = ""
    grp_public_url: str = ""
    # OAuth client id for the standard-app login (web_auth.py): the Connect
    # OAuth application's id, a PKCE public client (no secret). Empty means the
    # login routes are not mounted even with grp_oauth_enabled on.
    grp_authkit_client_id: str = ""

    # --- Contributions over MCP (contrib/identity.py, contrib/staging.py) ---
    # Reviewers: identities (OAuth subject ids or emails) allowed to approve or
    # reject staged contributions. Empty + OAuth off = the local operator reviews.
    # Comma list or JSON array; NoDecode for the same reason as cors_origins.
    grp_reviewers: Annotated[list[str], NoDecode] = Field(default=[])

    @field_validator("grp_reviewers", mode="before")
    @classmethod
    def _split_reviewers(cls, v):
        if not isinstance(v, str):
            return v
        v = v.strip()
        if v.startswith("["):
            return json.loads(v)
        return [o.strip() for o in v.split(",") if o.strip()]

    # An OPEN deployment (deploy/entrypoint.sh's GRP_ALLOW_ANONYMOUS escape): OAuth
    # off but reachable by strangers. Then nobody is "the local operator": callers
    # resolve to anonymous, the dev-identity header is ignored, and nothing is
    # reviewable over the MCP until GRP_REVIEWERS names someone.
    grp_allow_anonymous: bool = False

    # Land every contribution, of every kind, the moment it stages, with NO human
    # review. The record, the reply and every citation built on the source say it
    # was auto-approved. ON by default for now (owner's decision, 2026-10-14); the
    # human review path — staged previews, the reviewer queue, approve and reject —
    # stays fully in place and returns with GRP_AUTO_APPROVE=0. Turn it off before
    # this platform serves decisions.
    grp_auto_approve: bool = True
    # hold every contributed method for a human reviewer even when auto-approve is on
    grp_method_review: bool = False

    # Largest file a contribution may fetch from a URL (bytes). The server sits
    # on a shared network: fetches are also refused for private addresses
    # (contrib/fetch_policy.py), independent of this cap.
    grp_contrib_max_bytes: int = 50 * 1024 * 1024
    # Largest document, table or vector file (GRP_CONTRIB_MAX_BYTES_OTHER). These kinds
    # are parsed in memory whole (a GeoJSON costs several times its size), so they keep a
    # lower cap than rasters, which stream to disk and are sampled block by block.
    grp_contrib_max_bytes_other: int = 500 * 1024 * 1024
    # Contributions one contributor may have waiting for review at once
    # (GRP_CONTRIB_PENDING_CAP); 0 = no cap.
    grp_contrib_pending_cap: int = 20
    # Submissions one contributor may make per rolling hour (GRP_CONTRIB_HOURLY_CAP);
    # 0 = no cap. Under OAuth each signed-in person is their own contributor; with
    # OAuth off everyone on the box is one (local-dev) and shares this budget — a
    # workshop dry run on one box raises it rather than wait out the hour.
    grp_contrib_hourly_cap: int = 30
    # Preparing a contribution on the server (contrib/prepare: recode, assemble, ...):
    # what its inputs may total, streamed to disk under the cache, never held in
    # memory (GRP_PREP_MAX_INPUT_BYTES). The contribution cap above still applies to
    # what is STORED. Each preparation step's wall-clock budget, in seconds
    # (GRP_PREP_OP_SECONDS); the cells a raster step and the vertices a vector step
    # may touch.
    grp_prep_max_input_bytes: int = 3 * 1024 ** 3
    # Submission checks (fetch + contract check) one worker process runs at once
    # (GRP_CHECK_MAX_JOBS). A check of a large raster holds memory while it runs, so
    # this bounds memory per process; preparations have their own cap above.
    grp_check_max_jobs: int = 4
    # Seconds one windowed clip read may take before it is refused
    # (GRP_CLIP_DEADLINE_SECONDS); a slow source or a big box needs more.
    grp_clip_deadline_seconds: int = 300
    grp_prep_op_seconds: int = 600
    grp_prep_max_cells: int = 4_000_000_000
    grp_prep_max_vertices: int = 50_000_000
    # What the platform prepares BY ITSELF when no person's choice is involved (a Drive
    # folder link for a vector: from_folder; a FeatureServer query: whole) — applied,
    # said in the reply and kept on the record (contrib/prepare: detect, auto).
    # GRP_PREP_AUTO=0 turns it off: every such case is then a decline proposing the field.
    grp_prep_auto: bool = True
    # Submissions run in the background (contrib/jobs.py): at most GRP_PREP_MAX_JOBS that
    # prepare at once (declared, or applied by the platform itself) — a rasterise can peak
    # near 3 GB — the rest queued in order; one still working after GRP_PREP_WAIT_SECONDS
    # answers 'preparing' with an id contribute_status follows (MCP clients abandon a call
    # at about a minute).
    grp_prep_max_jobs: int = 2
    grp_prep_wait_seconds: float = 40
    # contribute_status on a job still working waits up to this long for it to finish, so
    # an agent asking again gets the result instead of polling every few seconds.
    grp_prep_status_wait_seconds: float = 20
    # DEVELOPMENT ONLY: let contributions fetch from private/loopback addresses, so a
    # local dry run can serve test files from a local http server. Never set on a
    # deployed host — the fetch policy exists because the server sits on a shared
    # network. Logged at startup when on.
    grp_contrib_allow_private_hosts: bool = False
    # Optional Mattermost incoming-webhook URL; unset = no notifications.
    grp_mattermost_webhook: str = ""
    # Serve the connect-time instructions at initialize (GRP_SERVE_INSTRUCTIONS). Off: none, as
    # claude.ai and Claude Desktop connectors see it — a local client then tests that path.
    grp_serve_instructions: bool = True

    # --- Published catalogs (STAC 1.1 in the Portolan layout) ---
    # Where the gate PUBLISHES approved raster layers as a Portolan catalog
    # (GRP_PORTOLAN_ROOT, a local directory; empty = off). The landed row and its
    # contract stay the system of record; the catalog is the published form other
    # people and tools read. Only approved, openly licensed layers go there.
    grp_portolan_root: str = ""
    # The `host` provider every Portolan collection must name, with a contact.
    grp_portolan_host_name: str = "SERVIR Global Platform"
    grp_portolan_host_url: str = "https://github.com/SERVIR-AI/global-platform"
    grp_portolan_host_email: str = ""
    # Published catalogs this server READS as a third, non-shadowing source of raster
    # layers (GRP_CATALOG_URL: comma-separated catalog.json URLs or local paths).
    # A root that cannot be read is a declared gap in every pack, never a fallback.
    grp_catalog_url: str = ""
    # Mirror a catalog layer's file into tiffs_dir on first use, verified against its
    # file:checksum (GRP_CATALOG_MIRROR=1, the default); 0 opens it in place over
    # HTTP range requests (/vsicurl/), for measurement.
    grp_catalog_mirror: bool = True
    # Re-check a catalog root for changes at most this often (seconds).
    grp_catalog_refresh_seconds: float = 60

    # --- Authorization (app/authz: OpenFGA) ---
    # The OpenFGA server this platform asks (GRP_FGA_URL, e.g. http://127.0.0.1:8080;
    # empty = off: today's two-state visibility and the GRP_REVIEWERS list). When set,
    # roles, hub membership, per-dataset visibility and sharing are relationship
    # tuples in that store, every check fails CLOSED when the store is unreachable,
    # and the store and model ids are created on first use and kept in
    # <cache_dir>/mcp/authz.json unless pinned here.
    grp_fga_url: str = ""
    grp_fga_store_id: str = ""
    grp_fga_model_id: str = ""
    # The visibility a contribution gets when its manifest names none:
    # private | hub | platform | public.
    grp_default_visibility: str = "platform"


@lru_cache
def get_settings() -> Settings:
    """Cached settings instance — import this, don't construct Settings() directly."""
    return Settings()
