# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

**RuLeaks.ArchiveBox** — a minimal fork of [ArchiveBox](https://github.com/ArchiveBox/ArchiveBox) 0.9.77 (MIT) used
as an internal **page-capture service** for RuLeaks.dsStalker (`D:\JSProjs\RuLeaksFoottracker`): archives of the
pages in a dossier's «Соцсети» / «Ссылки» sections. dsStalker sends a URL over the REST API, ArchiveBox captures it
with a fixed set of plugins, dsStalker reads the files from disk, uploads them to the user's Google Drive and deletes
the snapshot. ArchiveBox's own users, UI, public index, search and schedules are not used.

Design and every decision behind it: `docs/ARCHITECTURE.md` (Russian) — keep it in sync when a decision changes.
Talk to the user in Russian; code and commands as they are. Upstream docs are not kept here: https://github.com/ArchiveBox/ArchiveBox/wiki (match them to the pinned 0.9.77).

Related projects:
- `D:\JSProjs\RuLeaksFoottracker` — the only client (Node/Fastify/tRPC). Its `CLAUDE.md` / `ARCHITECTURE.md`
  describe dossiers, web links (`LinkItem`, `features/dossiers/WebLinks.tsx`), job patterns (`pages/jobs.ts`) and the
  nginx CSP. Google Drive upload, OAuth tokens and permissions live there, not here.
- Upstream plugin packages (pinned in `pyproject.toml` / `uv.lock`): `abx-dl`, `abx-plugins`, `abxpkg`, `abxbus` —
  the capture logic lives in `abx-plugins` (`abx_plugins/plugins/<name>/config.json` + `on_Snapshot__*` hooks),
  installed into `.venv`, not in this repo.

## Commands

Linux only (upstream does not support native Windows) — on the Windows dev machine run them in WSL. Use `uv`,
never system `python`/`pip`.

```bash
uv sync --dev --python 3.13                      # dev environment (.venv); production: uv sync --frozen
# WSL on the Windows machine: keep the venv off NTFS — export UV_PROJECT_ENVIRONMENT=$HOME/venvs/ruleaks-archivebox
mkdir -p data && cd data
uv run --project .. archivebox init --install    # collection + plugin binaries (all enabled; prod limits them via PLUGINS)
uv run --project .. archivebox server            # API on 127.0.0.1:5797 (BIND_ADDR)
uv run --project .. archivebox add --plugins=archivewebpage,pdf,title 'https://example.com'
uv run --project .. archivebox status

uv run pytest archivebox/tests -x                # tests (bin/test.sh wraps this)
uv run pytest archivebox/tests/test_x.py -k name # one test
uv run prek run --all-files                      # ruff format/check, codespell, pyupgrade… (.pre-commit-config.yaml)
```

Collection commands run from inside an initialized data directory. Upstream test rules still apply: tests use
real CLI/API calls, real DB rows, files and subprocesses — no mocks, monkeypatches or fake binaries; never weaken
assertions or skip tests; start a behaviour fix with a failing test where practical.

## Deployment

Step-by-step runbook: `docs/DEPLOY.md` (keep it in sync with `deploy/` and ARCHITECTURE.md §6).
Same LXC as dsStalker, **no Docker**. Code in `/srv/archivebox/app`, data in `/srv/archivebox/data`, home for
Chrome/npm caches `/srv/archivebox/home`, system user `archivebox`; dsStalker's user only reads `data/archive/`.
`deploy/` holds examples:
- `deploy/archivebox.env.example` — the whole service environment (DB, `ABXPKG_LIB_DIR`, `HOME`/`XDG_*`, the
  always-off list). Upstream defaults are unsafe here: `PERMISSIONS=public`, `PUBLIC_INDEX=True`,
  `SEARCH_BACKEND_ENGINE=sonic`, binaries in `~/.config/abx/lib` (hidden by `ProtectHome`).
- `deploy/bin/archivebox-cli` — run manual commands (`init --install`, `update --migrate-only`, `config`) with the
  same env file; plain `archivebox init` without `ARCHIVEBOX_DATABASE_ENGINE` silently creates a SQLite collection.
- `deploy/bin/archivebox-update` — the only way to update code on the server (root): `umask 022`, pull, `uv sync`,
  `chmod -R go+rX` (root's strict umask left pulled files unreadable → `PermissionError` on import), `init`, restart,
  then checks the log's `RuLeaks.ArchiveBox commit` line against `HEAD`.
- `deploy/sql/create-db.sql` — own role + database on the existing PostgreSQL server in the same LXC (127.0.0.1, no
  SSL; no CREATEDB; dsStalker's DB has `CONNECT` revoked from `PUBLIC`). Create the DB beforehand; `misc/db.py` `ensure_database_ready()` then only checks the connection.
- `deploy/systemd/ruleaks-archivebox.service` — `archivebox server`, memory/CPU/task limits (Chrome must not OOM the
  whole LXC), `ProtectSystem=strict`, `KillMode=mixed`; `Requires=nftables.service`. No `ExecReload`: ArchiveBox
  treats SIGHUP as shutdown. Never add `RestrictNamespaces=` / `MemoryDenyWriteExecute=` (Chrome sandbox, V8 JIT).
- `deploy/nftables/archivebox-egress.nft` — egress filter by socket owner (own chain via `meta skuid … jump`, so
  socketless kernel packets — NDP/MLD — are untouched): user `archivebox` reaches only the public internet, the PG
  host:5432 and DNS; loopback is open (Chrome's CDP uses a random 127.0.0.1 port) except the ports of other local
  services (dsStalker, nginx, ArchiveBox's own API 5797) on any local address. Upstream has no SSRF protection; this
  filter is it.
- Egress channels (ARCHITECTURE.md §6 «Каналы выхода», DEPLOY.md step 12; code in `api/v1_ruleaks.py`): exit VDS
  nodes reached over WireGuard (`deploy/wireguard/`, `deploy/exit-node/`), each a SOCKS5 (`microsocks`) on its tunnel
  address; a capture's Chrome gets `--proxy-server` of the chosen channel via crawl `CHROME_ARGS_EXTRA`; the
  `archivebox` uid may reach only those proxies (`archivebox-egress-channels.nft`, fail-closed); optional `direct`
  channel = local microsocks as `archivebox-direct`. Registry: `RULEAKS_CHANNELS` / `RULEAKS_DEFAULT_CHANNEL`.

Keep the API on 127.0.0.1 and never proxy it through nginx: some upstream endpoints are `auth=None`
(`auth/get_api_token`, `crawls/crawl/{id}/files/*`, `core/snapshot/{id}/screencast.jpg`, `core/tags/autocomplete/`).
Chrome's sandbox stays on (`CHROME_SANDBOX=True`; needs user namespaces in the LXC) — never `--no-sandbox` for
hostile pages.

## Configuration

Upstream config system unchanged (`archivebox/config/`): `data/ArchiveBox.conf`, env vars, `archivebox config --set`.
Secrets go to `/srv/archivebox/archivebox.env` (mode 600) or `ArchiveBox.conf` — both gitignored, never committed.

- **Database**: `ARCHIVEBOX_DATABASE_ENGINE=postgres` + `ARCHIVEBOX_DATABASE_HOST/PORT/NAME/USER/PASSWORD`
  (`DatabaseConfig` in `config/common.py`, `misc/db.py`, `core/settings.py`). SSL via libpq env (`PGSSLMODE`,
  `PGSSLROOTCERT`) — psycopg 3 reads them. SQLite is upstream's default and is not used in production.
- **Forbidden plugins are blocked in code**, not by config: a crawl's explicit `PLUGINS` list overrides
  `*_ENABLED=False` upstream. `RULEAKS_FORBIDDEN_PLUGINS` in `plugins/discovery.py` (archivedotorg, twocaptcha,
  tlsnotary, AI agents, cloud/SaaS downloaders) is removed from `get_capture_plugin_catalog()`, which the runner,
  binary install and `*_ENABLED` derivation use; `POST cli/add` rejects them with 422. After every upstream update
  list `abx_plugins/plugins/` and add new plugins that send data to third parties (new plugins are on by default).
- **Always off in config** (`deploy/archivebox.env.example`, second line of defence): `PERMISSIONS=private`,
  `PUBLIC_INDEX=False`, `PUBLIC_ADD_VIEW=False`, `SEARCH_BACKEND_ENGINE=` (empty — otherwise `search_backend_sonic`
  is added to every plugin list), the `*_ENABLED=False` flags of the forbidden plugins, `DELETE_AFTER=1d` as a
  safety net. Never set `REVERSE_PROXY_WHITELIST` (local processes could log in via the `Remote-User` header).
- **Plugins per request**: dsStalker always sends an explicit `plugins` list in `POST /api/v1/cli/add`
  (ARCHITECTURE.md §5), never "everything enabled". **Only two archive formats: WACZ (`archivewebpage`) and PDF
  (`pdf`, plus `pdfcompress`)**, plus `chrome`, metadata (`title,favicon,headers,redirects`) and page cleanup
  (`modalcloser,istilldontcareaboutcookies,ublock,infiniscroll`). Enforced by `RULEAKS_API_ALLOWED_PLUGINS`
  (`ServerConfig`, set in the env file; `cli/add` with any other plugin or an empty list → 422); the same set in
  `PLUGINS` limits `install` to these binaries. API-level only — the runner and upstream tests still run any
  non-forbidden plugin.
- **Fork plugins**: `archivebox/ruleaks_plugins/` (added to `get_plugin_catalog()` in `plugins/discovery.py`), same
  layout as `abx_plugins/plugins/<name>/`; hook files must be committed executable (`git update-index --chmod=+x`).
  `pdfcompress` (hook 53, after `pdf` 52) recompresses `pdf/output.pdf` losslessly with `qpdf` (apt package) into
  `pdfcompress/output.pdf`; its tests need `qpdf` installed.

## API used by dsStalker

Full client contract (requests, responses, statuses, file paths, deletion): `docs/ARCHITECTURE.md` §4.1. The client
in dsStalker is not written yet.

`/api/v1/`, header `X-ArchiveBox-API-Key` (or Bearer; never `?api_key=`), one superuser service token:
`POST cli/add` (`AddCommandSchema` in `api/v1_cli.py`: `urls`, `plugins` as a comma-separated string, `depth=0`,
`persona="Default"`, no `tag`, `only_new=false`, `snapshot_max_size`, `crawl_timeout`, optional `channel`; returns
`crawl_id`), `GET ruleaks/channels` (egress channels: `name`, `label`, `default`, `up`; never proxy addresses),
`GET core/snapshots?crawl_id=…` (the only way to find the snapshot) / `GET core/snapshot/{id}` (`SnapshotSchema` in `api/v1_core.py`: `status`,
`archiveresults`, `output_dir`, `output_size`), `GET core/archiveresults`, then `DELETE crawls/crawl/{crawl_id}`
(snapshots, files, crawl dir with logs, rows). `output_dir` (RuLeaks field) is the
absolute disk path; `archive_path` is a URL path, not a disk path. `DELETE core/snapshot/{id}` alone leaves the
Crawl row with the target URL and the crawl dir.
Changing these schemas breaks dsStalker — keep them backward compatible or change both projects together.
dsStalker sends no tags and no dossier data — only URLs, the plugin list and the channel name.

## Fork policy

- Minimal fork: prefer config and the per-request plugin list; code changes only where config cannot do it, small and
  marked with a `RuLeaks:` comment, so upstream updates stay mergeable. `IN_DOCKER` branches in the code are left in
  place on purpose.
- Upstream updates: move to a pinned upstream release, re-run tests, re-check plugin defaults and the always-off list.
- Removed from upstream (do not bring back): Dockerfile/compose and `bin/*docker*` scripts, the release pipeline
  (PyPI/Docker/staging scripts, `.github`, their tests), `publicsite/` except `publicsite/assets/social-card.png`
  (a test fixture), the docs build (Sphinx/readthedocs, apidocs) and its dev deps, `skills/`, telemetry/CI dev deps
  (logfire, opentelemetry, viztracer, GitHub annotations). `etc/package.json` stays: tests and `bumpver` read it.
  bumpver has `tag=false`/`push=false`.
- Unused upstream apps (search, importers, memento, progressmonitor, LDAP, MCP, schedules, webhooks, admin UI) stay
  in the code, dormant: removing them means migration/import surgery. Turn them off with config instead.
- Migrations: Django's; never edit an applied one, add a new migration. The production DB is applied by the user.

## Git

Commit on `main`; no branches unless asked. `.gitattributes` forces LF (the code runs on Linux; the Windows checkout
must not turn shell scripts into CRLF). Never commit `data/`, `ArchiveBox.conf`, `*.env` or any token.
