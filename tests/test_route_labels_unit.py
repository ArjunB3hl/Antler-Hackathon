"""app.route_labels: the route template written to logs. No running stack needed.

Needs the app's own requirements (`pip install -r requirements.txt`); skipped otherwise.
"""

from __future__ import annotations

import uuid

import pytest

pytest.importorskip("starlette")
pytest.importorskip("pydantic")
pytest.importorskip("psycopg")
pytest.importorskip("argon2")

from starlette.routing import Mount, Router  # noqa: E402

from app.route_labels import SCOPE_KEY, UNMATCHED, resolve_route_template, route_label  # noqa: E402
from app.routes import api_routes  # noqa: E402

ROUTES = [Mount("/api", app=Router(routes=api_routes, redirect_slashes=False))]


def scope(method: str, path: str, query: bytes = b"") -> dict:
    return {"type": "http", "method": method, "path": path, "root_path": "", "query_string": query, "headers": []}


@pytest.mark.parametrize(
    "method,path,template",
    [
        ("GET", "/api/health", "/api/health"),
        ("HEAD", "/api/health", "/api/health"),
        ("POST", "/api/auth/register", "/api/auth/register"),
        ("GET", "/api/me", "/api/me"),
    ],
)
def test_matched_routes_give_their_template(method, path, template):
    assert resolve_route_template(ROUTES, scope(method, path, b"token=secret")) == template


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/api/nope"),
        ("DELETE", "/api/me"),  # path matches, method does not: the app answers 404
        ("POST", "/api/auth/register/"),  # trailing slash
        ("GET", "/api"),
        ("GET", "/"),
        ("GET", "/api/me\n2026 INFO forged"),
    ],
)
def test_everything_else_is_unmatched(method, path):
    assert resolve_route_template(ROUTES, scope(method, path)) == UNMATCHED


def test_marker_in_path_never_appears_in_label():
    secret = "mk" + uuid.uuid4().hex
    for path in (f"/api/{secret}", f"/api/me/{secret}", f"/{secret}/api/me"):
        label = resolve_route_template(ROUTES, scope("GET", path))
        assert secret not in label


def test_parameterised_route_gives_template_not_value():
    secret = "mk" + uuid.uuid4().hex
    routes = [Mount("/api", app=Router(routes=[_route("/events/{event_id}")], redirect_slashes=False))]
    label = resolve_route_template(routes, scope("GET", f"/api/events/{secret}"))
    assert label == "/api/events/{event_id}"


def test_route_label_reads_scope_and_defaults_to_unmatched():
    assert route_label({SCOPE_KEY: "/api/me"}) == "/api/me"
    assert route_label({}) == UNMATCHED


def test_resolver_never_raises():
    assert resolve_route_template(ROUTES, {"type": "http"}) == UNMATCHED


def _route(path: str):
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route

    async def endpoint(request):
        return PlainTextResponse("")

    return Route(path, endpoint, methods=["GET"])
