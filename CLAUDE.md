# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

**RuLeaks.ArchiveBox** — a minimal fork of [ArchiveBox](https://github.com/ArchiveBox/ArchiveBox) 0.9.77 (MIT) used
as an internal **page-capture service** for RuLeaks.Следопыт (`D:\JSProjs\RuLeaksFoottracker`): archives of the
pages in a dossier's «Соцсети» / «Ссылки» sections. Следопыт sends a URL over the REST API, ArchiveBox captures it
with a fixed set of plugins, Следопыт reads the files from disk, uploads them to the user's Google Drive and deletes
the snapshot. ArchiveBox's own users, UI, public index, search and schedules are not used.

Design and every decision behind it: `docs/ARCHITECTURE.md` (Russian) — keep it in sync when a decision changes.
Talk to the user in Russian; code and commands as they are. Original upstream docs: `docs/upstream/`.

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
uv sync --dev --all-extras                       # environment (.venv)
mkdir -p data && cd data
uv run --project .. archivebox init --install    # collection + plugin binaries (Chrome, Node, single-file…) in data/lib
uv run --project .. archivebox server            # API on 127.0.0.1:5797 (BIND_ADDR)
uv run --project .. archivebox add --plugins=title,singlefile,screenshot,pdf 'https://example.com'
uv run --project .. archivebox status

uv run pytest archivebox/tests -x                # tests (bin/test.sh wraps this)
uv run pytest archivebox/tests/test_x.py -k name # one test
uv run prek run --all-files                      # ruff format/check, codespell, pyupgrade… (.pre-commit-config.yaml)
```

Collection commands run from inside an initialized data directory. Upstream test rules still apply: tests use
real CLI/API calls, real DB rows, files and subprocesses — no mocks, monkeypatches or fake binaries; never weaken
assertions or skip tests; start a behaviour fix with a failing test where practical.

## Deployment

Same LXC as Следопыт, **no Docker**. Code in `/srv/archivebox/app`, data in `/srv/archivebox/data`, system user
`archivebox`; Следопыт's user only reads `data/archive/`. `deploy/` holds examples:
- `deploy/sql/create-db.sql` — own role + database on the existing PostgreSQL server (no CREATEDB, no access to
  Следопыт's DB). Create the DB beforehand; `misc/db.py` `ensure_database_ready()` then only checks the connection.
- `deploy/systemd/ruleaks-archivebox.service` — `archivebox server`, memory/CPU/task limits (Chrome must not OOM the
  whole LXC), `ProtectSystem=strict`; `Requires=nftables.service`.
- `deploy/nftables/archivebox-egress.nft` — egress filter by socket owner: user `archivebox` reaches only the public
  internet, the PG host:5432 and DNS; loopback is open (Chrome's CDP uses a random 127.0.0.1 port) except the ports of
  other local services (Следопыт, nginx, ArchiveBox's own API 5797). Upstream has no SSRF protection; this filter is it.

Keep the API on 127.0.0.1 and never proxy it through nginx: some upstream endpoints are `auth=None`
(`core/snapshots/export/*`, `crawls/crawl/{id}/files/*`). Chrome's sandbox stays on (`CHROME_SANDBOX=True`; needs
user namespaces in the LXC) — never `--no-sandbox` for hostile pages.

## Configuration

Upstream config system unchanged (`archivebox/config/`): `data/ArchiveBox.conf`, env vars, `archivebox config --set`.
Secrets go to `/srv/archivebox/archivebox.env` (mode 600) or `ArchiveBox.conf` — both gitignored, never committed.

- **Database**: `ARCHIVEBOX_DATABASE_ENGINE=postgres` + `ARCHIVEBOX_DATABASE_HOST/PORT/NAME/USER/PASSWORD`
  (`DatabaseConfig` in `config/common.py`, `misc/db.py`, `core/settings.py`). SSL via libpq env (`PGSSLMODE`,
  `PGSSLROOTCERT`) — psycopg 3 reads them. SQLite is upstream's default and is not used in production.
- **Always off** (privacy / OPSEC — check again after every upstream update, new plugins are on by default):
  `ARCHIVEDOTORG_ENABLED=False` (submits the URL to the Wayback Machine — public leak of interest in the target),
  `TWOCAPTCHA_ENABLED=False`, AI plugins (`claudecode*`, `claudechrome`, `opencode`, `autosummary`, `autotag`,
  `stagehand`), `PUBLIC_INDEX=False`, `PUBLIC_ADD_VIEW=False`, `PERMISSIONS=private`.
- **Plugins per request**: Следопыт always sends an explicit `plugins` list in `POST /api/v1/cli/add`
  (ARCHITECTURE.md §5), never "everything enabled". Base set: `chrome,title,favicon,headers,redirects,ssl,singlefile,
  screenshot,pdf,chrome_mhtml,hashes`; optional `ytdlp`, `gallerydl`, `archivewebpage`, `readability`/`htmltotext`.

## API used by Следопыт

`/api/v1/`, header `X-ArchiveBox-API-Key` (or Bearer), one service token: `POST cli/add` (`AddCommandSchema` in
`api/v1_cli.py`: `urls`, `plugins`, `depth=0`, `tag="ft:<job id>"`, `only_new=false`, `snapshot_max_size`,
`crawl_timeout`), `GET core/snapshots?tag=…` / `GET core/snapshot/{id}` (`SnapshotSchema` in `api/v1_core.py`:
`status`, `archiveresults`, `archive_path`, `output_size`), `GET core/archiveresults`, `DELETE core/snapshot/{id}`.
Changing these schemas breaks Следопыт — keep them backward compatible or change both projects together.
Tags carry only the job id, never dossier data.

## Fork policy

- Minimal fork: prefer config and the per-request plugin list; code changes only where config cannot do it, small and
  marked with a `RuLeaks:` comment, so upstream updates stay mergeable. `IN_DOCKER` branches in the code are left in
  place on purpose.
- Upstream updates: move to a pinned upstream release, re-run tests, re-check plugin defaults and the always-off list.
- Removed from upstream (do not bring back): Dockerfile/compose and `bin/*docker*` scripts, the release pipeline
  (PyPI/Docker/staging scripts, `.github`, their tests), `publicsite/` except `publicsite/assets/social-card.png`
  (a test fixture), the docs build (Sphinx/readthedocs, apidocs). `etc/package.json` stays: tests and `bumpver` read it.
- Migrations: Django's; never edit an applied one, add a new migration. The production DB is applied by the user.

## Git

Commit on `main`; no branches unless asked. `.gitattributes` forces LF (the code runs on Linux; the Windows checkout
must not turn shell scripts into CRLF). Never commit `data/`, `ArchiveBox.conf`, `*.env` or any token.
