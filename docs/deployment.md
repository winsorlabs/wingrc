# Deployment guide

A baseline walkthrough for standing up a new WinGRC instance: clone, configure,
bring the stack up behind nginx, and get HTTPS working. Written to be generic —
follow it for any deployment, not a specific server. Replace every
`YOUR_HOSTNAME` / `YOUR_EMAIL` placeholder with real values as you go.

Per [ADR 0005](adr/0005-deployment-topology-per-msp-not-shared-saas.md), each
WinGRC deployment is a dedicated instance for one MSP (and the client
organizations they serve) — not shared multi-tenant infrastructure. Each
deployment gets its own hostname and TLS configuration, which is what this
guide sets up.

**Every step that changes something says what it prints** (2026-11-25).
Read the output against it before the next step. If it differs, stop:
the step did something other than what the guide meant. In live's move
off MinIO's root, `generate-env.sh` was expected to print two names and
printed three, and that line is what stopped the move before a restart
(`docs/roadmap.md`, "The app reaches MinIO as root", the move). A step
that says only what to run cannot be checked by the person running it.
A step added to this guide says what it prints.

## Prerequisites

- A Ubuntu server (local or cloud — your choice) with **Docker**, **Docker
  Compose**, and **git** installed. Nothing else is assumed.
- Two DNS names pointed at this server: `YOUR_HOSTNAME` (the app) and
  `storage.YOUR_HOSTNAME` (logo and vendor-document downloads; evidence
  streams through the app). Both are required — see
  the comment block at the top of `deploy/nginx/nginx.conf` for why a
  separate storage subdomain exists rather than a path on the main hostname.
- Access to your DNS provider to create TXT records (for certificate
  issuance) and A/AAAA records for the two hostnames above.

## 1. Clone and configure

```bash
git clone <this-repo-url> wingrc
cd wingrc
cp .env.example .env
chmod 600 .env
deploy/generate-env.sh --fresh
```

It prints `would fill:` with the eight secrets in the table below, each
`(empty)`, then `filled:` with the same eight names, and never a value.

**Keep `.env` at mode 600, or 640 with a group only operators are in.** It
holds every credential below, and it never goes in git.

