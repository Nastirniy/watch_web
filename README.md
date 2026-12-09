# watch_web

Backend of the Radio Monitoring System: a FastAPI service for posts, observations and their frequency bands,
media (uploads, on-demand thumbnails through imgproxy, video posters and storyboards), role-based access on a
scope tree and client-certificate (mTLS) login behind nginx.

## Stack

- Python 3.13, FastAPI, SQLAlchemy (async), Alembic; MySQL 8 / MariaDB 11 in production, SQLite in tests
- nginx (TLS, client certificates, media offload), imgproxy (thumbnails), ffmpeg (media worker)
- Docker Compose for the application containers; database, nginx and media storage stay on the host

## Development

```bash
python -m venv venv
venv/Scripts/pip install -r requirements-dev.txt    # Windows; venv/bin/pip elsewhere (includes requirements.txt)
venv/Scripts/python -m app.main                       # API with app/config.toml (development defaults)
venv/Scripts/python -m pytest -n auto                 # in-memory SQLite, no MySQL needed; about 4 minutes on 16 cores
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

| File | Contents |
| --- | --- |
| [API.md](API.md) | Client contract: errors (RFC 9457), localization keys, versioning |
| [WEB_TOOLING.md](WEB_TOOLING.md) | Web client tooling: openapi-typescript, typed translations |
| [UPLOADS.md](UPLOADS.md) | Resumable upload protocol |
| [ENV.md](ENV.md) | Settings and environment variables |
| [DEPLOYMENT.md](DEPLOYMENT.md) | Production topology, Docker Compose, nginx, systemd |
| [PKI.md](PKI.md) | Client certificate authority, issuing and revoking certificates, CRL |
| [CHANGELOG.md](CHANGELOG.md) | API and database changes |

The OpenAPI document of each API version is committed in `api-contract/v1/openapi.json` and served at
`/api/v1/openapi.json` (viewers at `/api/v1/docs` and `/api/v1/redoc`).
