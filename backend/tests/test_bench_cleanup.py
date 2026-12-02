"""scripts/bench-cleanup.sh: the one command Jarrod runs with sudo after a
bench cycle. It acts as root, so what it must never touch is the test:
live's snapshot directory, another project's, a symlink's target, and
anything a running container mounts. And under the bench home it hands
entries back to claude; it never removes them.

A non-owner is simulated (BENCH_OWNER names a user who owns nothing here,
BENCH_CHOWN_TO the test's own user), so the test runs unprivileged. Linux
only: the script is GNU find/stat/realpath/chown.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "bench-cleanup.sh"

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux") or not SCRIPT.exists() or shutil.which("bash") is None,
    reason="the script runs on wl-util-1 (Linux); not in the image",
)


def _tree(tmp: Path) -> dict[str, Path]:
    snap, home, outside = tmp / "snap", tmp / "bench", tmp / "outside"
    for d in (snap / "wingrc", snap / "wingrc_verify_s3a", snap / "wingrc_other",
              home / "s3a" / ".bench" / "snapshots", outside):
        d.mkdir(parents=True)
    (snap / "wingrc" / "live-set").write_text("live")
    (snap / "wingrc_verify_s3a" / "bench-set").write_text("bench")
    (home / "s3a" / ".bench" / "snapshots" / "set").write_text("bench")
    (outside / "keep").write_text("not the bench's")
    (home / "link-out").symlink_to(outside, target_is_directory=True)
    return {"snap": snap, "home": home, "outside": outside}


def _run(t: dict[str, Path], *args: str, mounted: str = "") -> subprocess.CompletedProcess:
    env = {
        **os.environ, "BENCH_HOME": str(t["home"]), "SNAP_ROOT": str(t["snap"]),
        "BENCH_OWNER": "root" if os.geteuid() != 0 else "nobody",
        "BENCH_CHOWN_TO": str(os.geteuid()), "BENCH_CHOWN_GROUP": str(os.getegid()),
        "BENCH_CLEANUP_TEST": "1", "BENCH_CLEANUP_MOUNTED": mounted,
    }
    return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True,
                          text=True, timeout=30)


def test_it_removes_a_bench_projects_snapshot_dir_and_never_lives_or_another(tmp_path):
    t = _tree(tmp_path)
    r = _run(t)
    assert r.returncode == 0, r.stderr
    assert not (t["snap"] / "wingrc_verify_s3a").exists()
    assert (t["snap"] / "wingrc" / "live-set").read_text() == "live"
    assert (t["snap"] / "wingrc_other").exists()


def test_under_the_bench_home_it_hands_back_and_removes_nothing(tmp_path):
    t = _tree(tmp_path)
    r = _run(t)
    assert r.returncode == 0, r.stderr
    assert (t["home"] / "s3a" / ".bench" / "snapshots" / "set").read_text() == "bench"
    assert f"handed back to {os.geteuid()}" in r.stdout
    assert str(t["home"] / "s3a") in r.stdout


def test_a_symlink_is_neither_acted_on_nor_followed(tmp_path):
    t = _tree(tmp_path)
    r = _run(t)
    assert r.returncode == 0, r.stderr
    assert (t["outside"] / "keep").read_text() == "not the bench's"
    assert (t["home"] / "link-out").is_symlink()
    assert "link-out" not in r.stdout


def test_a_path_a_running_container_mounts_is_skipped(tmp_path):
    t = _tree(tmp_path)
    mounted = str(t["snap"] / "wingrc_verify_s3a")
    r = _run(t, mounted=mounted)
    assert r.returncode == 0, r.stderr
    assert (t["snap"] / "wingrc_verify_s3a" / "bench-set").exists()
    assert "a running container mounts it" in r.stdout


def test_dry_run_changes_nothing(tmp_path):
    t = _tree(tmp_path)
    r = _run(t, "--dry-run")
    assert r.returncode == 0, r.stderr
    assert (t["snap"] / "wingrc_verify_s3a" / "bench-set").exists()
    assert "would remove" in r.stdout and "would hand back" in r.stdout


def test_without_sudo_it_refuses(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("running as root")
    t = _tree(tmp_path)
    env = {**os.environ, "BENCH_HOME": str(t["home"]), "SNAP_ROOT": str(t["snap"])}
    env.pop("BENCH_CLEANUP_TEST", None)
    r = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 2, "fixture must not run as root, or this test proves nothing"
    assert (t["snap"] / "wingrc_verify_s3a").exists()


# --- a plan it cannot stand behind is not printed (2026-12-02) ---
# Jarrod's dry run as wladmin could not traverse /home/claude, saw no bench
# home, and printed "1 to act on"; the sudo run then did 275. Each case
# below is a path in scope the runner cannot read. Neither run may print a
# plan or act; each names the path. Unprivileged only: root reads anyway.


def _unprivileged():
    if os.geteuid() == 0:
        pytest.skip("running as root, which can read every path")


@pytest.mark.parametrize("args", [("--dry-run",), ()], ids=["dry-run", "real-run"])
def test_a_bench_home_behind_a_directory_it_cannot_enter_stops_the_run(tmp_path, args):
    """Jarrod's case: the bench home exists, under a parent the runner
    cannot traverse (/home/claude, 750, as wladmin)."""
    _unprivileged()
    t = _tree(tmp_path / "p")
    hidden_parent = t["home"].parent / "gated"
    hidden_parent.mkdir()
    home = hidden_parent / "bench"
    shutil.move(str(t["home"]), str(home))
    t["home"] = home
    hidden_parent.chmod(0o000)
    try:
        assert not os.access(home, os.F_OK), (
            "fixture must hide the bench home or this test proves nothing"
        )
        r = _run(t, *args)
    finally:
        hidden_parent.chmod(0o755)
    assert r.returncode == 3, r.stdout + r.stderr
    assert "NO PLAN" in r.stderr and str(home) in r.stderr
    assert "would " not in r.stdout and "removed" not in r.stdout and "to act on" not in r.stdout
    assert (t["snap"] / "wingrc_verify_s3a" / "bench-set").exists()


@pytest.mark.parametrize("args", [("--dry-run",), ()], ids=["dry-run", "real-run"])
def test_an_unreadable_directory_inside_the_bench_home_stops_the_run(tmp_path, args):
    _unprivileged()
    t = _tree(tmp_path)
    locked = t["home"] / "other-bench" / "inner"
    locked.mkdir(parents=True)
    locked.chmod(0o000)
    try:
        r = _run(t, *args)
    finally:
        locked.chmod(0o755)
    assert r.returncode == 3, r.stdout + r.stderr
    assert str(locked) in r.stderr
    assert r.stdout == ""
    assert (t["snap"] / "wingrc_verify_s3a" / "bench-set").exists()


@pytest.mark.parametrize("args", [("--dry-run",), ()], ids=["dry-run", "real-run"])
def test_an_unlistable_snapshot_root_stops_the_run(tmp_path, args):
    _unprivileged()
    t = _tree(tmp_path)
    t["snap"].chmod(0o311)  # can enter, cannot list: the glob would see nothing
    try:
        r = _run(t, *args)
    finally:
        t["snap"].chmod(0o755)
    assert r.returncode == 3, r.stdout + r.stderr
    assert str(t["snap"]) in r.stderr and r.stdout == ""
    assert (t["snap"] / "wingrc_verify_s3a" / "bench-set").exists()


def test_the_dry_run_without_sudo_refuses(tmp_path):
    _unprivileged()
    t = _tree(tmp_path)
    env = {**os.environ, "BENCH_HOME": str(t["home"]), "SNAP_ROOT": str(t["snap"])}
    env.pop("BENCH_CLEANUP_TEST", None)
    r = subprocess.run(["bash", str(SCRIPT), "--dry-run"], env=env, capture_output=True,
                       text=True, timeout=30)
    assert r.returncode == 2
    assert "would " not in r.stdout and "sudo" in r.stderr


def test_the_dry_run_and_the_real_run_list_the_same_paths(tmp_path):
    t = _tree(tmp_path)
    dry = _run(t, "--dry-run")
    real = _run(t)
    assert dry.returncode == 0 and real.returncode == 0, dry.stderr + real.stderr

    def paths(out: str) -> list[str]:
        return sorted(line.rsplit(": ", 1)[1] for line in out.splitlines()
                      if line.startswith(("would ", "removed ", "handed back ")))

    assert paths(dry.stdout), "fixture must give the plan something or this test proves nothing"
    assert paths(dry.stdout) == paths(real.stdout)


def test_what_it_does_not_handle_is_listed(tmp_path):
    t = _tree(tmp_path)
    r = _run(t, "--dry-run")
    r2 = subprocess.run(
        ["bash", str(SCRIPT), "--dry-run"],
        env={**os.environ, "BENCH_HOME": str(t["home"]), "SNAP_ROOT": str(t["snap"]),
             "BENCH_OWNER": "root" if os.geteuid() != 0 else "nobody",
             "BENCH_CLEANUP_TEST": "1", "BENCH_CLEANUP_MOUNTED": "",
             "BENCH_CLEANUP_VOLUMES": "s3a_minio_data\n568e42d8"},
        capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r2.returncode == 0, r.stderr + r2.stderr
    assert "not handled here" in r.stdout
    assert str(t["snap"] / "wingrc_other") in r.stdout
    assert str(t["snap"] / "wingrc") + " " not in r.stdout, "live's own directory is not a leftover"
    assert "docker volume s3a_minio_data" in r2.stdout and "docker volume 568e42d8" in r2.stdout
