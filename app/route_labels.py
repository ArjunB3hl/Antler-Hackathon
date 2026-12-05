"""The route label written to logs: the matched route's path template, never the path as sent.

`resolve_route_template` runs Starlette's own `Route.matches` / `Mount.matches`
over the application's route table, the same matching the router performs, once
per request before dispatch. A full match (path and method) gives the template,
such as `/api/me` or `/api/orgs/{org_id}`. Anything else (unknown path, wrong
method, trailing-slash variant) gives the constant `<unmatched>`. No part of the
request target (path, path-parameter values, query string) is ever returned.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from starlette.routing import BaseRoute, Match, Mount

UNMATCHED = "<unmatched>"
# Where app.main.AccessLog stores the label for the error handlers of the same request.
SCOPE_KEY = "gatehouse.route_template"


def resolve_route_template(routes: Sequence[BaseRoute], scope: dict[str, Any]) -> str:
    try:
        return _resolve(routes, scope)
    except Exception:  # labelling must never break a request
        return UNMATCHED


def _resolve(routes: Sequence[BaseRoute], scope: dict[str, Any]) -> str:
    for route in routes:
        match, child_scope = route.matches(scope)
        if match is not Match.FULL:
            continue  # NONE, or PARTIAL (path matched, method did not): the app answers 404
        if isinstance(route, Mount):
            # Like the router, commit to the first mount that matches.
            inner = _resolve(route.routes, {**scope, **child_scope})
            return UNMATCHED if inner == UNMATCHED else route.path + inner
        return getattr(route, "path", UNMATCHED)
    return UNMATCHED


def route_label(scope: dict[str, Any]) -> str:
    """The label AccessLog resolved for this request, or `<unmatched>` if there is none."""
    label = scope.get(SCOPE_KEY)
    return label if isinstance(label, str) else UNMATCHED
