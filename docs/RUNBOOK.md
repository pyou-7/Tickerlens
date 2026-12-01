# Tickerlens — Operations runbook

Short guide for deploying, checking, and rolling back the hosted site. Checked against the tree on 2026-12-01 at `250a71e` (`Dockerfile`, `entrypoint.sh`, `src/tickerlens/main.py`, `src/tickerlens/auth.py`, `src/tickerlens/config.py`, `src/tickerlens/proxy_scheme.py`, `src/tickerlens/models/database.py`, `.github/workflows/tests.yml`, `tests/conftest.py`, `tests/ci_fixtures.py`, `README.md`, `docs/ARCHITECTURE.md`).

This file names environment variables only. It does not contain secret values, passcodes, or a public hostname. The hostname is not in the repo.

## What this repo does not declare

Treat the following as **unverified**. They are not in the current tree:

- The Railway project, service name, and whether a push to `main` starts a deploy. There is no `railway.toml`, `railway.json`, or `Procfile`. `.github/workflows/tests.yml` runs pytest and does not deploy.
- Whether a volume is mounted at `/data` on the live service. The entrypoint only special-cases that path when the directory exists.
- Whether `TICKERLENS_PASSCODE` is set on the host. The code turns the gate on only when that variable is non-empty.
- Whether Railway is configured to call `/healthz`. The image has no `HEALTHCHECK` instruction. The route exists so a probe can use it.
- Railway dashboard click-paths, deployment IDs, and any backup of `/data/tickerlens.db`. No restore procedure is in the repo.

A note in the `docs/PROJECT_STATUS.md` batch log (2026-11-16) says that, on that day, Railway auto-deployed pushes to `main`, with no watch paths, healthcheck, or wait-for-CI. `docs/DECISIONS.md` the same day says code deploys on push and the volume database does not. That is a historical observation, not a current dashboard check.

## How a deploy from main gets to a container

1. A pull request merge (or any other push) to `main` runs the `Tests` workflow. That job does not build the image and does not ship it.
2. The image a host would run is `Dockerfile`: `python:3.12-slim`, `pip install -r requirements.txt`, then `src/`, `alembic/`, `alembic.ini`, the committed `tickerlens.db`, and `entrypoint.sh`. `EXPOSE 8123` is image metadata. The process bind port is `${PORT:-8123}` in the entrypoint. `WORKDIR` is `/app`.
3. If the host builds that Dockerfile from `main` and starts the container, startup is the entrypoint below. Whether Railway does that on every `main` push is unverified (see above).

## What the container does at startup

`entrypoint.sh` (`set -e`):

1. If `/data` is a directory and `/data/tickerlens.db` is missing, copy `/app/tickerlens.db` to `/data/tickerlens.db`. The log line is `Seeding /data/tickerlens.db from image...`.
2. If `/data` is a directory, set `DATABASE_URL` to `sqlite:////data/tickerlens.db` (four slashes: absolute path). This overwrites a `DATABASE_URL` that was already in the environment. An existing `/data/tickerlens.db` is left as it is. A later image does not refresh it.
3. If `/data` is not a directory, the script does not copy a database and does not set `DATABASE_URL`. `config.py` then defaults to `sqlite:///tickerlens.db`. With the container working directory `/app`, that relative URL is the file the image copied to `/app/tickerlens.db`.
4. Set `PYTHONPATH=/app/src` and exec `uvicorn tickerlens.main:app --host 0.0.0.0 --port ${PORT:-8123}`.

The entrypoint comment says Railway provides `$PORT` and that the default `8123` matches local dev. `config.py` does not read `PORT`.

On process start, the FastAPI lifespan in `main.py` then:

1. `create_tables()` — SQLAlchemy `create_all` for imported models. Idempotent. It does not alter columns on a table that already exists.
2. `ensure_schema()` — for each model column missing from an existing table, `ALTER TABLE ... ADD COLUMN`. Columns are nullable. Failures are logged as `Schema migration check failed` and swallowed, so a failed check does not by itself stop startup.
3. `auth.warn_if_gate_off()` — a warning log when `TICKERLENS_PASSCODE` is unset.

There is no automatic Alembic upgrade. `entrypoint.sh` and the lifespan never invoke `alembic`. The image still contains `alembic/` and `alembic.ini`. A deploy does not move `alembic_version` on an existing volume file. New nullable columns on that file arrive through `ensure_schema()`, not through `alembic upgrade`.

## Environment variable names

Values belong in the host environment or in a gitignored `.env`. Do not commit them.

