#!/usr/bin/env bash
# Deploy one exact commit to this host's compose stack, from images.
#
#   deploy/deploy.sh              # origin/main
#   deploy/deploy.sh <commit-sha> # a specific commit
#
# Replaces `git pull && docker compose build && up`. The stack runs the code
# baked into its images (docker-compose.yml no longer bind-mounts the
# checkout), so the checkout is build context only and the deployed commit
# is what /health reports for each component. See docs/deployment.md.
set -euo pipefail

cd "$(dirname "$0")/.."

if [ -e docker-compose.override.yml ]; then
  echo "refusing: docker-compose.override.yml exists -- it is for local development" >&2
  echo "and would put a bind-mounted checkout back under the running backend." >&2
  exit 1
fi
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  echo "refusing: the working tree has uncommitted changes; an image built from it" >&2
  echo "would not correspond to any commit." >&2
  git status --short --untracked-files=no >&2
  exit 1
fi

git fetch --quiet origin
ref="${1:-origin/main}"
sha="$(git rev-parse --verify "${ref}^{commit}")"
# Bash runs this script from the file it opened, and the checkout writes a
# new one, so a deploy whose target changes deploy.sh would finish with this
# copy's steps. When it does, run the target's own deploy.sh instead, once.
# The tree is clean, so HEAD's blob is the copy running now.
if [ "$(git rev-parse HEAD:deploy/deploy.sh)" != "$(git rev-parse "$sha:deploy/deploy.sh")" ]; then
  if [ -n "${WINGRC_DEPLOY_REEXEC:-}" ]; then
    echo "refusing: deploy.sh differs from $sha's even after running $sha's" >&2
    exit 1
  fi
  git checkout --quiet --detach "$sha"
  echo "deploy.sh differs at $sha; running that one"
  WINGRC_DEPLOY_REEXEC=1 exec bash deploy/deploy.sh "$sha"
fi
git checkout --quiet --detach "$sha"
echo "deploying $sha"

export WINGRC_BUILD_SHA="$sha"
docker compose build backend worker nginx provision
# Provisioning first, and explicitly: the `up` below is --no-deps, so the
# backend's depends_on on `provision` never runs it. It holds MinIO's root,
# makes the bucket and the app's scoped account, and exits; a failure stops
# the deploy here, with the old containers still serving (app/provision.py).
docker compose run --rm --no-deps -T provision
# Recreating the worker ends a baseline generate it is running; the job is
# recorded failed, naming the step, for its starter to Retry
# (backend/app/generate_jobs.py). Said here, not waited for. Asked of the
# backend still running, so a deploy from before the command existed says
# it could not ask, rather than nothing.
if open_generates="$(docker compose exec -T backend wingrc generate-jobs-open 2>/dev/null)"; then
  if [ -n "$open_generates" ]; then
    echo "WARNING: generate: restarting the worker ends these baseline generates;"
    echo "  each is recorded failed and can be retried:"
    printf '%s\n' "$open_generates" | sed 's/^/  /'
  fi
else
  echo "WARNING: generate: could not list open baseline generates from the running backend"
fi
# --no-deps is not optional: see docs/deployment.md (it once recreated db).
docker compose up -d --no-deps backend worker nginx

