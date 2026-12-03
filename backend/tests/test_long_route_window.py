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
route outside `/api/admin/products/` fails here until nginx gives it the
window.
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path

import pytest
from fastapi.routing import APIRoute

from app.main import app

CONF = Path(__file__).resolve().parents[2] / "deploy" / "nginx" / "nginx.conf"

LONG_WINDOW_S = 300
NGINX_DEFAULT_S = 60  # proxy_read_timeout and proxy_send_timeout, unset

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


# --- nginx's location choice, for the subset of syntax this config uses ---


def _conf_text() -> str:
    if not CONF.exists():
        pytest.skip("deploy/ is outside this tree (the backend image); CI runs this")
    return "\n".join(
        line.split("#", 1)[0] for line in CONF.read_text(encoding="utf-8").splitlines()
    )


def _server_block(text: str, name: str) -> str:
    for m in re.finditer(r"\bserver\s*\{", text):
        depth, i = 1, m.end()
        while depth:
            depth += {"{": 1, "}": -1}.get(text[i], 0)
            i += 1
        block = text[m.start():i]
        if re.search(rf"server_name\s+{re.escape(name)}\s*;", block) and "listen 443" in block:
            return block
    raise AssertionError(f"fixture must find the {name} TLS server block")


def _locations(block: str) -> list[tuple[str, str, str]]:
    """(modifier, path, body) for each location in the server block.

    The body is read by counting braces, not by a pattern: `/api/`'s body
    holds `"${WINGRC_BUILD_SHA}"`, and a `[^{}]*` body skipped that location
    entirely, so every API path looked like it went to `/`.
    """
    out = []
    for m in re.finditer(r"\blocation\s+(=|\^~|~\*?)?\s*([^\s{]+)\s*\{", block):
        depth, i = 1, m.end()
        while depth:
            depth += {"{": 1, "}": -1}.get(block[i], 0)
            i += 1
        out.append((m.group(1) or "", m.group(2), block[m.end():i - 1]))
    return out


def _seconds(body: str, directive: str, server_level: str) -> int:
    for scope in (body, server_level):
        m = re.search(rf"\b{directive}\s+(\d+)s?\s*;", scope)
        if m:
            return int(m.group(1))
    return NGINX_DEFAULT_S


def _window(block: str, uri: str) -> tuple[str, int, int]:
    """The location nginx picks for `uri`, and its read and send timeouts.

    nginx: an exact match wins outright; otherwise the longest prefix. Regex
    locations would be tried after the prefix, and this config has none (the
    test below refuses one), so they are not modelled.
    """
    locs = _locations(block)
    server_level = block
    for _, _, body in locs:
        server_level = server_level.replace(body, "")
    exact = [loc for loc in locs if loc[0] == "=" and loc[1] == uri]
    if exact:
        chosen = exact[0]
    else:
        prefixes = [loc for loc in locs if loc[0] in ("", "^~") and uri.startswith(loc[1])]
        assert prefixes, f"no location matches {uri}"
        chosen = max(prefixes, key=lambda loc: len(loc[1]))
    _, path, body = chosen
    return (
        f"{chosen[0]} {path}".strip(),
        _seconds(body, "proxy_read_timeout", server_level),
        _seconds(body, "proxy_send_timeout", server_level),
    )


def _uri(path: str) -> str:
    return "/api" + re.sub(r"\{[^}]+\}", "00000000-0000-0000-0000-000000000001", path)


def test_the_config_has_no_regex_locations():
    block = _server_block(_conf_text(), "dev.wingrc.us")
    assert not [loc for loc in _locations(block) if loc[0].startswith("~")], (
        "a regex location changes nginx's choice; _window does not model it"
    )


def test_the_model_of_nginx_picks_what_nginx_picks():
    block = _server_block(_conf_text(), "dev.wingrc.us")
    # Preconditions: the ordinary API route gets the default, through /api/.
    assert _window(block, "/api/health") == ("/api/", 60, 60), (
        "fixture must place /api/health under location /api/ or this test proves nothing"
    )
    assert _window(block, "/")[0] == "/", "fixture must find the catch-all location"


def test_every_waiting_route_gets_the_long_window():
    block = _server_block(_conf_text(), "dev.wingrc.us")
    short = {}
    for _, path in sorted(_waiting_routes()):
        loc, read, send = _window(block, _uri(path))
        if read < LONG_WINDOW_S or send < LONG_WINDOW_S:
            short[path] = (loc, read, send)
    assert not short, f"nginx gives these less than {LONG_WINDOW_S}s: {short}"


def test_the_long_window_does_not_reach_the_rest_of_the_api():
    block = _server_block(_conf_text(), "dev.wingrc.us")
    for uri in ("/api/orgs", "/api/auth/login", "/api/admin/users"):
        assert _window(block, uri)[1] == NGINX_DEFAULT_S, uri
