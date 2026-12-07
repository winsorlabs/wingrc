"""The deploy's route probe (app/route_probe.py), and the backend's refusal
to redirect a path with the wrong trailing slash.

The probe's docstring says no redirect is ever accepted. The first test
holds that claim for every 3xx, for protected and public routes alike.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app import route_probe
from app.main import app
from app.route_probe import Probe, problem

PROTECTED = Probe(path="/x", uri="/api/x", protected=True)
PUBLIC = Probe(path="/y", uri="/api/y", protected=False)


def _get_paths() -> set[str]:
    return {r.path for r in route_probe.api_routes(app.routes) if "GET" in r.methods}


def test_a_redirect_is_never_accepted():
    for status in range(300, 400):
        for probe in (PROTECTED, PUBLIC):
            why = problem(probe, status)
            assert why is not None and "redirect" in why, (probe.protected, status)


def test_the_answers_written_out():
    cases = [
        (PROTECTED, 401, False),
        (PROTECTED, 403, False),
        (PROTECTED, 200, True),  # answered without a session
        (PROTECTED, 404, True),  # never reached the route
        (PROTECTED, 422, True),
        (PROTECTED, 500, True),
        (PROTECTED, 502, True),
        (PUBLIC, 200, False),
        (PUBLIC, 404, False),  # a nil id may be a real 404
        (PUBLIC, 401, False),
        (PUBLIC, 500, True),
        (PUBLIC, 503, True),
    ]
    for probe, status, wrong in cases:
        assert (problem(probe, status) is not None) is wrong, (probe.protected, status)


def test_the_routes_not_probed_are_written_out_and_exist():
    assert set(route_probe.NOT_PROBED) == {"/auth/login", "/auth/callback"}
    assert set(route_probe.NOT_PROBED) <= _get_paths(), (
        "a route not probed must be a GET route the app registers"
    )


def test_every_get_route_is_probed_but_those():
    paths = _get_paths()
    assert len(paths) > 50, "fixture must read the app's own routes or this test proves nothing"
    assert {p.path for p in route_probe.probes(app)} == paths - set(route_probe.NOT_PROBED)


def test_protection_is_read_from_the_dependencies():
    by_path = {p.path: p for p in route_probe.probes(app)}
    # Preconditions, one public and three protected by different paths:
    # directly, by require_role, and by require_org_access.
    assert by_path["/health"].protected is False
    assert by_path["/auth/me"].protected is True
    assert by_path["/admin/products"].protected is True
    assert by_path["/orgs/{org_id}/contacts"].protected is True


def test_every_protected_route_refuses_without_a_session():
    """The probe against the app itself, no nginx: what deploy.sh's run
    expects of the backend. Public routes are left out: they reach the
    database, and this test runs without one."""
    client = TestClient(app, follow_redirects=False)
    found = [p for p in route_probe.probes(app) if p.protected]
    assert len(found) > 50, "fixture must find the protected routes or this test proves nothing"

    def fetch(uri: str) -> tuple[int, str]:
        r = client.get(uri[len("/api"):])
        return r.status_code, r.headers.get("location", "")

    assert route_probe.run(found, fetch) == []


def test_a_wrong_trailing_slash_is_a_404_not_a_redirect():
    # Until 2026-12-07 FastAPI answered these with a 307 to http:// without
    # /api, which the browser refused ("Failed to fetch"). A 404 is the
    # intended answer, not a regression.
    client = TestClient(app, follow_redirects=False)
    assert "/admin/products" in _get_paths(), "fixture must use a real route"
    for path in ("/admin/products/", "/health/", "/auth/me/"):
        assert client.get(path).status_code == 404, path


def test_the_probe_reports_a_redirect_with_where_it_went():
    def fetch(uri: str) -> tuple[int, str]:
        return 301, "https://dev.wingrc.us/api/admin/products/"

    lines = route_probe.run([PROTECTED], fetch)
    assert lines == [
        "WARNING: route: GET /api/x redirected (301); this probe exists to catch a "
        "redirect (Location: https://dev.wingrc.us/api/admin/products/)"
    ]


def test_a_route_that_cannot_be_asked_is_a_line_not_a_crash():
    def fetch(uri: str) -> tuple[int, str]:
        raise ConnectionRefusedError("refused")

    assert route_probe.run([PUBLIC], fetch) == [
        "WARNING: route: GET /api/y could not be asked: refused"
    ]
