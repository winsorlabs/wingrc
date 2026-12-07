"""Every /api route reaches the backend with its path unchanged, and nginx
redirects none of them.

From 2026-12-02 to 2026-12-07 the long proxy window was
`location /api/admin/products/` with `proxy_pass .../admin/products/`.
nginx answers a request for a proxied prefix ending in "/" without its
slash with a 301 to the slashed form, so the tool library's list,
`GET /api/admin/products`, went to the backend as `/admin/products/`. The
backend's slash redirect then sent the browser to `http://` without
`/api`, and Administration > Product Baselines said "Failed to fetch" on
live for four days while /health read ok (docs/roadmap.md, "Product
Baselines failed to fetch on live for four days").

test_long_route_window.py asked which routes need the long window, and
#154's bench checked the three routes it was about. Neither asked whether
the routes the block newly caught still arrived where they had. This test
asks that of every route, not of the block that broke.
"""

from __future__ import annotations

from app.main import app
from tests import nginx_model
from tests.test_long_route_window import _routes, _uri

SERVER = "dev.wingrc.us"

# The block as #154 shipped it, with /api/ beside it as live has it.
BROKEN_154 = """
server {
    listen 443 ssl;
    server_name dev.wingrc.us;
    location /api/admin/products/ {
        proxy_pass http://backend:8000/admin/products/;
        proxy_read_timeout 300s;
    }
    location /api/ {
        proxy_pass http://backend:8000/;
        proxy_set_header X-WinGRC-Nginx-Build "${WINGRC_BUILD_SHA}";
    }
    location / {
        try_files $uri /index.html;
    }
}
"""


def _wrong_routes(block: str) -> dict[str, nginx_model.Outcome]:
    wrong = {}
    for path in sorted({r.path for r in _routes(app.routes)}):
        uri = _uri(path)
        outcome = nginx_model.route(block, uri)
        if outcome.redirect_to is not None or outcome.upstream_path != uri[len("/api"):]:
            wrong[path] = outcome
    return wrong


def test_the_model_redirects_what_nginx_redirected_on_live():
    # Precondition: live answered GET /api/admin/products with a 301 to the
    # slashed path (curl on wl-util-1, 2026-12-03). A model that does not
    # reproduce that cannot pass or fail the test below for this reason.
    block = nginx_model.server_block(nginx_model.strip_comments(BROKEN_154), SERVER)
    outcome = nginx_model.route(block, "/api/admin/products")
    assert outcome.redirect_to == "/api/admin/products/", (
        "fixture must reproduce live's 301 or this test proves nothing"
    )


def test_the_check_fails_on_the_config_154_shipped():
    block = nginx_model.server_block(nginx_model.strip_comments(BROKEN_154), SERVER)
    wrong = _wrong_routes(block)
    assert "/admin/products" in wrong, (
        "the check must name the list route on #154's config or it would not have caught it"
    )


def test_every_api_route_arrives_with_its_path_and_no_redirect():
    block = nginx_model.server_block(nginx_model.conf_text(), SERVER)
    # Precondition: the routes come from the app, not from a list here.
    paths = {r.path for r in _routes(app.routes)}
    assert "/admin/products" in paths and "/health" in paths, (
        "fixture must read the app's own routes or this test proves nothing"
    )
    wrong = _wrong_routes(block)
    assert not wrong, f"nginx changes these routes' paths or redirects them: {wrong}"
