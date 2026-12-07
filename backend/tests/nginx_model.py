"""How nginx routes a request through deploy/nginx/nginx.conf, modelled for
the syntax that file uses: exact and prefix locations, no regex ones
(test_long_route_window.py refuses one), and `proxy_pass` to a fixed URL.

Three things are modelled, each from nginx's documentation of `location`
and `proxy_pass`:

- **Which location:** an exact match wins; otherwise the longest prefix.
- **The slash redirect:** a prefix location that ends in "/" and is served
  by `proxy_pass` answers a request for the prefix without its slash with a
  301 to the slashed form, unless an exact location matches that request.
  This model left it out until 2026-12-07, and so did #154's change: from
  2026-12-02 `location /api/admin/products/` sent the tool library's list,
  `/api/admin/products`, round that redirect, and the page failed on live
  for four days (docs/roadmap.md, "Product Baselines failed to fetch on
  live for four days").
- **The path the upstream receives:** when `proxy_pass` names a URI (even
  just "/"), the part of the request that matched the location is replaced
  by it; when it names none, the request's URI goes through unchanged.

The PR that added this compared it with the real nginx image, route by
route, on the bench.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import pytest

CONF = Path(__file__).resolve().parents[2] / "deploy" / "nginx" / "nginx.conf"

NGINX_DEFAULT_S = 60  # proxy_read_timeout and proxy_send_timeout, unset


@dataclass(frozen=True)
class Location:
    modifier: str  # "", "=", "^~", "~", "~*"
    path: str
    body: str

    @property
    def name(self) -> str:
        return f"{self.modifier} {self.path}".strip()

    @property
    def proxy_pass(self) -> str | None:
        m = re.search(r"\bproxy_pass\s+([^\s;]+)\s*;", self.body)
        return m.group(1) if m else None


@dataclass(frozen=True)
class Outcome:
    """What nginx does with a request: redirect it, or proxy it upstream."""

    location: str
    redirect_to: str | None = None
    upstream_path: str | None = None


def conf_text(path: Path = CONF) -> str:
    if not path.exists():
        pytest.skip("deploy/ is outside this tree (the backend image); CI runs this")
    return strip_comments(path.read_text(encoding="utf-8"))


def strip_comments(text: str) -> str:
    return "\n".join(line.split("#", 1)[0] for line in text.splitlines())


def _braced(text: str, open_end: int) -> int:
    depth, i = 1, open_end
    while depth:
        depth += {"{": 1, "}": -1}.get(text[i], 0)
        i += 1
    return i


def server_block(text: str, name: str) -> str:
    for m in re.finditer(r"\bserver\s*\{", text):
        block = text[m.start():_braced(text, m.end())]
        if re.search(rf"server_name\s+{re.escape(name)}\s*;", block) and "listen 443" in block:
            return block
    raise AssertionError(f"fixture must find the {name} TLS server block")


def locations(block: str) -> list[Location]:
    """Each location in the server block.

    The body is read by counting braces, not by a pattern: `/api/`'s body
    holds `"${WINGRC_BUILD_SHA}"`, and a `[^{}]*` body skipped that location
    entirely, so every API path looked like it went to `/`.
    """
    out = []
    for m in re.finditer(r"\blocation\s+(=|\^~|~\*?)?\s*([^\s{]+)\s*\{", block):
        end = _braced(block, m.end())
        out.append(Location(m.group(1) or "", m.group(2), block[m.end():end - 1]))
    return out


def server_level(block: str) -> str:
    out = block
    for loc in locations(block):
        out = out.replace(loc.body, "")
    return out


def choose(block: str, uri: str) -> Location:
    locs = locations(block)
    exact = [loc for loc in locs if loc.modifier == "=" and loc.path == uri]
    if exact:
        return exact[0]
    prefixes = [loc for loc in locs if loc.modifier in ("", "^~") and uri.startswith(loc.path)]
    assert prefixes, f"no location matches {uri}"
    return max(prefixes, key=lambda loc: len(loc.path))


def route(block: str, uri: str) -> Outcome:
    locs = locations(block)
    if not any(loc.modifier == "=" and loc.path == uri for loc in locs):
        for loc in locs:
            if (
                loc.modifier in ("", "^~")
                and loc.path.endswith("/")
                and loc.proxy_pass
                and uri == loc.path[:-1]
            ):
                return Outcome(location=loc.name, redirect_to=loc.path)
    loc = choose(block, uri)
    target = loc.proxy_pass
    if target is None:
        return Outcome(location=loc.name)
    assert "$" not in target, f"{loc.name}: a variable in proxy_pass is not modelled"
    m = re.fullmatch(r"https?://[^/]+(/.*)?", target)
    assert m, f"{loc.name}: proxy_pass {target} is not a URL this model reads"
    uri_part = m.group(1)
    if uri_part is None:
        return Outcome(location=loc.name, upstream_path=uri)
    return Outcome(location=loc.name, upstream_path=uri_part + uri[len(loc.path):])


def seconds(loc: Location, directive: str, server: str) -> int:
    for scope in (loc.body, server):
        m = re.search(rf"\b{directive}\s+(\d+)s?\s*;", scope)
        if m:
            return int(m.group(1))
    return NGINX_DEFAULT_S