**Required values: `docker compose` refuses to start while any is empty,
and names it.** None has a default. The defaults this repository used to
carry were public, so a deployment that kept one ran on a credential
anyone could read (`docs/roadmap.md`, "The compose file ships default
credentials").

`deploy/generate-env.sh` fills the secrets it is told to, each with a
fresh random value: `--fresh` for all of them, on a new `.env` only, or
the names, on an existing one. Before it writes, it prints what it will
fill and whether each is absent or empty; `--dry-run` stops there. It
never prints a value, and it refuses a name that already has one. Until
2026-11-25, run with no arguments, it filled every empty secret it
knew, which on an existing deployment can be one nobody asked for.
**Copy each generated value into a password manager off this host
before you rely on the deployment.**

| Variable | What it is | Generated |
|---|---|---|
| `WINGRC_ENVIRONMENT` | `production` or `development`; nothing else is accepted. `production` puts `Secure` on every cookie. Use it for any deployment served over HTTPS. | **No: set it yourself.** It is a decision, not a secret. |
| `POSTGRES_PASSWORD` | The database owner's password. The owner owns every table and bypasses row-level security. Postgres reads it only when its volume is first initialised. **URL-safe characters only** (letters, digits, `-`, `_`): compose places it in a connection URL. | Yes |
| `WINGRC_APP_DB_PASSWORD` | The password of `wingrc_app`, the role requests are served as. Row-level security applies to it, which is what keeps one tenant's rows from another's in the database itself. The backend sets the role's password to this value whenever it starts and finds the role cannot connect, so changing it here and redeploying changes it. URL-safe characters only. | Yes |
| `MINIO_ROOT_USER`, `MINIO_ROOT_PASSWORD` | MinIO's root credentials. Also read at first start. Only `minio` and the one-shot `provision` container hold them (see "Provisioning"). | Yes |
| `WINGRC_STORAGE_ACCESS_KEY`, `WINGRC_STORAGE_SECRET_KEY` | The app's own storage account, which provisioning makes. It may read, write and delete the bucket's objects and nothing else. It must not be MinIO's root pair. Until 2026-11-23 it had to be. | Yes: `wingrc-app` and a random secret |
| `WINGRC_AUTH_FLOW_SECRET` | Signs the sign-in state cookies. At least 32 characters; the backend refuses sign-in without a usable one. Changing it only fails sign-ins in progress, never a session. | Yes |
| `WINGRC_CREDENTIAL_ENCRYPTION_KEYS` | Encrypts stored integration credentials (Liongard, SMTP, the AI provider) at rest, as `label:fernetkey`. **Lose it and every stored credential is lost**; a database backup does not include it. Rotate with `wingrc rotate-credential-keys`. | Yes |

To generate one by hand instead:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"      # a password or the state-cookie key
python3 -c "import base64,os; print('prod:' + base64.urlsafe_b64encode(os.urandom(32)).decode())"  # a Fernet key
```

**These values are read once.** Changing `POSTGRES_PASSWORD` or
`MINIO_ROOT_PASSWORD` in `.env` after the first start does nothing to the
running service. An existing deployment follows "Moving off a default
credential", below.

**Also set:**

- `WINGRC_STORAGE_PUBLIC_ENDPOINT=https://storage.YOUR_HOSTNAME`
- `MINIO_SERVER_URL=https://storage.YOUR_HOSTNAME`
- `WINGRC_PUBLIC_URL=https://YOUR_HOSTNAME`: the URL a browser uses to
  reach this deployment. Without it, invite and reset emails and the
  review-cycle and SPRS-reminder notifications fall back to a body with no
  link (`config.py`'s docstring on this setting). Both `backend` and
  `worker` read it; recreate both after setting it.

## 2. Obtain a TLS certificate (DNS-01)

Let's Encrypt's DNS-01 challenge is used so no port needs to be open before
the stack is even running. Certs land in a named Docker volume,
`wingrc_certs`, which nginx later mounts read-only. Pick whichever path
matches your DNS provider:

### 2a. Automated, if your DNS provider supports a scoped API token

Most providers have a certbot DNS plugin (`certbot-dns-cloudflare`,
`certbot-dns-route53`, `certbot-dns-digitalocean`, etc.). General shape:

```bash
docker volume create wingrc_certs
docker run --rm \
  -v wingrc_certs:/etc/letsencrypt \
  -v "$(pwd)/dns-credentials.ini:/dns-credentials.ini:ro" \
  certbot/dns-<your-provider> certonly \
  --dns-<your-provider> --dns-<your-provider>-credentials /dns-credentials.ini \
  -d YOUR_HOSTNAME -d storage.YOUR_HOSTNAME \
  --agree-tos -m YOUR_EMAIL --no-eff-email
```

Keep `dns-credentials.ini` out of git (it holds the scoped API token) and
scope the token to DNS-edit only, nothing broader.

### 2b. Manual, if your provider doesn't support a scoped token

Some providers (e.g. DNSimple on personal-tier plans) don't offer scoped API
tokens, so an unscoped token isn't worth issuing just for this. Run certbot
interactively instead and add the TXT record it gives you by hand:

```bash
docker volume create wingrc_certs
docker run -it --rm \
  -v wingrc_certs:/etc/letsencrypt \
  certbot/certbot certonly \
  --manual --preferred-challenges dns \
  -d YOUR_HOSTNAME -d storage.YOUR_HOSTNAME \
  --agree-tos -m YOUR_EMAIL --no-eff-email
```

Certbot pauses and prints a TXT record value for `_acme-challenge.YOUR_HOSTNAME`
(and again for the storage subdomain — one certificate, two names, two TXT
records). Add each in your DNS provider's dashboard, wait for propagation
(check with `dig TXT _acme-challenge.YOUR_HOSTNAME`), then continue.

Either way, this issues one certificate covering both hostnames, which is
what `deploy/nginx/nginx.conf` expects (`/etc/letsencrypt/live/YOUR_HOSTNAME/`).

## 3. Point the nginx config at your hostname

Edit `deploy/nginx/nginx.conf` and replace every `YOUR_HOSTNAME` with your
real hostname.

## 4. Bring up the stack

```bash
docker compose up --build -d
```

The backend's start (`backend/start.sh`) runs migrations as the owner,
sets `wingrc_app`'s password from `WINGRC_APP_DB_PASSWORD`, then serves
as `wingrc_app`. Check that it did: `/health` reports the role it
answers on, and **`database_role.row_level_security` must read
`enforced`**:

```bash
docker compose exec -T backend python -c "import json,urllib.request; print(json.load(urllib.request.urlopen('http://localhost:8000/health'))['database_role'])"
```

Anything else reads `bypassed:` and names why.

Before the backend started, compose ran the one-shot `provision`
container. It made the storage bucket and the app's storage account, and
exited (see "Provisioning"). `/health` reports that account too, and
**`storage_account.access` must read `scoped`**:

```bash
docker compose exec -T backend python -c "import json,urllib.request; print(json.load(urllib.request.urlopen('http://localhost:8000/health'))['storage_account'])"
```

`unscoped:` says what the account is granted beyond the app's needs.
The backend refuses to start without its bucket, and the refusal names
`provision`; it never creates the bucket itself.

Then load the control
catalog and create the first administrator. Both run as the owner,
because there is no organization yet for row-level security to scope
to (see "The CLI runs as the app role", below):

```bash
docker compose exec -T backend sh -c 'WINGRC_DATABASE_URL="$WINGRC_MIGRATION_DATABASE_URL" wingrc seed-catalog'
docker compose exec backend sh -c 'WINGRC_DATABASE_URL="$WINGRC_MIGRATION_DATABASE_URL" wingrc-admin --org "Your MSP" --email you@example.com --display-name "Your Name"'
```

The second prompts for a password. MFA enrolment happens at the first
sign-in. `wingrc-admin` has one command, so it takes no command name;
`wingrc-admin bootstrap-admin` is refused as an extra argument.

The `wingrc_certs` volume must already exist (step 2) — nginx's compose
service declares it `external: true` and won't create it for you.

## 5. Verify HTTPS end-to-end

- Visit `https://YOUR_HOSTNAME` — the app loads with a valid certificate (no
  browser warning).
- Log in, then attach or open a piece of evidence and confirm the download
  actually completes. This exercises the presigned-URL signature path
  through `storage.YOUR_HOSTNAME`, not just "nginx returns 200" — a broken
  Host-header or path mismatch here fails as a signature error on download,
  not as a proxy error. Don't skip this check.

## 6. Renewal (manual, ~every 60 days)

Let's Encrypt certs are valid 90 days. No renewal cron or systemd timer is
set up by this repo — re-run the same certbot command from step 2 roughly
every 60 days, then:

```bash
docker compose restart nginx
```

so nginx picks up the refreshed files from the volume. Set yourself a
recurring reminder; there's no automated fallback if it's missed.

## 7. Updating an existing deployment

Written 2026-09-12 after the first real deploy that carried a
data-modifying migration against a live tenant (the `Product.is_published`
backfill, migration `0039`) — three slices had accumulated on `main`
without a documented update procedure, which is exactly the kind of drift
that turns a routine deploy into an improvised one. Follow this for every
update from here on rather than re-deriving it.

### 7a. Back up first — non-negotiable for any deploy carrying a migration

Never skip this because "it's just a schema change" — `0039` looked like a
trivial `UPDATE ... SET is_published = true`, and it was exactly the
migration that could have silently emptied a live tenant's Tools panel if
the backfill's `WHERE` clause were wrong. Back up before every migrating
deploy, not just ones that look risky in advance.

```bash
docker exec <backend-container> sh -c \
  'pg_dump --format=custom --file /backups/pre-deploy-<label>-$(date -u +%Y%m%dT%H%M%SZ).dump "postgresql://<user>:<password>@db:5432/<dbname>"'
```

Notes:
- Use a **plain** `postgresql://` URL, not the app's `postgresql+psycopg://`
  SQLAlchemy driver string — `pg_dump` doesn't understand the `+psycopg`
  suffix and fails closed with a confusing "socket not found" error if you
  paste `$WINGRC_DATABASE_URL` in directly.
- `--format=custom` (not plain SQL), matching `cli.py`'s own
  `_preflight_backup` convention for `reset-dev`: `pg_restore`-loadable, so
  a bad migration can be recovered by loading into a scratch database and
  selectively restoring rows, not just a destructive wholesale restore
  over the live database.
- The destination is `/backups` inside the backend container, which maps
  to the `backend_backups` named volume — it survives the container
  recreate this same deploy is about to do.
- **Verify the dump, don't just trust exit code 0.** A failed connection
  can still leave a zero-byte file on disk before erroring. Confirm both:
  ```bash
  docker exec <backend-container> ls -la /backups/
  docker exec <backend-container> pg_restore --list /backups/<file>.dump | head -20
  ```
  A real dump lists real TOC entries (tables, functions, schemas) — an
  empty or truncated file, or a `pg_restore` error, means the backup
  didn't work and you do not have a safety net yet.

### 7b. Record before-state for anything a migration will touch

If the migration modifies data (not just schema), capture a query result
you can diff against after, not just "run it and see." For `0039` this
was `product.is_published` and every `org_product` row's `(org, product,
status)` — the exact two things the migration could get wrong, and the
exact two things a tenant would notice first.

### 7c. Deploy

```bash
cd ~/dev/wingrc
deploy/deploy.sh            # deploys origin/main; or: deploy/deploy.sh <commit-sha>
```

`deploy/deploy.sh` replaces the old `git pull --ff-only` + build + up
sequence. It refuses a dirty working tree or a `docker-compose.override.yml`
on the host, checks out the exact commit detached, builds `backend worker
nginx` with that commit stamped in as `WINGRC_BUILD_SHA`, recreates them with
`--no-deps`, then waits for `/health`, asked through nginx, to report
`status: ok` **and** that commit for the backend. A deploy is done when
`/health` names the commit you meant to ship, not when the commands exit.

**A deploy that leaves the checkout broken stops the snapshots too.** The
nightly snapshot runs `deploy/snapshot.sh` from this checkout ("Local
snapshots" below). It stops if `docker-compose.yml` or the script does
not parse (conflict markers, a bad hand edit), if the checkout is at a
commit before #74 (a rollback), or if the checkout is moved. Nothing says
so except the msp_admin banner, up to 50 hours later. No deploy has done
this yet; it is written down before it matters.

**When the merge being deployed changes `deploy.sh` itself, the target's
copy has to be the one that runs.** Bash reads a script while it runs,
from the file it opened. Git writes a new file at the checkout, so the run
that does the checkout would finish with the *old* script's steps. On
2026-10-27 that would have been a wait loop checking a `/health` field the
new code had removed: "did not become healthy" after five minutes, exit 1
and no record, after a deploy that had succeeded.

Since 2026-10-28, `deploy.sh` handles this itself. Before its checkout it
compares its own blob (`HEAD:deploy/deploy.sh`, which is the running copy,
because the tree is clean) with the target's. When they differ it checks
out the target and `exec`s the target's `deploy.sh` with the same commit,
printing `deploy.sh differs at <sha>; running that one`. It sets
`WINGRC_DEPLOY_REEXEC=1` for that run. A run with that variable set that
still finds a difference refuses, rather than looping.

**This works only when the copy on the host has the check.** On a host
whose checkout predates it, check out first by hand. After
`git fetch origin`, when `git diff HEAD origin/main -- deploy/deploy.sh`
is not empty:

```bash
git checkout --detach origin/main   # the checkout deploy.sh would make
deploy/deploy.sh
```

This is a checkout, not a pull: it moves the working tree to exactly that
commit, and `deploy.sh` then finds it already there.

**`/health` reports a commit per component** (`backend/app/health.py`), because
the three images are built separately and can run three commits at once:

```json
"status": "ok",
"components": {"backend": "<sha>", "nginx": "<sha>", "worker": "<sha>"}
```

`status` is `ok` only when all three are known and equal. Otherwise it is
`split` (they differ) or `incomplete` (one is unknown), with a `detail`
naming every component's commit, still HTTP 200. Where each comes from:
the backend's own `WINGRC_BUILD_SHA`; nginx's, sent as a request header on
`/api/` (so it is `unknown` on a direct call to `backend:8000`, which is
what the container's own healthcheck makes); and the worker's, from the
name its database connections carry. So a deployment without the `worker`
service (host cron instead) reads `incomplete`, truthfully: no worker is
running. So does a worker built before 2026-10-26, which is running but
does not name its connections; `/health` says only that no connection is
named as a worker, which is what it can see. HTTP 503 still means the database is unreachable or the schema
does not match.

These commits are self-declared. On a direct call to `backend:8000` a
client-sent `X-WinGRC-Nginx-Build` is believed, since nothing replaces it,
and anyone with the database credentials can name a connection
`wingrc-worker@<anything>`. Neither is reachable from outside: port 8000
is not published. It is a report, not a control. Read it through nginx,
as `deploy.sh` does. While the worker restarts, `/health` reads
`incomplete` until the new worker's first query, about 33 seconds in the
2026-10-27 deploy. `deploy.sh` keeps polling through that window (see
`docs/roadmap.md`'s `/health` per component entry, Known limitations).

Then it writes a deploy record to `~/wingrc-deploys/<UTC>-<sha>/`
(`WINGRC_DEPLOY_RECORD_DIR` overrides): `deploy.txt` (commit, time, user,
`/health`, image IDs) and `trivy-backend.txt` / `trivy-nginx.txt`, a
vulnerability scan of the images *actually deployed*, by a pinned
`aquasec/trivy` container. Report-only, like CI's own Trivy step: a scan
that fails to run is noted in the record and does not undo a healthy
deploy. CI's scan covers an image it discards; this one covers what runs
(see `docs/roadmap.md` item R for the registry step that would make the
two identical).

**The live stack runs from images, not from this checkout (2026-10-08).**
The checkout is only the build context. A stray `git pull` here no longer
changes anything that is running; until 2026-10-08 it did, because compose
bind-mounted `./backend` under `uvicorn --reload`, and that is what took
live down on 2026-10-07 — code moved to N.3, the schema stayed at 0061,
`/health` went 503 for three hours. Do not add a
`docker-compose.override.yml` on a deployed host; the script refuses to run
if one exists.

**What a `git pull` on the live host does, and how it looks.** Do not run
one there; run `deploy/deploy.sh`. This is why:

- `deploy.sh` leaves the checkout on a **detached HEAD** at the deployed
  commit. `git pull` fetches, so `origin/main` moves, and then refuses to
  merge, because there is no branch to merge into. It exits 1 and prints:

  ```
  You are not currently on a branch.
  Please specify which branch you want to merge with.
  See git-pull(1) for details.

      git pull <remote> <branch>
  ```

  Through a pipe such as `| tail -3`, only the last, indented line shows,
  which reads like a usage hint, and the pipeline exits 0, because it
  reports `tail`. Nothing on screen says the working tree did not move.
  A `docker compose build` run next succeeds, on the old commit, with
  `WINGRC_BUILD_SHA` unset, so the image says `unknown`. On 2026-10-26 that
  rebuilt nginx at #52 and then, once the checkout was moved by hand,
  deployed nginx alone at V.1 beside a backend on #52, with no deploy
  record and no scan.
- Before 2026-10-08 the checkout was on `main` and the backend ran it
  bind-mounted under `--reload`. A pull succeeded with an ordinary
  fast-forward message, and that alone changed the running code, without
  migrations (2026-10-07, above).

`/health` names each component's commit (above), so after any step,
reading it says what is actually running.

**When these commands run inside a docker-CLI helper container (`claude`'s
setup on wl-util-1: no direct filesystem access to `~wladmin/dev/wingrc`,
only docker-group access), mount the real host path at the identical
path, not an alias.** Confirmed live 2026-09-15: running `docker compose
-p wingrc up -d --no-deps backend worker nginx` from inside a
`docker:27-cli` container started with `-v /home/wladmin/dev/wingrc:/repo
-w /repo` (and the docker socket mounted so compose talks to the *host's*
dockerd) recreated `backend` with a broken bind mount — `backend`'s own
`volumes: [./backend:/app]` line resolves relative to compose's own cwd
(`/repo`, only meaningful inside the helper container's mount namespace),
but the actual mount is created by the *host* daemon, which looked for
`/repo/backend` on the real host filesystem, auto-created it as an empty
directory, and bind-mounted that empty directory over `/app` — so
`alembic upgrade head` failed with "No 'script_location' key found in
configuration" (alembic.ini genuinely wasn't there) and `backend` crash-
looped. `docker compose build` is unaffected by this (the build context is
streamed to the daemon as a tar, not resolved as a host path), which is
why the build step can succeed while `up` then fails — don't take a clean
build as proof the deploy will work. The fix: mount the helper container
at the *same absolute path* as the real host checkout (`-v
/home/wladmin/dev/wingrc:/home/wladmin/dev/wingrc -w
/home/wladmin/dev/wingrc`), so compose's relative-path resolution and the
host daemon's literal path both land on the same real directory. If a
deploy ends up in this state, `docker ps -a` shows the affected service
`Restarting`, and the fix is just re-running `up` correctly — the bad
empty bind-mount directory it auto-created (check `docker inspect
<container> --format '{{range .Mounts}}{{.Source}}{{end}}'` for a path
that doesn't match the real checkout) is orphaned on the host and safe to
remove once nothing references it.

**`--no-deps` is not optional.** Without it, a 2026-09-16 deploy naming
only `backend worker nginx` also recreated `db` and `minio` — undesired
and unexplained for `db` specifically (part of the cause is known for
`minio`: it interpolates `MINIO_SERVER_URL` from the host `.env`, which
Compose may treat as a config change; `db` has no such env-interpolated
setting and recreated anyway). Harmless that time only because both
reattached to their existing named volumes (`wingrc_db_data`/
`wingrc_minio_data` — verify this with `docker volume ls` if it happens
again, and confirm real data survived with a direct query before treating
it as fine) — but recreating the database container on a box holding real
client data must never happen as a side effect of an application-code
deploy. `--no-deps` tells Compose to touch only the services actually
named, full stop, regardless of what it thinks changed.

`db` and `minio` are untouched by an application-code deploy — only
`backend`, `worker`, and `nginx` need to be recreated. **`worker` runs the
same image as `backend`, built from the same `backend/Dockerfile`, but
Compose does not restart it just because `backend` did** — it's a
separate service with its own container, so a deploy that rebuilds and
recreates only `backend` (forgetting `worker`) silently leaves the
scheduler running old code indefinitely; this file exists precisely
because this kind of drift bit us once already (see this section's own
opening note), so don't let it happen to `worker` too. If your deployment
doesn't run `worker` at all (host cron against `wingrc jobs-run-due`
instead — see `cli.py`), there's nothing to rebuild here and this note
doesn't apply.

**The worker also runs baseline generates (since 2026-12-02,
`backend/app/generate_jobs.py`).** Generating a tool's baseline from
vendor documents queues a job; the worker checks for one every 2 seconds
and makes the model calls. Without a worker, a generate stays queued and
fails after an hour, saying the worker may not be running; `jobs-run-due`
from host cron also runs queued generates, one after another, each to its
end. Recreating the worker ends a generate it is running: the job is
recorded `failed`, naming the step, and its starter can Retry it, which
resumes after the last model call that finished. `deploy.sh` lists any
open generate as a `WARNING: generate:` line before it recreates the
worker (`wingrc generate-jobs-open`, read-only); it does not wait for one.
A generate's uploaded documents are stored in the bucket while it needs
them, so they are in any snapshot taken meanwhile; the module's docstring
says how long each kind of job keeps them (at most 7 days).

Confirm exactly which migrations ran from the logs, by revision id,
rather than trusting "migrations applied" as a summary:

```bash
docker logs <backend-container> 2>&1 | grep -A1 'Running upgrade'
```

Then confirm the container reports healthy (`docker ps`) before verifying
anything else — an unhealthy backend makes every subsequent check
meaningless.

### 7d. Verify

- Re-run the §7b before-queries and diff the output — don't eyeball it.
- Exercise the specific tenant-facing path the migration was written to
  protect, not just "the app loads." For `0039` that meant confirming a
  product's read paths (library list, tenant activation list) still
  resolve correctly against real data.
- If a real user login is needed for the check (not just a read-only
  DB/endpoint verification) and you don't hold that credential, ask rather
  than creating or resetting an account on a live deployment to get past
  it — that's an account-modifying action on production, not a deploy
  step.
- **Check any deployment-level setting the new code reads for the first
  time, rather than assuming it's populated.** `deployment_settings.
  msp_org_id` (ADR 0009 M.1) existed for a full month before Slice B's
  Users screen became the first thing to ever read it — nothing had
  reason to check its value before, so its state on any given box was
  genuinely unknown until checked. Query it before deploying anything
  that starts depending on it, and report what's there rather than
  assuming the happy path.
- **A real end-to-end functional check (not just a read) can use a
  throwaway record instead of asking for credentials or touching a real
  one** — clearly named (e.g. `*-verification-throwaway@wingrc.invalid`,
  `is_active=False`), exercised through the real function/endpoint,
  confirmed via a real query (including audit log rows, when the action
  is audit-logged), then deleted outright once confirmed. A throwaway
  record created solely for this check has no history worth preserving,
  so a hard delete is correct here — this is not the ADR 0006
  anonymize-don't-delete case, which exists to protect *real* audit
  history tied to a real account. Prefer calling the underlying function
  directly (`db.SessionLocal()` + the router function, passing a real
  admin's identity as `current_user` for accurate audit attribution) for
  a quick check; for anything where the HTTP authorization layer itself
  is what's in question, go through `TestClient` with `dependency_overrides`
  instead — a bare function call skips `Depends(require_org_access(...))`
  entirely, which looks like a pass even when the caller shouldn't have
  access at all (see `docs/roadmap.md`'s M.7/M.8 Done entry for the exact
  mistake this correction is written from).
- **A cross-org (or otherwise multi-entity) code path may have nothing to
  actually cross on a given box.** If the live data only has one of
  whatever the new code was built to span — one org, one product, one
  anything — say so plainly rather than reporting the read as verified;
  it's the degenerate case, not a positive result. `org_product` was empty
  on this box during the `0039` deploy for the same reason.

- **If this deploy touches `worker` (scheduler.py) or adds/changes a
  registered job:** `docker compose ps worker` should show it running
  (there's no HEALTHCHECK on this one — it has no HTTP endpoint to probe,
  just confirm it hasn't exited/restart-looped), and Administration ->
  Scheduled Jobs (msp_admin) should show the affected job's `last_run`
  advancing on its own interval rather than staying stale. Don't just
  trust that a code change to a job's body took effect — wait for (or
  don't wait past) one real interval and re-check.

- **Read the route probe's lines.** After the health gate accepts,
  `deploy.sh` runs `wingrc route-probe`. It asks every GET route through
  nginx without a session, and prints a `WARNING: route:` line for:
  - any redirect;
  - a protected route that does not answer 401 or 403;
  - any 5xx.

  Its last line counts what it asked. The lines go into the deploy record
  and never fail the deploy. A redirect line is never noise: a 301 is
  what took Product Baselines down for four days while `/health` read ok.
  The probe does not cover a route that fails only with a session and a
  real body, any method but GET, or a screen nobody opens
  (`backend/app/route_probe.py`'s docstring).

### 7e. If a data-modifying migration did the wrong thing

Stop. Do not patch forward with another migration written under pressure.
Restore the `pre-deploy-*.dump` from 7a, report exactly what the migration
did versus what was expected, and wait for a decision before touching it
again. A half-corrected table is worse than a restored one.

7a's dump is the database alone. That is enough to undo a migration, which
never touches the object store. It is not enough to recover a deployment:
see the next section.

## Upgrading Docker on the host

**Hold Docker's packages, and upgrade them only on purpose:**

```
sudo apt-mark hold docker-ce docker-ce-cli containerd.io docker-compose-plugin docker-buildx-plugin
```

**Why.** Upgrading `docker-ce` or `containerd.io` restarts the Docker
daemon, and with it every container: the database, MinIO, the backend,
nginx and the worker. Since the baseline generate became a worker job
(2026-12-02), a worker restart ends a generate in progress. A ten-page
research generate runs about eight minutes. The job is recorded failed,
naming its step, and its starter can Retry it, but nobody is told at the
moment it happens. On 2026-12-07 a plain `apt upgrade -y` upgraded Docker
29.9.2 to 29.10.1 on live and restarted the whole stack.

**Unattended upgrades never does this.** Ubuntu's default
`50unattended-upgrades` allows only Ubuntu's own pockets, which in practice
means security updates. Docker's repository, `download.docker.com`, is not
among them. Ubuntu's needrestart is set never to restart `docker`. So the
hold is against a person's `apt upgrade`, not the timer.

**To upgrade Docker deliberately:**
1. **Check that no generate is running:**
   `docker compose exec -T backend wingrc generate-jobs-open` prints one
   line per queued or running generate, and nothing when there are none.
   Wait until it prints nothing.
2. Run
   `sudo apt-mark unhold docker-ce docker-ce-cli containerd.io docker-compose-plugin docker-buildx-plugin`.
3. Then `sudo apt-get install --only-upgrade` with the same packages.
4. Hold them again with the command at the top of this section.
5. Check `/health` and that all five containers are up. Every service is
   `restart: unless-stopped`, so each comes back on its own.

**Did Docker restart, and when?** Container start times are overwritten
by the next restart, so `docker inspect` cannot answer it afterwards.
`/health` does not record when the backend process started either. The
host's journal does (it is persistent on Ubuntu):

```
sudo journalctl -u docker.service --since 2026-12-04 | grep -E "Started|Stopped"
```

## Passing a credential without a command line

**The rule: a credential's value never appears in a command you type,
or in the arguments of a command a script runs.** Pass it by name, from
a file or from a prompt.

A value on a command line goes three places nobody meant it to:
- **the shell's history file**, where it stays after the work is done;
- **`ps` and `/proc/<pid>/cmdline`**, readable by every user on the host
  while the command runs;
- **whatever captures the terminal:** scrollback, a pasted log, a
  transcript.

On 2026-12-01 a host sweep found Postgres credentials for a throwaway
test container in a shell history. A week earlier, a forgotten `.env`
copy held the live Fernet key (`docs/roadmap.md`, "Credential material on
wl-util-1"). "Remember not to type it" is not a control.

**The services: `.env`.** Compose reads `.env` (mode 640), and nothing
is typed. New secrets come from `deploy/generate-env.sh NAME`, which
prints names only.

**A one-off container: `--env-file`, from a file made with mode 600.**
```bash
( umask 077; printf 'POSTGRES_PASSWORD=%s\n' "$(openssl rand -hex 24)" > ~/pg-test.env )
docker run -d --name wingrc_test_pg --env-file ~/pg-test.env postgres:18
# ... and when the container goes:
docker rm -f wingrc_test_pg && rm ~/pg-test.env
```
- **What history records:** the text `$(openssl rand -hex 24)`, never its
  output.
- **What `ps` shows:** `printf` and `export` are bash builtins, so they
  start no process, and the value never appears there.
- **Removal:** the file goes with the container.
- **Checked on wl-util-1, 2026-12-01.** The container started and took
  the password. No process's `/proc/<pid>/cmdline` held it, among 188
  processes read by a reader that took the value from the file, not its
  arguments. A process given the value as an argument was found, so the
  reader can find one. The first try grepped `ps` with the value as
  `grep`'s argument, and counted itself.

**A value you have to enter, such as a vendor's API key: `read -s`.**
It prompts without echoing and records nothing. `-e NAME`, with no
`=value`, makes docker take the value from its own environment.
```bash
read -rsp 'API key: ' ANTHROPIC_API_KEY; echo; export ANTHROPIC_API_KEY
docker compose exec -T -e ANTHROPIC_API_KEY backend …
unset ANTHROPIC_API_KEY
```

**A value already in `.env`: read it by name.** The MinIO rotation's
step 2 does this: `export MC_HOST_old="…$(grep '^MINIO_ROOT_PASSWORD=' .env | cut -d= -f2-)…"`.
The value goes from the file into the environment without being typed
or printed.

**`psql` inside the database container: let the container expand the
name.** Single-quote the command, so the variable is read inside the
container, never from your command line:
`docker compose exec -T db sh -c 'psql -U "$POSTGRES_USER" -d wingrc'`.

**A backstop, not the rule: a leading space.** wl-util-1's accounts run
with `HISTCONTROL=ignoreboth` (`~/.bashrc`, checked 2026-12-01 for
wladmin and claude), so a command starting with a space is not written
to history. It does not keep the value out of `ps` or the scrollback.
And it works only when someone remembers the space: it was set the
whole time the test-container password went into history.

**What stays visible anyway.** A value passed with `-e` or `--env-file`
is in the container's configuration, which `docker inspect` shows to
anyone in the `docker` group. That group is root-equivalent, so this is
the edge of who runs the host, not a leak this convention can close.

**Finding what slipped through** is the sweep in the roadmap entry
above. Nothing runs it on a schedule.

## Moving off a default credential

For a deployment started before 2026-11-17, when compose supplied public
defaults. The new compose file refuses to start until `.env` holds every
required value (step 1). Set those values first, then move each credential
still on its old default. **Take a snapshot first** (`deploy/snapshot.sh`).
Never put a value on a command line or print it. Read it from `.env` into
a pipe.

**A rotation does not revoke what the old credential made, so check
for it.** A new password stops new use of the old one. It does not undo
what someone already did with it. An account, key or policy created with
the old credential keeps working under its own name after the rotation.
That is easy to miss, because the rotation feels like the fix. So, for
each credential you move, list what it could have created and compare
with what you expect. Do it just before the change, so the list is
current.
- **The Postgres owner** (a superuser) can create roles. List them:

  ```bash
  docker compose exec -T db psql -U wingrc -d wingrc -tA \
    -c "select rolname from pg_roles where rolname !~ '^pg_' order by 1"
  ```

  Expect `wingrc` and `wingrc_app`.
- **MinIO's root credential** can create IAM users, service accounts and
  a bucket policy that lets anonymous readers in.
  - **The IAM store,** read from the volume, read-only:

    ```bash
    docker run --rm -v wingrc_minio_data:/data:ro alpine:3.22 \
      find /data/.minio.sys/config/iam -type f
    ```

    WinGRC creates no IAM entries, so expect only
    `format.json/xl.meta`.
  - **Anonymous requests:** from inside the compose network, an unsigned
    request to `http://minio:9000/evidence?list-type=2`, and to one real
    object, should both answer 403.
- **The Fernet key** creates nothing. Its exposure is the credentials it
  encrypted, below.

Where nothing records use, as with MinIO, which keeps no access log
here, a clean list means "no foothold visible today", not "never used".

### The owner's password

Postgres keeps the password it was initialised with. `POSTGRES_PASSWORD`
in `.env` only has to agree with it.

1. **Set `POSTGRES_PASSWORD` to a new value in `.env`, and put the same
   value in `WINGRC_MIGRATION_DATABASE_URL`, if it is set.** Rewrite the
   file in place (`deploy/generate-env.sh POSTGRES_PASSWORD` does this
   for an empty value).
   `sed -i` replaces the file and makes it yours.
2. **Change the role**, through psql's stdin, over the container's local
   socket:

   ```bash
   python3 - <<'PY' | docker compose exec -T db psql -U wingrc -d wingrc -q
   import re
   v = re.search(r"^POSTGRES_PASSWORD=(.*)$", open(".env").read(), re.M).group(1)
   print("ALTER ROLE wingrc PASSWORD '" + v.replace("'", "''") + "';")
   PY
   ```

   Running connections keep working. Only new ones use the new password.
3. **`deploy/deploy.sh`.** It recreates `backend` and `worker`; a restart
   would not re-read `.env`. The backend runs `alembic upgrade head` as it
   starts, through the owner's URL, so a healthy `/health` proves the new
   password works.

### MinIO's root password

See the item in `docs/roadmap.md`, "The compose file ships default
credentials", for the procedure as tested. Keep `MINIO_ROOT_USER` and
change only the password.

**Once the app has its own account** ("Moving a deployment off MinIO's
root", below), only `minio` and `provision` use root. The app's keys do
not change. Storage is unreachable for the seconds `minio` takes to
restart, and nginx's recreate drops open connections. Tested on live's
image (`RELEASE.2025-09-07`) on 2026-11-25: an IAM user, its policy and
an object written before the change all survived it, the old password
was refused and the new one accepted (`docs/roadmap.md`, "Rotating
MinIO's root password after the move").

**Before you start:**

- `/health`'s `storage_account.access` reads `scoped`. If it reads
  `root`, the app is still on root: follow "On a deployment still on
  root", below, instead.
- **No `.env` copy made before the change remains on the host.** A copy
  still holds the old root password, so restoring it after this
  procedure would restore a password MinIO no longer accepts. `ls .env.*`
  lists only files you can account for. `.env.pre-storage-account.bak`
  is deleted first (its condition is under the move's way back, below).

**The steps.** Nothing here prints a value.

1. **Snapshot:** `deploy/snapshot.sh`. It ends with a line
   `snapshot <id>: … tables, … rows, … objects`. Note the id.
2. **Hold the old password in the shell, unprinted,** so step 6 can show
   MinIO refusing it. `export` gives it to `docker compose exec -e` by
   name, so it never appears on a command line:
   ```bash
   export MC_HOST_old="http://$(grep '^MINIO_ROOT_USER=' .env | cut -d= -f2-):$(grep '^MINIO_ROOT_PASSWORD=' .env | cut -d= -f2-)@localhost:9000"
   ```
3. **Empty the line and fill exactly that one:**
   ```bash
   sed -i 's/^MINIO_ROOT_PASSWORD=.*/MINIO_ROOT_PASSWORD=/' .env
   deploy/generate-env.sh MINIO_ROOT_PASSWORD
   ```
   It prints, and nothing else:
   ```
   would fill: MINIO_ROOT_PASSWORD (empty)
   filled: MINIO_ROOT_PASSWORD
   ```
   `sed -i` replaces the file and makes it yours. Give it back its
   owner and mode (`640`) if they changed.
4. **What the recreate would change**, by name, against the running
   containers:
   ```bash
   deploy/env-diff.sh backend worker minio nginx
   ```
   It prints these four lines and no others:
   ```
   backend: no change
   worker: no change
   minio: MINIO_ROOT_PASSWORD
   nginx: no change
   ```
   A name on `backend` or `worker` means the app is still on root, or
   another line changed: stop and put it back. Exit status 1 is expected
   here, because something does change.
5. **Recreate `minio` and `nginx`, then provision:**
   ```bash
   docker compose up -d --no-deps --force-recreate minio nginx
   docker compose run --rm --no-deps -T provision
   ```
   `up` does not pull, so `minio` comes back on the image it ran
   (`docker compose images minio` shows the same id as before). nginx is
   in it because it resolves `minio` once, at start; see "On a deployment
   still on root". Provision signs in as root with the new password and
   ends with `the app's account reads scoped`.
6. **Check:**
   - `deploy/env-diff.sh backend worker minio nginx` prints `no change`
     for all four;
   - the old password is refused:
     `docker compose exec -T -e MC_HOST_old minio mc ls old/ >/dev/null 2>&1 && echo ACCEPTED || echo refused`
     prints `refused`. Then `unset MC_HOST_old`;
   - `/health` reads `ok` with `storage_account.access: scoped`;
   - `deploy/restore-test.sh <id from step 1>` ends `verdict:  pass`. That
     snapshot was taken under the old password and restores under the
     new one;
   - in the browser, an org logo shows and an evidence file downloads.

**There is no way back, and none is needed.** The old password is the
thing being retired. If `minio` will not start, read
`docker compose logs minio`: the password is in `.env` and nothing else
reads it. If provision cannot find the app's account, it recreates the
user and its policy from `.env`, which still holds the app's keys.

The nightly snapshot reads `.env` when it runs, so the next one uses
the new password. Check its age on msp_admin's banner the next day.

**On a deployment still on root,** set `MINIO_ROOT_PASSWORD` and
`WINGRC_STORAGE_SECRET_KEY` to the same new value, then recreate them
together:

```bash
docker compose up -d --no-deps --force-recreate minio backend worker nginx
```

The backend cannot reach storage between those recreations. nginx is in
the command because it resolves `minio` once, when it starts, and a
recreated `minio` can come back on another address. `--force-recreate` is
what makes that happen: nginx's own configuration does not change, and
without the flag compose leaves an unchanged service running.

### The Fernet key

A deployment that ran on the old public development key rotates with
`wingrc rotate-credential-keys`. It also treats every integration
credential entered under that key as exposed in any database copy made
since, and reissues it at the provider.

## Local snapshots (not a backup)

**A local snapshot is on the same host as the data. It does not protect
against losing the host or its disk, ransomware that reaches the host, or
the snapshot directory being removed.** It covers a bad migration, an
application bug or CLI run that deletes data, and operator error. Do not
call it a backup.

### Why both stores, together

Evidence bytes live in MinIO; the database holds their keys. A database
restored alone renders every attachment as present, with every count
correct, while none of the bytes exist. Row counts and a recomputed SPRS
score read only the database, so they pass on that restore (measured: the
`empty-objects` mutation below). So a snapshot is one set: the dump, every
object in the bucket, and a manifest tying the two together.

`backend/app/snapshots.py` has the design, including the window between
the dump and the object copy and how verification tells window effects
from real loss.

### The encryption key is not in the snapshot

`WINGRC_CREDENTIAL_ENCRYPTION_KEYS` lives in the environment (`.env`).
Restore both stores without it and every stored connector credential is
unreadable for good. **Keep a copy of every configured key, by label, in a
password manager off this host.** The manifest records labels only.

### Taking one

```bash
cd /path/to/checkout && deploy/snapshot.sh
```

It writes to `/var/lib/wingrc-snapshots/<compose project>/<id>/`
(`WINGRC_SNAPSHOT_DIR` overrides). It is a host directory, not a named
volume, so `docker compose down -v` does not take the snapshots with the
data. The directory is `0700` and the files `0600`, owned by the image's
user (uid 10001). Only that uid and root can read them, and on a host where
the `docker` group is root-equivalent, so can its members. The dumps hold
every tenant's records in plaintext.

- **Retention:** the newest 14 are kept (`WINGRC_SNAPSHOT_KEEP`), and older
  ones are deleted only after a new one completes.
- **The cap:** the kept snapshots plus the new one may use 5 GiB
  (`WINGRC_SNAPSHOT_MAX_TOTAL_BYTES`). 10% of the filesystem must stay free
  (`WINGRC_SNAPSHOT_MIN_FREE_FRACTION`), because the database runs on the
  same disk. **Either shortfall refuses the new snapshot and deletes
  nothing.** Overwriting the last good snapshot is the worse failure.
- **Encryption at rest: none, on purpose.** On the same host the key would
  sit beside the data, so encrypting would be a gesture rather than
  protection. Encryption becomes real when a copy leaves the host and the
  key does not; it belongs with an off-host destination.

**Nothing schedules it.** Turning it on is a deliberate step: a cron entry
for an account in the `docker` group, for example
`17 3 * * * cd /home/wladmin/dev/wingrc && deploy/snapshot.sh >> $HOME/wingrc-snapshots.log 2>&1`.
On a deployment where snapshots are being turned on, add it in the same
session as the deploy (see the banner, below).

**Add it as that account, not root.** `crontab -e` edits the crontab of
whoever runs it. Under `su` or `sudo -s` that is root's, and `$HOME`
then sends the log to `/root`. Root needs no more than the docker group
gives, and it would run a script that others may be able to write.
Afterwards, `crontab -l` as the account should print the line. On
dev.wingrc.us the line has sat in root's crontab since 2026-11-03, and
nobody noticed for two weeks, because the job ran. Moving it was
decided on 2026-11-18 and has not been done: on 2026-11-25
`/home/wladmin/wingrc-snapshots.log`, which the first run from
wladmin's crontab would create, did not exist (`docs/roadmap.md`,
item S).

**The stale limit and the retention count assume that schedule is daily,
and nothing connects them to it.** The limit is a constant, 50 hours, not
derived from the schedule. The schedule is a line in the host's crontab,
which the backend reading the snapshot directory cannot see. Change the
cron line, and change these two with it:

- **`WINGRC_SNAPSHOT_MAX_AGE_HOURS`** (default 50), in the host `.env`:
  two intervals plus two hours. Left at 50, a weekly schedule leaves the
  banner red for most of every week, and an hourly one lets two days of
  missed runs pass unflagged. `docker-compose.yml` passes it to the
  backend; recreate the backend after changing it.
- **`WINGRC_SNAPSHOT_KEEP`** (default 14), on the cron line itself
  (`WINGRC_SNAPSHOT_KEEP=14 deploy/snapshot.sh …`): `snapshot.sh` reads
  it from its own environment, not from `.env`. It is a count of
  snapshots, not days. At daily it keeps two weeks; at hourly, fourteen
  hours.

### What reads it, and who is told

The age reader counts **only finished snapshots**: a directory named as an
id that holds a manifest. A write that dies partway leaves a `.partial`
directory, or at worst an id with no manifest, and both are ignored, so a
half-written snapshot never reads as fresh (`tests/test_snapshots.py`, and
on the bench below).

It reads `stale` once the newest is older than **50 hours**
(`snapshot_max_age_hours` in `backend/app/config.py`). That is two daily
runs plus two hours. One missed run is a blip: the newest is then just
under 48 hours old when the next run starts. Two missed runs is a stopped
job. The two hours are for the run itself. If the schedule changes,
change the limit with it, as above.

**msp_admin sees a red banner on every screen** when the reader says
`stale`, `none`, `invalid` (dated in the future: check the clock) or
`unreadable`. It is the TLS certificate banner's path, beside it, refreshed
hourly (`GET /admin/scheduled-jobs/snapshots`). It is quiet for `ok`, and
for `not configured`, a deployment with no snapshot directory mounted.
`none` raises it too, because no snapshot is the state the alarm exists
for. On a deployment that has not turned snapshots on yet, it shows from
the deploy until the first one. **Keep that window short: turn the
schedule on in the same session as the deploy.** A red banner people
expect is a red banner they stop reading, and this one exists for the day
it is not expected.

**What it does not do: page anyone.** Like the TLS banner, it reaches
whoever signs in as msp_admin. There is no mail relay by design, and
nothing else is sent.

`/health` carries the same reading as `snapshots`, and each deploy record
holds the `/health` body. The field never changes the top-level `status`:
a restart does not take a snapshot, and `deploy.sh` waits on that field.
It reads it by parsing the body (`deploy/health-gate.sh`). Until
2026-11-06 it grepped for `"status":"ok"`, and this block's own nested
`status` matched, so the wait passed a split or incomplete deploy.
Each refused try prints one line with the gate's reason, and the deploy
record's `deploy.txt` keeps them as `wait:` lines, so how long a
component took to report is read from the record, not reconstructed.

### The restore test

```bash
deploy/restore-test.sh <snapshot-id>
```

It restores into a throwaway compose project with its own volumes and no
published ports, using the source's backend image, then runs
`wingrc snapshot-verify`:

- the schema head matches the manifest;
- the row counts per table match;
- SPRS, recomputed for every assessment, matches the source's stored
  score;
- every object a row names is fetched from the restored bucket and
  compared by size and SHA-256;
- the bucket holds exactly the manifest's objects;
- every stored credential is decrypted with the configured key, and
  reported as success or failure only.

It then removes the project. It fails if the volume, container or network
lists differ from before, or if any key value appears in its record or in
the snapshot. **Its record lands beside the deploy records**, in
`~/wingrc-deploys/<UTC>-restore-test-<id>/` (`WINGRC_DEPLOY_RECORD_DIR`
overrides), with `restore-test.txt` in `deploy.txt`'s shape: commit, time,
user, snapshot, each step's exit and the verdict. One directory then
answers what has been done to this host. The mutation arguments listed in
the script's header break a restore on purpose, so that each check can be
seen to fail.

**To look inside the restored copy**, name a SQL file:
`WINGRC_RESTORE_PROBE=find.sql deploy/restore-test.sh <snapshot-id>`. It
runs in the throwaway database after verification, so it cannot change a
check's result, with `default_transaction_read_only` on. That is a guard
against a mistake, not a boundary: a probe that turns it off writes to a
copy about to be removed. The output is the record's `probe.txt`, so the
record may then hold tenant rows. A probe that errors, a refused write
included, fails the verdict. `no-manifest` restores a set with its manifest removed, as a
write that died before the last step would leave it, and passes only if
the restore refuses.

### Recovering

`wingrc snapshot-restore` writes only to an **empty** database and an empty
bucket. It refuses anything else, so it cannot overwrite data. To recover:

1. Bring up fresh volumes, and run provisioning so the bucket and the
   app's account exist: `docker compose run --rm --no-deps provision`.
2. Run `snapshot-restore`, then `snapshot-verify`, in the same container,
   because both list the bucket and the app's account may not:
   `docker compose run --rm --no-deps provision wingrc snapshot-restore /snapshots/<id>`
   (`deploy/restore-test.sh` does exactly this).
3. The backend's start sets `wingrc_app`'s password again. It is a
   cluster role, not in the dump; the restore creates the role without
   one, as migration 0016 does, and the start sets it from
   `WINGRC_DATABASE_URL` because the role cannot connect. Until
   2026-11-23 this was a step to do by hand.
4. Point the stack at the restored volumes.

The restore test has run on live once, on 2026-11-03, and passed
(`docs/roadmap.md`, item S). These four recovery steps have not been run on
live.

## Python dependencies: the lock file

`backend/requirements.lock` names every Python package the backend image
installs, its exact version and the hashes of its files. The image and
both CI jobs install from it with `--no-deps`. The package itself goes in
after it, with `--no-deps --no-build-isolation`, so nothing outside the
lock is fetched, the build backend and pip included. A build of one
commit therefore installs the same packages whenever it runs. If PyPI
ever stops serving one of those files, the build fails on the missing
file or the hash; it does not substitute another version.

- **Changing a version** is `make lock UPGRADE="--upgrade-package <name>"`,
  then committing the diff to `requirements.lock`. That diff is the record
  of what moved.
- **Adding or changing a dependency** in `pyproject.toml` needs `make lock`
  as well. CI's `Lock is current` step re-resolves with the committed lock
  as its starting point, and fails with the diff when `pyproject.toml` asks
  for something the lock lacks. `pip check` in the image build catches a
  missing core dependency the same way.
- **`make lock` with no `UPGRADE`** keeps every pin `pyproject.toml` still
  allows, so it never moves a version you did not ask for.
  `UPGRADE="--upgrade"` moves everything; read the diff before committing.

The lock is universal: one file, with markers for the few packages only
Windows needs, so a development box installs it too.

**What the lock does not freeze.** These still change between two builds
of one commit:
- the base image (`python:3.13-slim`, a floating tag);
- the Debian packages the Dockerfile's `apt-get install` line resolves;
- the frontend's npm packages, which have no lock file;
- in CI, the runner's own Python and the pip that `setup-python` brings.
  This affects the test environment only, never the image.

`docs/roadmap.md`'s item R says which of these it covers and which it
does not.

## Provisioning

Compose's `provision` service is the one container that holds
privileged credentials. It runs, does what no serving container may do,
and exits, so no long-lived process holds them:

- `docker compose up` runs it before the backend: the backend has
  `depends_on: provision: condition: service_completed_successfully`.
- `deploy/deploy.sh` runs it explicitly with
  `docker compose run --rm --no-deps -T provision`, because its own
  `up --no-deps` skips dependencies. A failure stops the deploy before
  any container is recreated.
- `deploy/snapshot.sh` and `deploy/restore-test.sh` run their snapshot
  commands in it, because a snapshot lists the bucket.

Today it holds MinIO's root (`x-provision-env`). The database owner's
URL is meant to move into it from the serving containers' environment.
That has not happened yet: `WINGRC_MIGRATION_DATABASE_URL` is still in
`x-backend-env` (`app/provision.py`; `docs/roadmap.md`, "The app reaches
MinIO as root").

### Object storage account

Provisioning (`app/provision.py`) does three things:
- it creates the bucket if it is missing;
- it creates or updates the app's account from `WINGRC_STORAGE_ACCESS_KEY`
  and `WINGRC_STORAGE_SECRET_KEY`, with the policy `wingrc-app`;
- it reads the account back and fails unless it is scoped.

The policy is worked out from `app/storage.py` method by method
(`app/storage_access.py`):

| Action, on `arn:aws:s3:::<bucket>/*` only | Used by |
|---|---|
| `s3:PutObject` | `upload_file` |
| `s3:GetObject` | `get_bytes`, `stream_bytes`, `open_object`, `presigned_url` (the browser's GET carries the signer's rights), the start's bucket check |
| `s3:DeleteObject` | `delete_file` |

The account gets nothing on the bucket itself (no listing), no other
bucket, and no admin call. Listing is used only by snapshots, which run
in `provision`.

`/health`'s `storage_account` is what MinIO says the account is granted,
read from MinIO's `accountinfo` call, which any account may make about
itself:
- `actions`;
- `administers`;
- `beyond_the_app`;
- `missing`;
- `access`: `scoped`, or `unscoped: ...` saying why.

**A deployment still on root reads `unscoped: the app's storage account
administers the object store`.** Nothing is broken when it does: the
app works. The point is that it says so.

**`/health`'s `storage` says whether storage works, as the app's own
account** (since 2026-11-25). It makes the backend start's check: a GET
of a key that is never written, which answers `NoSuchKey` when the keys
sign, the bucket exists and reads are granted. It is bounded to 2
seconds and one attempt, and read at most every 15 seconds.
- **`ok`.**
- **`failed: ...`,** saying why:
  - the bucket does not exist;
  - the account may not read it;
  - the store cannot be reached.

  **A failure sets the top-level `status` to `error` and keeps HTTP
  200,** so `deploy.sh` refuses the deploy and the container is not
  restarted. A restart fixes nothing about unreachable storage, and
  would take down a backend still serving everything else.
- **`not configured: ...`,** when no endpoint is set.

**Anything reading `/health` parses the body and reads the top-level
`status`.** An uptime monitor that checks only for a 200, or for the text
`"status":"ok"`, reports a deployment without storage as up. The deploy
gate's own grep passed split deploys until 2026-11-06.

### What /health warns about, and who is told

`/health`'s `warnings` lists what is wrong and someone can fix
(`backend/app/deployment_checks.py`):

| `key` | When | Who fixes it |
|---|---|---|
| `storage_unreachable` | `storage` is `failed: ...` | the operator ("Provisioning") |
| `storage_account` | `storage_account.access` is `unscoped` or `incomplete` | the operator ("Moving a deployment off MinIO's root") |
| `database_role` | `database_role.row_level_security` is not `enforced` | the operator ("Database roles") |
| `breached_password_list` | the bundled list is `missing`, `empty`, `stale` or `incomplete` (below) | a WinGRC release, so it is not a banner line |

**A check this deployment cannot answer is never a warning.**
`storage_account`'s `unknown: ...` is an example: a store that is not
MinIO cannot be asked. It stays a field, because a warning that can
never clear on a correct configuration teaches people to ignore all of
them.

The same list reaches three places:
- **msp_admin's red banner**, on every screen, beside the TLS and
  snapshot banners. It cannot be dismissed. It is recomputed on load and
  hourly, so a line shows whenever its condition holds and goes when it
  is fixed. consultant_admin, c3pao_assessor and customers do not see
  it: these are facts about the hosting, not the customer's compliance.
  **The banner leaves out `breached_password_list`.** The operator
  cannot fix it: a release ships the list, and the only thing an
  operator could do is turn `pwned_passwords_check` off, disabling a
  control to clear a warning. With everything correct, the banner is
  empty and `GET /api/admin/scheduled-jobs/deployment-warnings` answers
  `{"warnings":[]}`.
- **`deploy.sh`,** which prints a `WARNING: <key>: <detail>` line for
  each after the gate accepts, and keeps them in the deploy record. Only
  `storage_unreachable` fails a deploy, through `status`.
- **The `/health` body** itself.

### The breached-password list

A new password is refused if it is in a known breach. Two checks ask:
- **The HIBP k-anonymity lookup.** It sends the first five hex digits of
  the password's SHA-1, never the password. When HIBP cannot be reached
  it passes the password, so on an air-gapped or GCC High deployment it
  checks nothing.
- **The bundled list,** `backend/app/data/breached_passwords.txt`, in
  the image since 2026-11-27. It is the only check that works offline.

**What the bundled list is.** 122,473 entries: every password 15 to
128 characters long in SecLists' `Pwdb_top-10000000.txt`, a compilation
of the ten million most common passwords from leaked credentials. The
length bounds are the password policy's. A shorter password is refused
before the list is asked, and 99.5% of the top million passwords are
shorter than 15.

**It holds keys, not passwords:** the first 16 hex digits of SHA-256
over the lowercased password. That keeps plaintext leaked credentials
out of the repository, the image and secret scanners. **It is not a
secrecy control.** The source list is public, so anyone can hash it and
reverse every key. Nothing in the file is confidential.

The truncation to 16 digits can only refuse a password that is not
listed (a collision, about 7e-15 per password). It can never accept one
that is.

**Reproducing it.** The file's header names the source at a fixed
SecLists commit and the source's SHA-256. From a checkout, with the
backend's Python:
```
cd backend
python -m app.breached_passwords --check
```
This downloads the pinned source, refuses it unless its SHA-256
matches, rebuilds the file, and prints `reproduced: identical` (exit 0)
only if the bytes match the committed file. With no network, pass
`--source PATH` to a copy of the source.

**`/health`'s `breached_password_list`** is `ok`, or says why the list
is not checking fully:
- `missing: ...`, the file is absent;
- `empty: ...`, it holds no keys;
- `stale: ...`, it was made by a different key version from the one this
  build reads, so its keys would match nothing;
- `incomplete: ...`, the keys read do not match the count in the file's
  header, or a line is not a key: the file is truncated or damaged. Its
  keys are still asked, but it refuses fewer than it should. Run the
  `--check` above to compare it with the source.

The file is read in full once, at startup, and `/health` reports that
reading.

Each is a `WARNING:` line on every deploy. None is fixed on the host:
the list ships with a WinGRC release. Turning `pwned_passwords_check`
off silences the warning by turning off both checks.

**Not offered: the full HIBP corpus offline** (Jarrod, 2026-11-27). It
is about 2.2 billion SHA-1 hashes, roughly 40 GB in binary form. That is
too much to ask of a self-hosting MSP for what it adds above the
15-character floor. Hashes cannot be filtered by length, so most of the
corpus is passwords the policy already refuses. It would also make a
missing list something the operator could fix, which would put it back
on the banner. It is revisited if a customer requires offline coverage
equivalent to HIBP (`docs/roadmap.md`, "The bundled breached-password
list does not exist").

To **rotate** the app's secret: put a new `WINGRC_STORAGE_SECRET_KEY` in
`.env`, run provisioning, then recreate `backend` and `worker`. Provisioning
replaces the account's secret, and the old one stops working at once, so
the app cannot reach storage until it is recreated.

### Moving a deployment off MinIO's root

For a deployment whose `WINGRC_STORAGE_ACCESS_KEY` and `_SECRET_KEY` are
MinIO's root pair. Every installation the guide described before
2026-11-23 is one. It changes credentials only: no object is moved or
rewritten. An object written under root stays readable, because a
policy grants actions on keys, not on who wrote them. Nothing below
prints a key's value.

1. **Snapshot:** `deploy/snapshot.sh`.
2. **Keep the current `.env`** for the way back:
   `cp -p .env .env.pre-storage-account.bak`. It holds every credential,
   root's pair in the app's lines among them, with `.env`'s mode. Check
   that git ignores it before going on:
   `git check-ignore .env.pre-storage-account.bak` prints the name. If
   it prints nothing, stop: the copy would sit untracked in the working
   tree, one `git add -A` from a commit. (Until 2026-11-25 this step
   said `.env.pre-storage-account`, which `.gitignore` did not cover.)
3. **Empty the app's two lines, and fill exactly those two** with
   `wingrc-app` and a new random secret:
   ```bash
   sed -i 's/^WINGRC_STORAGE_ACCESS_KEY=.*/WINGRC_STORAGE_ACCESS_KEY=/; s/^WINGRC_STORAGE_SECRET_KEY=.*/WINGRC_STORAGE_SECRET_KEY=/' .env
   deploy/generate-env.sh WINGRC_STORAGE_ACCESS_KEY WINGRC_STORAGE_SECRET_KEY
   ```
   It prints, and nothing else:
   ```
   would fill: WINGRC_STORAGE_ACCESS_KEY (empty), WINGRC_STORAGE_SECRET_KEY (empty)
   filled: WINGRC_STORAGE_ACCESS_KEY WINGRC_STORAGE_SECRET_KEY
   ```
   Then compare the two files by name, never by value:
   ```bash
   diff .env.pre-storage-account.bak .env | grep -E '^[<>]' | sed 's/=.*//'
   ```
   It prints these four lines and no others. Any other name is a line
   this step was not meant to change: put that one line back before
   going on.
   ```
   < WINGRC_STORAGE_ACCESS_KEY
   < WINGRC_STORAGE_SECRET_KEY
   > WINGRC_STORAGE_ACCESS_KEY
   > WINGRC_STORAGE_SECRET_KEY
   ```
4. **Provision:** `docker compose run --rm --no-deps -T provision`. It
   ends with `the app's account reads scoped`. The app is still on root
   and still serving.
5. **Recreate the app:** `docker compose up -d --no-deps backend worker`.
   Leave `minio` and `nginx` alone.
6. **Check:**
   - `/health`'s `storage_account.access` reads `scoped`;
   - an object stored before the move opens, both as an evidence
     download and as the org logo;
   - an upload and a delete work.

**The way back:** `cp -p .env.pre-storage-account.bak .env`, then
`docker compose up -d --no-deps backend worker`. Root was never changed,
so it still works. The app's account can stay in MinIO unused, or be
removed with root.

**Delete the copy when the walk passes:** once the release's live walk
(upload, download and delete of evidence; an object stored before the
move, as a download and as the logo; `/health` reading `scoped`) has
passed, run `rm .env.pre-storage-account.bak`. Rotate MinIO's root
password after that, never before ("MinIO's root password", above):
the rotation makes this way back restore a password MinIO refuses. On
dev.wingrc.us the condition is #146's walk.

**Restore `.env` before rolling the code back** past this change. Older
code creates its bucket on first use and lists it for snapshots, and the
app's account may do neither. With `.env` still moved, that code starts
and `/health` reads healthy while every upload, download and logo fails
(`docs/roadmap.md`, "The app reaches MinIO as root", Bench C).

## Database roles: which credential does what

A WinGRC deployment uses the database in three different capacities, and
they do not all want the same privileges. Understanding this is the
difference between a working cutover and a confusing one.

| Capacity | Configured by | Privileges it needs |
|---|---|---|
| Serving requests | `WINGRC_DATABASE_URL` | Read/write rows. No DDL. Should be subject to row-level security. |
| Running migrations | `WINGRC_MIGRATION_DATABASE_URL` | Owner: creates and alters tables. |
| Administrative CLI | `WINGRC_DATABASE_URL`, which is `wingrc_app` once cut over | The owner, for some commands, by an explicit override: see below. |

### Why two connection strings

Migrations create and alter tables; that needs the owning role. The
application does not, and it is moving to `wingrc_app` — a role that
deliberately has **no DDL rights and cannot bypass row-level security**, so
that a bug in a query cannot return another tenant's rows. One role cannot
be both, which is why `WINGRC_MIGRATION_DATABASE_URL` exists.

**Compose sets both by default (since 2026-11-23):** `WINGRC_DATABASE_URL`
is `wingrc_app` with `WINGRC_APP_DB_PASSWORD`, and
`WINGRC_MIGRATION_DATABASE_URL` is the owner with `POSTGRES_PASSWORD`. A
deployment that keeps compose's database service sets neither. Until that
date the default served requests as the owner, a superuser, so on a
fresh install no row-level security policy applied and nothing said so
(`docs/roadmap.md`, "A fresh install runs the app as a superuser").

**Where `wingrc_app`'s password is set, and why there.** Migration 0016
creates the role with no password, because a per-environment secret does
not belong in a migration. The backend's start sets it, after
migrations and before serving, through the owner's URL, and only when
the role cannot already connect (`app/app_role.py` gives the reasons a
migration and a manual step were rejected). So a fresh install, a
restored snapshot and a changed `WINGRC_APP_DB_PASSWORD` all end the same
way, with no step to remember.

**`/health` says which role a deployment serves as** (`database_role`):
the role, whether it is a superuser, has `BYPASSRLS`, or owns tables with
row-level security, and `row_level_security`: `enforced`, or `bypassed:`
with the reason. `deploy.sh` prints the body, so every deploy shows it. It
is reported, not a readiness condition: a deployment may serve as another
role on purpose, and a restart would not change it.

If you set the migration URL yourself, it must name the **same host, port and database** as
`WINGRC_DATABASE_URL` and differ only in the user. Migrating one database
while the application serves another is refused rather than attempted.

Two things fail loudly rather than quietly, on purpose — a migration
silently running as the wrong role, or against the wrong database, is how a
security cutover gets undone without anyone noticing:

- A migration URL naming a different database exits with both targets
  printed.
- A connected role that cannot create objects in `public` exits naming
  `WINGRC_MIGRATION_DATABASE_URL`, rather than failing partway through some
  migration with a message about a table.

### A deployment still serving as the owner

This is any deployment whose `.env` sets neither `WINGRC_DATABASE_URL` nor
`WINGRC_APP_DB_PASSWORD`: every compose install made before 2026-11-23
that was never moved by hand. **With this version's compose file it does
not start.** Compose refuses, naming the variable:

```
required variable WINGRC_APP_DB_PASSWORD is missing a value: WINGRC_APP_DB_PASSWORD is required -- set it in .env, see docs/deployment.md
```

That refusal is deliberate. The alternative was to keep serving as the
owner without a word, which is what the old default did. To move:

1. **Take a snapshot** (`deploy/snapshot.sh`).
2. **`deploy/generate-env.sh WINGRC_APP_DB_PASSWORD`.** It prints
   `would fill: WINGRC_APP_DB_PASSWORD (absent)` (or `(empty)`), then
   `filled: WINGRC_APP_DB_PASSWORD`.
3. **`deploy/deploy.sh`.** The backend's start sets `wingrc_app`'s
   password, then serves as it. The deploy's `/health` body must show
   `"row_level_security": "enforced"`.
4. **From then on the CLI runs as the app role**, so the commands listed
   below need the owner override.

Live has served as the app role since 2026-09-29, so the code has run
this way for weeks. What changes for the deployment is that a query
which forgets its org scope raises or returns nothing, instead of
another tenant's rows.

**To keep serving as the owner, on purpose,** set `WINGRC_DATABASE_URL` in
`.env` to the owner's URL. Compose then uses it and never reads
`WINGRC_APP_DB_PASSWORD`, and `/health` reports
`bypassed: wingrc is a superuser`, so the choice shows in every deploy.

A deployment that already sets `WINGRC_DATABASE_URL` to `wingrc_app` (live
does) needs no change: compose reads the URL and never evaluates the
default it replaces (measured 2026-11-23). Do not fill
`WINGRC_APP_DB_PASSWORD` there: nothing reads it, and a value nobody
reads looks like the app's password to the next person. Before
2026-11-25 `generate-env.sh` filled it unasked, which is how live's
`.env` briefly held one during the move off MinIO's root.

### The CLI runs as the app role

`wingrc` and `wingrc-admin` commands connect via `WINGRC_DATABASE_URL`,
which is `wingrc_app` by compose's default, so every command runs as the
app role unless told otherwise. On live, since 2026-09-29, both the backend and the worker
carry `WINGRC_DATABASE_URL` as `wingrc_app` and
`WINGRC_MIGRATION_DATABASE_URL` as the owner. This section said "the CLI
runs as the owner" until 2026-11-10, and a deploy step written from it
ran a cross-tenant command as the app role, which read zero rows
(`docs/roadmap.md`, "A zero nobody checked").

Several commands genuinely need the owner:

- `wingrc-admin` (bootstrap-admin) creates the first organization and the
  first user — there is no org context yet for row-level security to scope
  to, by definition.
- `wingrc reset-dev` deletes across every tenant in the database.
- `wingrc sprs-rescore` and `backfill-missing-control-states` read every
  tenant's assessments.
- `wingrc seed` / `seed-catalog` / `seed-baselines` write deployment-wide
  reference data that belongs to no tenant.
- `wingrc scope` and `wingrc render` look read-only but call
  `get_or_create_org`, which writes.

**Run those with the owner override**, inside the backend container,
where the owner URL is already set. Nothing is typed or printed:

```bash
docker compose exec -T backend sh -c \
  'WINGRC_DATABASE_URL="$WINGRC_MIGRATION_DATABASE_URL" wingrc sprs-rescore --reason "…"'
```

**Only `sprs-rescore` and `backfill-missing-control-states` refuse when
run without it.** As the app role, `scope` and `render` read one org
without setting it, so they print nothing and write an empty workbook.
Use the override for them until that is fixed (`docs/roadmap.md`'s
table of every command). The `--db-url` flag some commands take does
nothing; use the override above instead.

The snapshot commands need no override: they connect through
`WINGRC_MIGRATION_DATABASE_URL` themselves, with `row_security = off`.

Forcing these through `wingrc_app` would mean weakening that role or adding
bypasses to it — both worse than an honest "this tool runs as the owner".

**The consequence, stated plainly because it is an operational
requirement, not a footnote:** the CLI is a privileged administrative tool.
Its access is controlled by who can reach the host and the credential, not
by row-level security, and since the `wingrc_app` cutover the owner
override is the main thing still holding owner rights. Treat the owner credential the same
way `docs/email-setup.md` and the credential-encryption-key guidance treat
their secrets — in the operator's password manager or secrets store, not
only in a `.env` on a machine that may be rebuilt — and limit shell access
to the deployment host accordingly.

---

## Follow-ups not covered by this baseline

- **HSTS** — commented out in `deploy/nginx/nginx.conf`. Enable once this
  deployment's HTTPS has run reliably for a while; enabling it before that
  risks locking out access on a cert hiccup, since browsers cache it and
  there's no server-side way to un-cache early.
- **PDF rendering, connectors, auth/RBAC polish, etc.** — see
  [docs/roadmap.md](roadmap.md) for the application feature roadmap; this
  guide only covers infrastructure.
