"""Every operation in the OpenAPI document has an ID set in code, on its route. Left to FastAPI, an ID is
built from the function's name, the path and the method, and changes whenever one of them does. Whoever
offers an operation to others by its ID needs the ID to stay."""
from __future__ import annotations

import pytest
from fastapi.routing import APIRoute, iter_route_contexts

from app.main import create_app
from test_web_auth import app as web_login  # noqa: F401  (the settings of a server with web login on)


@pytest.fixture(params=["web login off", "web login on"])
def served(request):
    """The app with web login off and on: the login routes are served, and listed, only when it is on."""
    if request.param == "web login on":
        return request.getfixturevalue("web_login")()
    return create_app()


def _listed(app) -> list[str]:
    """The ID of every operation the OpenAPI document lists."""
    return [operation["operationId"] for item in app.openapi()["paths"].values() for operation in item.values()]


def _routes_in_the_document(app) -> list:
    """The routes the document is built from, found the way FastAPI's own builder finds them: a router
    included in another is one entry of app.routes, with its routes inside."""
    return [route for route in iter_route_contexts(app.routes)
            if isinstance(route.original_route, APIRoute) and route.include_in_schema]


def test_every_operation_has_an_id_set_in_code(served):
    routes = _routes_in_the_document(served)
    unnamed = sorted(f"{method} {route.path}" for route in routes if route.operation_id is None
                     for method in route.methods)
    assert not unnamed, f"FastAPI makes up the ID of these, set operation_id on each: {unnamed}"
    # The document lists the IDs of those routes and no other, so no route escaped the check above.
    assert sorted(_listed(served)) == sorted(route.operation_id for route in routes for _ in route.methods)


def test_no_two_operations_share_an_id(served):
    listed = _listed(served)
    shared = sorted({operation_id for operation_id in listed if listed.count(operation_id) > 1})
    assert not shared, f"each of these IDs names more than one operation: {shared}"