# A record per deploy, next to nothing else: what was deployed, from which
# images, and a vulnerability scan of *those* images. CI scans an image it
# builds and discards; this attaches a scan to the artifact actually serving
# requests. Report-only, like CI's own Trivy step -- a scan that cannot run
# is noted in the record, never a reason to undo a healthy deploy.
TRIVY_IMAGE="aquasec/trivy:0.69.3"
# Findings, distinct advisories and per-severity counts, read from Trivy's
# JSON. A count it cannot compute says so; it is never a guess.
scan_counts() {
  python3 - "$1" <<'PY' 2>/dev/null || echo "counts unavailable (python3 could not read $1)"
import collections, json, sys
results = json.load(open(sys.argv[1])).get("Results") or []
vulns = [v for r in results for v in (r.get("Vulnerabilities") or [])]
sev = collections.Counter(v["Severity"] for v in vulns)
order = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN")
print("%d findings, %d distinct advisories (%s)" % (
    len(vulns), len({v["VulnerabilityID"] for v in vulns}),
    ", ".join("%s %d" % (s, sev.get(s, 0)) for s in order)))
PY
}
record_deploy() {
  local dir id
  dir="${WINGRC_DEPLOY_RECORD_DIR:-$HOME/wingrc-deploys}/$(date -u +%Y%m%dT%H%M%SZ)-${sha:0:12}"
  mkdir -p "$dir"
  {
    echo "commit:   $sha"
    echo "deployed: $(date -u +%Y-%m-%dT%H:%M:%SZ) by $(id -un)"
    echo "health:   $1"
    printf '%s\n' "$waited" | sed 's/^/wait:     /'
    [ -z "${warned:-}" ] || printf '%s\n' "$warned"
    [ -z "${probed:-}" ] || printf '%s\n' "$probed"
    for svc in backend worker nginx; do
      # The image IDs are what tell a changed base from a new advisory when
      # two records' scans differ, so a failed lookup says so, not blank.
      id="$(docker compose images -q "$svc" 2>/dev/null | head -1 || true)"
      echo "image:    $svc ${id:-unknown (docker compose images printed nothing)}"
    done
  } > "$dir/deploy.txt"
  local project
  project="$(docker compose config --format json 2>/dev/null \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["name"])' 2>/dev/null || echo wingrc)"
  # The JSON is the record, and the counts come from it. The table is
  # rendered from that same JSON for a person to read. Trivy's table merges
  # repeated cells down a column, so counting its rows undercounted: on
  # 2026-10-26 it gave 2 CRITICAL for a real 4, and 29 HIGH for 73.
  # Output goes through stdout, so every file in the record is this
  # user's, not the container's root.
  trivy() {
    docker run --rm -v /var/run/docker.sock:/var/run/docker.sock -v trivy-cache:/root/.cache/ \
      -v "$dir:/record:ro" "$TRIVY_IMAGE" "$@"
  }
  for svc in backend nginx; do
    if trivy image --quiet --scanners vuln --format json "${project}-${svc}:latest" \
         > "$dir/trivy-$svc.json" 2> "$dir/trivy-$svc.err"; then
      trivy convert --format table "/record/trivy-$svc.json" > "$dir/trivy-$svc.txt" 2>> "$dir/trivy-$svc.err" \
        || echo "scan $svc: table not rendered (see $dir/trivy-$svc.err)"
      echo "scan $svc: $(scan_counts "$dir/trivy-$svc.json") -> $dir/trivy-$svc.json" | tee -a "$dir/deploy.txt"
    else
      echo "scan $svc: did not run (see $dir/trivy-$svc.err); deploy stands" | tee -a "$dir/deploy.txt"
    fi
  done
  echo "deploy record: $dir"
}

# Asked through nginx, not backend:8000: nginx is one of the three components
# /health reports, and it is visible only on a request that came through it.
# "ok" means backend, nginx and worker are all known and on one commit
# (backend/app/health.py). health-gate.sh parses the body and reads the
# top-level status and each component: never grep it, because a nested
# "status" (the snapshots block) matched the old grep for any deploy.
# Every refused try is logged with the gate's reason, and the lines go into
# the deploy record: what the wait saw is evidence only at the moment it
# happens (2026-11-06's worker came up about 31 s after the backend, and
# nothing recorded the tries in between).
echo "waiting for /health to report $sha for backend, nginx and worker ..."
waited=""
start=$SECONDS
for try in $(seq 60); do
  body="$(docker compose exec -T nginx curl -sk --max-time 3 https://localhost/api/health 2>/dev/null || true)"
  if reason="$(printf '%s' "$body" | bash deploy/health-gate.sh "$sha" 2>&1)"; then
    waited+="try $try, $((SECONDS - start))s: accepted"
    echo "$body"
    echo "deployed $sha"
    # What is wrong and fixable (deploy/health-warnings.sh); never a reason
    # to fail a deploy that the gate accepted.
    warned="$(printf '%s' "$body" | bash deploy/health-warnings.sh || echo "WARNING: health: health-warnings.sh failed")"
    [ -z "$warned" ] || echo "$warned"
    # Every GET route asked through nginx without a session: a protected
    # one must answer 401 or 403, and none may redirect. A redirect is what
    # this exists to catch, so it never accepts one (backend/app/route_probe.py,
    # which also says what it does not cover). Lines, never a failed deploy.
    if ! probed="$(docker compose exec -T backend wingrc route-probe 2>&1)"; then
      probed="${probed}"$'\n'"WARNING: route: the route probe did not finish"
    fi
    echo "$probed"
    record_deploy "$body"
    exit 0
  fi
  line="try $try, $((SECONDS - start))s: refused: ${reason:-no reason given}"
  echo "$line"
  waited+="$line"$'\n'
  sleep 5
done
echo "deploy did not become healthy at $sha within 5 minutes; last /health:" >&2
echo "$body" >&2
exit 1
