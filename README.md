# watch_web

Backend of the Radio Monitoring System: a FastAPI service for posts, observations and their frequency bands,
media (uploads, on-demand thumbnails through imgproxy, video posters and storyboards), role-based access on a
scope tree and client-certificate (mTLS) login behind nginx.

## Stack

- Python 3.13, FastAPI, SQLAlchemy (async), Alembic; MariaDB 11.6+ in production, SQLite in tests
- nginx (TLS, client certificates, media offload), imgproxy (thumbnails), ffmpeg (media worker)
- Docker Compose for the application containers; database, nginx and media storage stay on the host

## Development

```bash
python -m venv venv
venv/Scripts/pip install -r requirements-dev.txt    # Windows; venv/bin/pip elsewhere (includes requirements.txt)
venv/Scripts/python -m app.main                       # API with app/config.toml (development defaults)
venv/Scripts/python -m pytest -n auto                 # in-memory SQLite, no MariaDB needed; about 4 minutes on 16 cores
```

Development checks: `requirements-dev.txt` (above) installs pytest and pytest-xdist for the tests, ruff (the linter, configured in `pyproject.toml`,
lint only, no formatter), mypy and pre-commit. Run `pre-commit install` once per clone, when every open branch is lint-clean;
the hooks then run ruff, hadolint (needs Docker) and file hygiene checks on each commit. `tests/infra/test_lint.py` is
part of the suite: it fails on any ruff finding, on a ruff version that differs from the pinned one and on any
suppression (`noqa`, `type: ignore`) that is not a listed decision. `python -m mypy` (no arguments) type-checks the
packages listed in `[tool.mypy] files` of `pyproject.toml`; `tests/infra/test_types.py` fails on any finding, on a
mypy version that differs from the pinned one and on a configuration switch that turns checks off.

The API applies migrations and seeds the admin account on start. Migration commands:
`python -m app.backend.cli.migrations_manager {migrate,revision,current,history,downgrade,seed}`.

## Documentation

This page is for backend developers. The web team starts with [WEB_START.md](WEB_START.md).

| File | Contents | For |
| --- | --- | --- |
| [WEB_START.md](WEB_START.md) | What the web team reads, in order; the contract URLs, the web kit | web |
| [WEB_TOOLING.md](WEB_TOOLING.md) | Typed client from the contract (openapi-typescript, openapi-fetch), typed translations, dev server proxy, the web kit starters | web |
| [API.md](API.md) | Client behaviour the OpenAPI document cannot express: errors, retries, authorization in the UI, events, moves, uploads during moves, files | web |
| [UPLOADS.md](UPLOADS.md) | Resumable upload protocol | web |
| [WEB_DEV_AND_RELEASE.md](WEB_DEV_AND_RELEASE.md) | The backend on a web developer's machine; publishing a release with the web client | web |
| [CHANGELOG.md](CHANGELOG.md) | API and database changes per release, each with its `Client:` line (history: `docs/history/`) | both |
| [DEPLOYMENT.md](DEPLOYMENT.md) | Production topology, Docker Compose, nginx, systemd, health, maintenance tools | operators |
| [RELEASE.md](RELEASE.md) | Build, move, deploy, verify and roll back a release (`deploy/release.sh`) | operators |
| [BACKUPS.md](BACKUPS.md) | Database backups, restore and undo | operators |
| [PKI.md](PKI.md) | Client certificate authority, issuing and revoking certificates, CRL | operators |
| [ENV.md](ENV.md) | Settings and environment variables | operators |

The OpenAPI document of each API version is committed in `api-contract/v1/openapi.json` and served at
`/api/v1/openapi.json` (viewers at `/api/v1/docs` and `/api/v1/redoc`); `python -m app.backend.cli.api_contract`
rewrites the committed file after an intended change.
