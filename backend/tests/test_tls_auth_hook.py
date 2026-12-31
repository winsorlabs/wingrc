"""deploy/tls/auth-hook.sh: the wait between "add these TXT records" and
Let's Encrypt's validation.

On 2026-12-30 the records were added in another zone, and a run waited
its full hour on names that answered NXDOMAIN from its first check. "The
name does not exist" and "the name exists but this value is not served
yet" were one state to the hook. These run the real file against a
stand-in nslookup that answers as busybox's does (the certbot image's
nslookup is busybox; its lines were read from that image on wl-util-1),
and hold the two apart (docs/roadmap.md, item W, "The second renewal").
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
HOOK = REPO / "deploy" / "tls" / "auth-hook.sh"
DEV = "_acme-challenge.dev.wingrc.us"
STORAGE = "_acme-challenge.storage.dev.wingrc.us"

# Answers by FAKE_MODE; FAKE_ABSENT_NAME makes one name absent whatever
# the mode, and FAKE_ABSENT_NS makes one nameserver say NXDOMAIN.
FAKE_NSLOOKUP = r"""#!/bin/sh
kind="$1"; name="$2"; server="$3"
if [ "$kind" = "-type=NS" ]; then
  printf 'Server:\t\t1.1.1.1\n\n'
  printf '%s\tnameserver = ns1.test\n' "$name"
  printf '%s\tnameserver = ns2.test\n' "$name"
  exit 0
fi
echo x >> "$FAKE_DIR/calls"
calls=$(wc -l < "$FAKE_DIR/calls")
header() { printf 'Server:\t\t%s\nAddress:\t192.0.2.1:53\n\n' "$server"; }
nxdomain() { header; printf "** server can't find %s: NXDOMAIN\n\n" "$name"; exit 1; }
answer() { header; printf '%s\ttext = "%s"\n' "$name" "$1"; exit 0; }
[ "$name" = "${FAKE_ABSENT_NAME:-}" ] && nxdomain
[ "$server" = "${FAKE_ABSENT_NS:-}" ] && nxdomain
case "$FAKE_MODE" in
  absent) nxdomain ;;
  no_txt) header; exit 0 ;;
  other_value) answer "left-from-an-earlier-run" ;;
  unreachable) echo ";; connection timed out; no servers could be reached"; exit 1 ;;
  served) answer "$FAKE_VALUE" ;;
  absent_then_served) [ "$calls" -le 4 ] && nxdomain; answer "$FAKE_VALUE" ;;
esac
exit 9
"""


def _hook(tmp_path, mode, *, absent=0, wait=0, names=("dev.wingrc.us",), **fake):
    sh = shutil.which("sh")
    if sh is None or not HOOK.exists():
        pytest.skip("needs sh and deploy/ (an image build has no deploy/)")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_path = bin_dir / "nslookup"
    fake_path.write_text(FAKE_NSLOOKUP, encoding="utf-8", newline="\n")
    fake_path.chmod(0o755)
    tls = tmp_path / "tls"
    tls.mkdir()
    env = {
        **os.environ,
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
        "TLS_DIR": tls.as_posix(),
        "FAKE_DIR": tls.as_posix(),
        "FAKE_MODE": mode,
        "FAKE_VALUE": "the-value",
        "CERTBOT_VALIDATION": "the-value",
        "TLS_ABSENT_SECONDS": str(absent),
        "TLS_WAIT_SECONDS": str(wait),
        "TLS_POLL_SECONDS": "0",
        **{k.upper(): v for k, v in fake.items()},
    }
    result = None
    for i, name in enumerate(names):
        remaining = len(names) - 1 - i
        result = subprocess.run(
            [sh, str(HOOK)], text=True, capture_output=True, timeout=30,
            env={**env, "CERTBOT_DOMAIN": name, "CERTBOT_REMAINING_CHALLENGES": str(remaining)},
        )
        if remaining:
            assert result.returncode == 0, result.stderr
    failure = tls / "failure.txt"
    return result, (failure.read_text(encoding="utf-8") if failure.exists() else "")


def test_a_name_no_nameserver_has_fails_once_the_time_to_add_it_is_over(tmp_path):
    """Not after the long wait: with an hour allowed and no time left to
    add the record, it stops at the first check. A hook that waited would
    hit this test's 30 s limit."""
    result, failure = _hook(tmp_path, "absent", absent=0, wait=3600)
    assert result.returncode == 1
    assert f"does not exist on any wingrc.us nameserver (NXDOMAIN from each): {DEV}" in failure
    assert "a different zone" in failure
    assert failure.strip() in result.stderr