| Name | Required to boot? | What the repo says |
|---|---|---|
| `EDGAR_USER_AGENT` | Yes. `Settings` rejects an empty value. | Sent on SEC requests. No default. |
| `TICKERLENS_PASSCODE` | No. | Non-empty turns the gate on. Unset or empty leaves the site open and logs a warning. |
| `DATABASE_URL` | No. | Default `sqlite:///tickerlens.db`. When `/data` exists, the entrypoint replaces it with `sqlite:////data/tickerlens.db`. |
| `PORT` | No. | Read only by `entrypoint.sh`. Default `8123`. |
| `EDGAR_CACHE_DIR` | No. | Default `.edgar_cache`. Raw SEC JSON cache. Not read by the entrypoint. |

`TICKERLENS_PASSCODE` is the shared gate secret. This runbook does not record a value, and the repo does not contain one.

## Post-deploy smoke check

Use the public origin you already have. It is not stored in this repo. These requests stay on paths that `auth.py` exempts when the gate is on: `/healthz`, `/login`, `/favicon.ico`, and `/static/*`. Do not POST `/login`, do not send `Authorization`, and do not follow redirects onto `/`.

`GET` and `HEAD` `/healthz` are both registered and return 200 without a cookie. The `GET` body is `{"status":"ok"}`.

`GET` `/login` is the passcode form when the gate is on (HTTP 200, title `Tickerlens — Enter passcode`). When the variable is unset, the same route returns 303 to `/` and does not render the form. `HEAD` `/login` is not registered. `auth.py` notes that a plain FastAPI `GET` route does not include `HEAD`, so a `HEAD` to `/login` is 405.

`GET` and `HEAD` `/favicon.ico` are both registered. Both return 200 with `Content-Type` `image/png` (the PWA icon, not an `.ico` payload).

`GET` `/static/manifest.json` is served by the `/static` mount and is exempt. The committed file has `"name": "Tickerlens — Financial Research"` and `"display": "standalone"`.

Rendered static URLs are absolute, and they are `https` only after the scheme upgrade. `HttpsProxySchemeMiddleware` (`src/tickerlens/proxy_scheme.py`) sets the request scheme to `https` when the socket scheme is `http` and every `X-Forwarded-Proto` value is exactly `https`. It does not honor `Forwarded` or `X-Forwarded-For`, and it does not treat `http` or a mixed list as https. The code comment states that Railway's edge overwrites `X-Forwarded-Proto` and sets `https`. Whether the live edge still does that is unverified; the check below is how you see what this deploy actually rendered.

On a 200 `/login` response, these `url_for` links in `templates/login.html` should be `https://<that host>/static/...` and should not be `http://`:

- `/static/manifest.json`
- `/static/icons/icon-192.png`
- `/static/icons/icon.svg`

Fonts and Tailwind on that page are separate CDN URLs already written as `https` in the template. They are not the proxy-scheme check.

`GET /static` (no trailing slash) is also exempt. It returns 307. With the upgrade applied, `Location` is `https://<that host>/static/`.

```bash
ORIGIN="https://YOUR_PUBLIC_ORIGIN"   # not in the repo; do not commit it

curl -sS -o /tmp/tl-healthz.json -w 'GET /healthz %{http_code}\n' "$ORIGIN/healthz"
curl -sS -o /dev/null -D - -w 'HEAD /healthz %{http_code}\n' -X HEAD "$ORIGIN/healthz"
curl -sS -o /tmp/tl-login.html -D /tmp/tl-login.hdr -w 'GET /login %{http_code}\n' "$ORIGIN/login"
curl -sS -o /dev/null -D - -w 'GET /favicon.ico %{http_code} %{content_type}\n' "$ORIGIN/favicon.ico"
curl -sS -o /dev/null -D - -w 'HEAD /favicon.ico %{http_code} %{content_type}\n' -X HEAD "$ORIGIN/favicon.ico"
curl -sS -o /tmp/tl-manifest.json -w 'GET /static/manifest.json %{http_code}\n' "$ORIGIN/static/manifest.json"
curl -sS -o /dev/null -D - -w 'GET /static %{http_code}\n' "$ORIGIN/static"
```

Pass looks like this:

- `GET` and `HEAD` `/healthz` are both 200, and `/tmp/tl-healthz.json` is `{"status":"ok"}`.
- `GET` `/login` is 200 when the gate is on. The saved HTML contains `href="https://` for the three static paths above, and no `http://` href for those paths. A 303 means the gate is off on this process (`TICKERLENS_PASSCODE` unset); the HTML check does not apply to that response.
- Both favicon requests are 200 and `image/png`.
- `GET` `/static/manifest.json` is 200 and the body is the manifest JSON.
- `GET` `/static` is 307 and the `Location` header starts with `https://`.

