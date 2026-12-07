"""The deploy's route probe: every GET route, asked through nginx without a
session. A protected route must answer 401 or 403, and **no route may
answer with a redirect**.

**No redirect is the point of this check. Do not widen it to accept a 3xx.**
A 301 is what took Administration > Product Baselines down on live for
four days, from 2026-12-02 to 2026-12-07, while /health read ok
(docs/roadmap.md, "Product Baselines failed to fetch on live for four
days"):
- nginx redirected the bare `/api/admin/products` to its slashed form;
- the backend redirected that to `http://` without `/api`;
- the browser refused it.

A probe that accepts a 3xx passes exactly that deployment. The two routes
that redirect by design are not probed at all (`NOT_PROBED`, each with its
reason), rather than accepted. `tests/test_route_probe.py` fails if any 3xx
passes, for a protected route or a public one.

What it checks:
- **Every GET route the app registers,** taken from the app itself, not a
  list. Path parameters are filled with a nil-like UUID. A protected route
  refuses before it looks anything up, so the id never matters to it.
- **A protected route** (one that depends on `auth.get_current_user`,
  directly or through `require_org_access` / `require_role`) must answer
  401 or 403. Anything else is a line: a 404 means the request did not
  reach the route, and a 200 means it answered without a session.
- **A public route** must not answer a 3xx or a 5xx. Its other answers are
  its own business: a nil id may well be a 404.

**What it does not cover, so that it is not read as a guarantee:**
- **A route that fails only with a session and a real body.** The invite
  path was broken for seven weeks behind a 500 that only a real
  `POST /auth/set-password` reached ("No invite could be redeemed on
  live"). A request without credentials stops at the 401 before any of
  that code runs.
- **Any method but GET.** A POST, PUT, PATCH or DELETE is not sent, because
  a probe must write nothing.
- **What a screen does with an answer.** A screen nobody opens is still
  untested on live; this proves only that its requests reach the backend.
- **The routes in `NOT_PROBED`.**

deploy.sh runs it after the health gate accepts a deploy, as
`wingrc route-probe`, from the backend container to nginx over the compose
network. Each problem is a `WARNING: route:` line, printed and kept in the
deploy record. It never fails a deploy that the gate accepted, as with
health-warnings.sh: the containers are already replaced.
"""

from __future__ import annotations

import http.client
import re
import ssl
import urllib.parse
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from fastapi.routing import APIRoute

NIL_ID = "00000000-0000-0000-0000-000000000001"
PROTECTED_ANSWERS = frozenset({401, 403})

# Written out, each with its reason. These redirect by design, and a probe
# of either would start or fail a real sign-in. Not probing them is the
# exception; accepting a redirect from them is not.
NOT_PROBED = {
    "/auth/login": "starts an Entra sign-in: a redirect to Microsoft by design, "
    "and it sets a sign-in state cookie",
    "/auth/callback": "completes an Entra sign-in: a redirect by design; without "
    "a code it is a failed sign-in",
}


@dataclass(frozen=True)
class Probe:
    path: str  # the route as the app registers it
    uri: str  # what is asked of nginx
    protected: bool


def api_routes(routes: Iterable) -> list[APIRoute]:
    found: list[APIRoute] = []
    for r in routes:
        if isinstance(r, APIRoute):
            found.append(r)
        elif hasattr(r, "original_router"):
            found.extend(api_routes(r.original_router.routes))
        elif hasattr(r, "routes"):
            found.extend(api_routes(r.routes))
    return found


def _depends_on(dependant, target) -> bool:
    return any(d.call is target or _depends_on(d, target) for d in dependant.dependencies)


def is_protected(route: APIRoute) -> bool:
    from .auth import get_current_user

    return _depends_on(route.dependant, get_current_user)


def probes(web_app) -> list[Probe]:
    out = {}
    for r in api_routes(web_app.routes):
        if "GET" not in r.methods or r.path in NOT_PROBED:
            continue
        uri = "/api" + re.sub(r"\{[^}]+\}", NIL_ID, r.path)
        out[r.path] = Probe(path=r.path, uri=uri, protected=is_protected(r))
    return [out[p] for p in sorted(out)]


def problem(probe: Probe, status: int) -> str | None:
    """What is wrong with this answer, or None. A 3xx is always wrong."""
    if 300 <= status < 400:
        return f"redirected ({status}); this probe exists to catch a redirect"
    if status >= 500:
        return f"answered {status}"
    if probe.protected and status not in PROTECTED_ANSWERS:
        return f"answered {status} without a session; a protected route answers 401 or 403"
    return None


def run(found: list[Probe], fetch: Callable[[str], tuple[int, str]]) -> list[str]:
    """One `WARNING: route:` line per problem. `fetch` returns the status and,
    for a redirect, its Location."""
    lines = []
    for p in found:
        try:
            status, location = fetch(p.uri)
        except Exception as exc:  # reported as a line, never raised
            lines.append(f"WARNING: route: GET {p.uri} could not be asked: {exc}")
            continue
        why = problem(p, status)
        if why:
            to = f" (Location: {location})" if location else ""
            lines.append(f"WARNING: route: GET {p.uri} {why}{to}")
    return lines


def https_fetch(base: str, timeout: float = 10.0) -> Callable[[str], tuple[int, str]]:
    """A GET through nginx that never follows a redirect.

    Certificate checks are off: the request goes to the container's name
    on the compose network, which no certificate names. This probes
    routing, not TLS.
    """
    u = urllib.parse.urlsplit(base)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    def fetch(uri: str) -> tuple[int, str]:
        conn = http.client.HTTPSConnection(u.hostname, u.port or 443, context=ctx, timeout=timeout)
        try:
            conn.request("GET", uri)
            r = conn.getresponse()
            r.read()
            return r.status, r.getheader("Location") or ""
        finally:
            conn.close()

    return fetch