def test_a_name_added_inside_the_time_allowed_is_waited_for(tmp_path):
    """NXDOMAIN is also what every run sees before the person has added
    anything, so it must not fail at once."""
    result, failure = _hook(tmp_path, "absent_then_served", absent=3600, wait=3600)
    assert result.returncode == 0, result.stderr
    assert failure == ""


def test_served_on_every_nameserver_passes(tmp_path):
    result, failure = _hook(tmp_path, "served", absent=0, wait=0)
    assert result.returncode == 0, result.stderr
    assert failure == ""


@pytest.mark.parametrize("mode", ["no_txt", "other_value", "unreachable"])
def test_a_name_that_is_not_shown_absent_keeps_the_long_wait(tmp_path, mode):
    """The name exists without this value, or the lookup failed: neither
    is "does not exist", so neither takes the short limit. Each ends at
    the long one, here zero, saying it timed out."""
    result, failure = _hook(tmp_path, mode, absent=0, wait=0)
    assert result.returncode == 1
    assert failure.startswith(f"timed out: {DEV} not on ns")
    assert "does not exist" not in failure


def test_absent_on_one_nameserver_only_is_propagation(tmp_path):
    result, failure = _hook(tmp_path, "served", absent=0, wait=0, fake_absent_ns="ns2.test")
    assert result.returncode == 1
    assert failure.startswith(f"timed out: {DEV} not on ns2.test")
    assert "does not exist" not in failure


def test_one_absent_name_of_two_is_named_alone(tmp_path):
    result, failure = _hook(
        tmp_path, "served", absent=0, wait=3600,
        names=("dev.wingrc.us", "storage.dev.wingrc.us"), fake_absent_name=STORAGE,
    )
    assert result.returncode == 1
    first = failure.splitlines()[0]
    assert first.endswith(f"(NXDOMAIN from each): {STORAGE}")
    assert DEV not in first


# --- renew.sh: the link a person follows -----------------------------------

RENEW = REPO / "deploy" / "tls" / "renew.sh"
ZONE_URL = "https://dns.example/a/1/domains/wingrc.us/records"


def _renew(tmp_path, *, env_url=None, dotenv=None):
    """Runs renew.sh as far as its first look at what nginx serves, which a
    stand-in openssl fails, so no certbot and no docker are reached."""
    bash = shutil.which("bash")
    if bash is None or not RENEW.exists():
        pytest.skip("needs bash and deploy/ (an image build has no deploy/)")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("openssl", "docker"):
        stand_in = bin_dir / tool
        stand_in.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8", newline="\n")
        stand_in.chmod(0o755)
    compose = tmp_path / "compose"
    compose.mkdir()
    if dotenv is not None:
        (compose / ".env").write_text(dotenv, encoding="utf-8", newline="\n")
    env = {k: v for k, v in os.environ.items() if k != "TLS_DNS_ZONE_URL"}
    env["PATH"] = str(bin_dir) + os.pathsep + env["PATH"]
    env["WINGRC_COMPOSE_DIR"] = compose.as_posix()
    if env_url is not None:
        env["TLS_DNS_ZONE_URL"] = env_url
    return subprocess.run([bash, str(RENEW)], text=True, capture_output=True, timeout=30, env=env)


REFUSED = "TLS_DNS_ZONE_URL must be"
STARTED = "nothing is served on"


def test_renew_does_not_start_without_the_zones_page(tmp_path):
    result = _renew(tmp_path)
    assert result.returncode == 1
    assert REFUSED in result.stderr and "Nothing was started." in result.stderr
    assert STARTED not in result.stderr


@pytest.mark.parametrize("url", [
    "https://dns.example/a/1/domains/winsorlabs.us/records",
    "https://dns.example/a/1/domains/notwingrc.us/records",
    "http://dns.example/a/1/domains/wingrc.us/records",
    "wingrc.us",
])
def test_renew_refuses_a_page_that_is_not_this_zones(tmp_path, url):
    """The 2026-12-30 failure was the other zone on the same account, so a
    link to it must not be printed as the place to go."""
    result = _renew(tmp_path, env_url=url)
    assert result.returncode == 1
    assert REFUSED in result.stderr
    assert STARTED not in result.stderr


def test_renew_takes_the_page_from_the_environment_or_the_deployments_env_file(tmp_path):
    (tmp_path / "a").mkdir()
    from_env = _renew(tmp_path / "a", env_url=ZONE_URL)
    assert REFUSED not in from_env.stderr and STARTED in from_env.stderr
    (tmp_path / "b").mkdir()
    from_file = _renew(tmp_path / "b", dotenv=f"OTHER=1\nTLS_DNS_ZONE_URL={ZONE_URL}\n")
    assert REFUSED not in from_file.stderr and STARTED in from_file.stderr
