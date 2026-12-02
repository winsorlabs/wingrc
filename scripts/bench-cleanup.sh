#!/usr/bin/env bash
# Clear what a bench cycle on wl-util-1 leaves that `claude` cannot clear
# itself. Run by Jarrod after a bench cycle:
#
#   sudo scripts/bench-cleanup.sh --dry-run   # the plan: every path, nothing done
#   sudo scripts/bench-cleanup.sh             # the same plan, acted on
#
# The dry run needs sudo too, and refuses without it (2026-12-02). Run as
# wladmin it could not traverse /home/claude (750), saw no bench home, and
# printed "1 to act on" for a run that did 275. A dry run is what is
# trusted before acting, so it must see everything the real run would:
# both runs build the plan the same way, and if any path in scope cannot
# be read, neither prints a plan or acts; each names the paths it could
# not read. tests/test_bench_cleanup.py holds both.
#
# Two places, and nothing else (docs/bench-stack-verification.md, "After a
# bench cycle", says why each is not claude's):
#   1. /var/lib/wingrc-snapshots/wingrc_verify_*: a bench project's
#      snapshot directory, made there when the bench did not point
#      WINGRC_SNAPSHOT_DIR into its clone. REMOVED: it is bench data in a
#      directory claude cannot write. Never `wingrc` (live's) or any name
#      not starting wingrc_verify_.
#   2. Under /home/claude/bench, the topmost entries claude does not own: a
#      snapshot directory snapshot.sh handed to the image's user (uid
#      10001, 0700), or files a container wrote as root (node_modules,
#      logs, screenshots). HANDED BACK to claude (chown), not removed:
#      some are a bench's only copy of its output, and what to keep is
#      claude's to decide in its own directory, which it then can.
# What it does not handle, it lists at the end as "not handled": every
# other entry under the snapshot root but live's, and every docker volume
# no container uses. A clean run is not a clean host.
#
# It skips anything a running container mounts (a bench still running) and
# never follows a symlink. It is not a boundary against claude, whose
# docker group is root-equivalent on this host already; it is the
# permission, used by the person who holds it.
#
# BENCH_HOME, BENCH_OWNER, SNAP_ROOT, BENCH_CHOWN_TO/_GROUP and BENCH_CLEANUP_TEST
# (with BENCH_CLEANUP_MOUNTED and BENCH_CLEANUP_VOLUMES standing in for
# docker) are for tests/test_bench_cleanup.py only.
set -euo pipefail

BENCH_HOME="${BENCH_HOME:-/home/claude/bench}"
BENCH_OWNER="${BENCH_OWNER:-claude}"
BENCH_CHOWN_TO="${BENCH_CHOWN_TO:-$BENCH_OWNER}"
BENCH_CHOWN_GROUP="${BENCH_CHOWN_GROUP:-$BENCH_CHOWN_TO}"
SNAP_ROOT="${SNAP_ROOT:-/var/lib/wingrc-snapshots}"

dry=0
case "${1:-}" in
  --dry-run) dry=1 ;;
  "") ;;
  *) echo "usage: sudo bench-cleanup.sh [--dry-run]" >&2; exit 2 ;;
esac
if [ "$(id -u)" -ne 0 ] && [ -z "${BENCH_CLEANUP_TEST:-}" ]; then
  echo "bench-cleanup.sh: run with sudo, --dry-run included. Without it the" >&2
  echo "plan cannot see every path the real run would act on." >&2
  exit 2
fi

# Sources of every running container's mounts. Without docker there is no
# way to tell a running bench from a finished one, so refuse.
if [ -n "${BENCH_CLEANUP_TEST:-}" ]; then
  mounted="${BENCH_CLEANUP_MOUNTED:-}"
  idle_volumes="${BENCH_CLEANUP_VOLUMES:-}"
elif command -v docker > /dev/null 2>&1; then
  mounted="$(docker ps -q | xargs -r docker inspect -f '{{range .Mounts}}{{.Source}}{{"\n"}}{{end}}' | sort -u)"
  idle_volumes="$(docker volume ls -q --filter dangling=true | sort)"
else
  echo "bench-cleanup.sh: docker not found; cannot tell which paths a running bench uses" >&2
  exit 2
fi

unreadable=()

# A directory in scope: absent is fine, present and readable is fine,
# anything else (a parent it cannot traverse, no read or search on it) is
# recorded, and stops the run before any plan is printed.
check_dir() {
  local d=$1 err
  if err="$(stat -c %F -- "$d" 2>&1)"; then
    if [ ! -r "$d" ] || [ ! -x "$d" ]; then unreadable+=("$d (cannot list it)"); return 1; fi
    return 0
  fi
  case "$err" in
    *"No such file or directory"*) return 1 ;;
    *) unreadable+=("$d (${err##*: })"); return 1 ;;
  esac
}

