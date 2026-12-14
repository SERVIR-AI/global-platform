"""Build an OpenAI SDK client for the requested provider.

Every provider is reached through its OpenAI-compatible endpoint, so it's one SDK
with a different (base_url, api_key, default_model) per provider — chosen by the
`provider` field on each request. Adding a new endpoint is a settings change, not
a code change.
"""
from __future__ import annotations

from dataclasses import dataclass

from openai import OpenAI

from ..config import Provider, get_settings


class MissingAPIKey(Exception):
    """The requested provider has no API key configured. Surfaced as a 4xx."""


@dataclass(frozen=True)
class _Row:
    base_url: str
    api_key: str | None
    default_model: str
    key_env: str  # the env var to name in the error when the key is missing


def _registry() -> dict[Provider, _Row]:
    """Per-provider connection details (base_url, api_key, default_model, key_env) from settings."""
    s = get_settings()
    return {
        "claude": _Row(s.claude_base_url, s.anthropic_api_key, s.claude_model, "ANTHROPIC_API_KEY"),
        "openai": _Row(s.openai_base_url, s.openai_api_key, s.openai_model, "OPENAI_API_KEY"),
        "gemini": _Row(s.gemini_base_url, s.google_api_key, s.gemini_model, "GOOGLE_API_KEY"),
        # Local server: the key is a placeholder because the SDK insists on one and
        # a loopback service has nothing to authenticate.
        "onprem": _Row(s.onprem_base_url, "not-needed", s.onprem_model, ""),
    }


def default_model(provider: Provider) -> str:
    """The configured default model for a provider."""
    return _registry()[provider].default_model


def build_client(provider: Provider) -> OpenAI:
    """An OpenAI-compatible client for the provider (base_url + api_key from settings).
    Raises MissingAPIKey if the provider's key is unset."""
    row = _registry()[provider]
    if not row.api_key:
        raise MissingAPIKey(
            f"No API key configured for provider {provider!r} — set {row.key_env}"
        )
    return OpenAI(base_url=row.base_url, api_key=row.api_key)


def token_counts(resp) -> dict | None:
    """The prompt and completion tokens of one chat completion, as {"in", "out"}. None when the
    response does not report both: a missing count is unknown, not zero."""
    u = getattr(resp, "usage", None)
    tokens_in, tokens_out = getattr(u, "prompt_tokens", None), getattr(u, "completion_tokens", None)
    if tokens_in is None or tokens_out is None:
        return None
    return {"in": tokens_in, "out": tokens_out}
