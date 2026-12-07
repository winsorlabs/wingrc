"""Every route that waits on something outside the database gets nginx's
long proxy window, found by what the route does, not by a list someone
keeps.

Until 2026-12-01 the window was an exact-match location on
`/import/from-documents` alone. `from-documents-with-research` and the two
research routes fell through to `location /api/` and nginx's default 60 s
`proxy_read_timeout`, so a with-research generate got a 504 at 60 s on live
while the backend carried on (docs/roadmap.md, "The with-research generate
timed out at 60 s on live"). The 1 MB upload limit was the same defect in
the same file: one route set by exact match, its siblings on a default
nobody chose.

A route that waits outside the database is the one that calls
`db.end_transaction` before the wait (CLAUDE.md, "No route handler is
`async def`"). So this test finds those routes by that call, works out
which `location` nginx would pick for each, the way nginx picks one, and
fails when that location gives less than `LONG_WINDOW_S`. A new waiting
route outside `/api/admin/products` fails here until nginx gives it the
window.
"""

from __future__ import annotations

import inspect
import re

from fastapi.routing import APIRoute

from app.main import app
from tests import nginx_model
from tests.nginx_model import NGINX_DEFAULT_S

LONG_WINDOW_S = 300

# Written out, not derived: the routes that call end_transaction today.
# The two generate routes left this list on 2026-12-02: they queue a job
# the worker runs (generate_jobs.py) and return at once, so they wait on
# nothing.
EXPECTED_WAITING = {
    ("POST", "/admin/products/{product_id}/research/suggest-urls"),
    ("POST", "/admin/products/{product_id}/research/fetch"),
}


def _routes(routes) -> list[APIRoute]:
    found: list[APIRoute] = []
    for r in routes:
        if isinstance(r, APIRoute):
            found.append(r)
        elif hasattr(r, "original_router"):
            found.extend(_routes(r.original_router.routes))
        elif hasattr(r, "routes"):
            found.extend(_routes(r.routes))
    return found


def _waiting_routes() -> set[tuple[str, str]]:
    out = set()
    for r in _routes(app.routes):
        if "end_transaction(" in inspect.getsource(r.endpoint):
            out |= {(m, r.path) for m in r.methods}
    return out


def test_the_waiting_routes_are_the_ones_written_here():
    assert _waiting_routes() == EXPECTED_WAITING, (
        "a route that calls end_transaction waits outside the database; add it "
        "here, and give it nginx's long window (the test below)"
    )


# --- nginx's location choice: tests/nginx_model.py ---


def _window(block: str, uri: str) -> tuple[str, int, int]:
    """The location nginx picks for `uri`, and its read and send timeouts."""
    loc = nginx_model.choose(block, uri)
    server = nginx_model.server_level(block)
    return (
        loc.name,
        nginx_model.seconds(loc, "proxy_read_timeout", server),
        nginx_model.seconds(loc, "proxy_send_timeout", server),
    )


def _uri(path: str) -> str:
    return "/api" + re.sub(r"\{[^}]+\}", "00000000-0000-0000-0000-000000000001", path)


def test_the_config_has_no_regex_locations():
    block = nginx_model.server_block(nginx_model.conf_text(), "dev.wingrc.us")
    assert not [loc for loc in nginx_model.locations(block) if loc.modifier.startswith("~")], (
        "a regex location changes nginx's choice; _window does not model it"
    )


def test_the_model_of_nginx_picks_what_nginx_picks():
    block = nginx_model.server_block(nginx_model.conf_text(), "dev.wingrc.us")
    # Preconditions: the ordinary API route gets the default, through /api/.
    assert _window(block, "/api/health") == ("/api/", 60, 60), (
        "fixture must place /api/health under location /api/ or this test proves nothing"
    )
    assert _window(block, "/")[0] == "/", "fixture must find the catch-all location"


def test_every_waiting_route_gets_the_long_window():
    block = nginx_model.server_block(nginx_model.conf_text(), "dev.wingrc.us")
    short = {}
    for _, path in sorted(_waiting_routes()):
        loc, read, send = _window(block, _uri(path))
        if read < LONG_WINDOW_S or send < LONG_WINDOW_S:
            short[path] = (loc, read, send)
    assert not short, f"nginx gives these less than {LONG_WINDOW_S}s: {short}"


def test_the_long_window_does_not_reach_the_rest_of_the_api():
    block = nginx_model.server_block(nginx_model.conf_text(), "dev.wingrc.us")
    for uri in ("/api/orgs", "/api/auth/login", "/api/admin/users"):
        assert _window(block, uri)[1] == NGINX_DEFAULT_S, uri