A 307 from `/healthz`, `/favicon.ico`, or `/static/manifest.json` to `/login` means that path was not treated as exempt. That is a failed smoke check.

## Rollback

Two ways. Neither one replaces an existing `/data/tickerlens.db`. The entrypoint copies the image database only when that file is missing, so a code rollback leaves the volume file in place. The repo has no backup or restore steps for that file.

**Revert the merge through a pull request.** On a branch from current `main`, run `git revert -m 1 <merge-commit>` for the merge you want to undo, push the branch, and open a pull request into `main`. Do not force-push `main`. The `Tests` workflow runs on that pull request. After it merges, a new `main` push runs `Tests` again. Whether the host then builds the reverted commit is the same unverified deploy wiring as above.

**Redeploy a previous deployment from the Railway dashboard.** Pick an older deployment of this service and redeploy it. The repo does not describe the dashboard controls, so do not invent a click-path. That action runs the image from the older build. It still will not overwrite `/data/tickerlens.db` when the file is already there.

## What CI runs

Workflow file: `.github/workflows/tests.yml`. Workflow name: `Tests`. Job name: `pytest`.

| | |
|---|---|
| Triggers | Every `pull_request`, and `push` to `main` |
| Runner | `ubuntu-latest`, timeout 20 minutes |
| Permissions | `contents: read`, `actions: write` (the write is for the uv cache) |
| Concurrency | `tests-${{ github.workflow }}-${{ github.ref }}`, cancel in progress |
| Setup | `actions/checkout`, `astral-sh/setup-uv` with Python 3.12, then `uv sync --locked` |
| Tests | `uv run --locked --offline pytest` |
| Deploy | None |
| Secrets | None |

The job sets `EDGAR_USER_AGENT` to a dummy non-empty string (not a real contact; the value is in the workflow file) and `DATABASE_URL` to `sqlite:///tickerlens.db`. It leaves `TICKERLENS_PASSCODE` unset, so the gate stays off unless a test sets it. The checkout includes the committed `tickerlens.db` even though `.gitignore` lists that name. `.edgar_cache/` is gitignored and unused.

The push of `250a71e` to `main` (Actions run `46596563918`, 2026-12-01) finished green:

```text
2220 passed, 419 skipped, 30 xfailed, 58 warnings in 30.43s
```

Those skip and xfail counts are expected on a checkout that lacks the developer fixtures and uses the committed database. A later commit can change the counts. A failed or error result is not expected.

## Skipped tests (developer-only fixtures)

`tests/conftest.py` skips a test when it depends on a fixture that is not in git. `tests/ci_fixtures.py` decides that by scanning the test file.

Skipped when the directory is missing:

- `/home/hatch/workspace/goals/tickerlens-app-build/hidden_files/blast_html` — an absolute exhibit cache on a developer machine. Reason text: `needs the local exhibit cache at ... (developer machine only; not in the repo)`.

Skipped when either file is missing:

- `hidden_files/blast233_guidance_new.json`
- `hidden_files/blast235_guidance_new.json`

Reason text: `needs hidden_files/blast233_guidance_new.json and hidden_files/blast235_guidance_new.json (local blast artifacts; not in the repo)`.

Tests that do not touch those paths still run. Three exhibits used by individual pins are checked in under `tests/fixtures/exhibits`; those tests read only that directory and are not skipped for this reason. CI does not have the blast cache or the two JSON files, so it reports the skips. That is not a failure.

## Xfailed tests (stale committed seed database)

`tests/conftest.py` marks the node ids in `tests/ci_fixtures.py` `STALE_DB_NODEIDS` as `pytest.mark.xfail(..., strict=False)`. There are 30 ids, in:

- `tests/data/test_freshness_batch291.py`
- `tests/data/test_batch299_repairs.py`
- `tests/data/test_batch300_repairs.py`
- `tests/data/test_batch301_repairs.py`
- `tests/data/test_batch302_repairs.py`
- `tests/data/test_batch303_repairs.py`

Reason text: `committed tickerlens.db snapshot is behind batches 291 and 299-303; these checks describe stored-row repairs that were not committed with the database`.

`xfailed` means the test ran against that snapshot and failed in the way the marker expects. `strict=False` means if one of them starts passing, pytest reports `XPASS` and does not fail the run. They are not a green signal that the stored rows match those repairs. Updating the committed database is out of scope for this runbook.
