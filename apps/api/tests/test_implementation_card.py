"""implementation.yaml, the card the platform registry reads, stays in step with the app it describes:
the operations it offers are ones the app has, under those IDs, and the paths it gives answer."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from app.main import app

CARD = Path(__file__).resolve().parents[3] / "implementation.yaml"


@pytest.fixture
def card() -> dict:
    return yaml.safe_load(CARD.read_text(encoding="utf-8"))


def test_the_card_carries_the_name_of_the_registry_entry(card):
    assert card["name"] == "global-platform"


def test_every_operation_the_card_offers_is_one_the_app_has(card):
    offered = [entry["operation_id"] for entry in card["service"]["expose"]]
    listed = {operation["operationId"] for item in app.openapi()["paths"].values() for operation in item.values()}
    assert offered and len(offered) == len(set(offered))
    unknown = sorted(set(offered) - listed)
    assert not unknown, f"implementation.yaml offers operations the OpenAPI document does not list: {unknown}"


def test_the_paths_the_card_gives_answer(card):
    client = TestClient(app)
    health = client.get(card["service"]["health"])
    assert health.status_code == 200 and health.json()["status"] == "ok"
    document = client.get(card["service"]["openapi"])
    assert document.status_code == 200 and document.json() == app.openapi()