in_use() {  # $1 is, contains, or lies inside a mounted path
  local m
  while IFS= read -r m; do
    [ -n "$m" ] || continue
    case "$m/" in "$1/"*) return 0 ;; esac
    case "$1/" in "$m/"*) return 0 ;; esac
  done <<< "$mounted"
  return 1
}

unchanged() {  # $1 resolves to itself: no symlink anywhere in it
  local r
  r="$(realpath -e -- "$1" 2>/dev/null)" || return 1
  [ "$r" = "$1" ]
}

# --- build the plan; print nothing until it is complete ---

plan=()       # "verb<TAB>info<TAB>path"
skips=()      # printed lines
not_handled=()

if check_dir "$SNAP_ROOT"; then
  for p in "$SNAP_ROOT"/* "$SNAP_ROOT"/.[!.]*; do
    [ -e "$p" ] || [ -L "$p" ] || continue
    name=${p##*/}
    case "$name" in
      wingrc) ;;
      wingrc_verify_*)
        if [ -L "$p" ] || [ "$(dirname "$p")" != "$SNAP_ROOT" ]; then
          skips+=("skip (a symlink in its path): $p")
        else
          plan+=("remove"$'\t'"$p")
        fi ;;
      *) not_handled+=("$p (not wingrc_verify_*; this script removes only those)") ;;
    esac
  done
fi

if check_dir "$BENCH_HOME"; then
  errf="$(mktemp)"; listf="$(mktemp)"
  trap 'rm -f "$errf" "$listf"' EXIT
  rc=0
  find -P "$BENCH_HOME" -mindepth 1 -xdev ! -user "$BENCH_OWNER" ! -type l -prune -print0 \
    > "$listf" 2> "$errf" || rc=$?
  if [ "$rc" -ne 0 ] || [ -s "$errf" ]; then
    while IFS= read -r line; do unreadable+=("$line"); done < "$errf"
    [ -s "$errf" ] || unreadable+=("$BENCH_HOME (find exited $rc)")
  fi
  while IFS= read -r -d '' p; do plan+=("hand back"$'\t'"$p"); done < "$listf"
fi

final=()
for entry in "${plan[@]+"${plan[@]}"}"; do
  verb=${entry%%$'\t'*}; p=${entry#*$'\t'}
  if ! unchanged "$p"; then skips+=("skip (a symlink in its path): $p"); continue; fi
  if in_use "$p"; then skips+=("skip (a running container mounts it): $p"); continue; fi
  duerr="$(mktemp)"
  if ! size="$(du -sh -- "$p" 2> "$duerr" | cut -f1)" || [ -s "$duerr" ] || [ -z "$size" ]; then
    if [ -s "$duerr" ]; then
      while IFS= read -r line; do unreadable+=("$line"); done < "$duerr"
    else
      unreadable+=("$p (cannot measure it)")
    fi
    rm -f "$duerr"; continue
  fi
  rm -f "$duerr"
  final+=("$verb"$'\t'"uid $(stat -c '%u (%U), mode %a' -- "$p"), $size"$'\t'"$p")
done

if [ "${#unreadable[@]}" -gt 0 ]; then
  echo "bench-cleanup: NO PLAN. These paths are in scope and could not be read," >&2
  echo "so any count would leave them out:" >&2
  printf '  %s\n' "${unreadable[@]}" >&2
  exit 3
fi

# --- the plan, then (unless a dry run) the acts ---

acted=0
for entry in "${final[@]+"${final[@]}"}"; do
  verb=${entry%%$'\t'*}; rest=${entry#*$'\t'}; info=${rest%%$'\t'*}; p=${rest#*$'\t'}
  if [ "$dry" -eq 1 ]; then
    echo "would $verb ($info): $p"
  elif [ "$verb" = remove ]; then
    rm -rf --one-file-system -- "$p"; echo "removed ($info): $p"
  else
    chown -R --no-dereference "$BENCH_CHOWN_TO:$BENCH_CHOWN_GROUP" -- "$p"; echo "handed back to $BENCH_CHOWN_TO ($info): $p"
  fi
  acted=$((acted + 1))
done
for s in "${skips[@]+"${skips[@]}"}"; do echo "$s"; done
echo "bench-cleanup: $acted $([ "$dry" -eq 1 ] && echo "to act on" || echo "done"), ${#skips[@]} skipped"

while IFS= read -r v; do
  [ -n "$v" ] && not_handled+=("docker volume $v (no container uses it; this script removes no volume)")
done <<< "$idle_volumes"
if [ "${#not_handled[@]}" -gt 0 ]; then
  echo "not handled here, so not cleared by this run (${#not_handled[@]}):"
  printf '  %s\n' "${not_handled[@]}"
fi
