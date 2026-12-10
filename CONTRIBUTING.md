# Contributing to TitanCode Backend

Thanks for helping out! This is a FastAPI + async SQLAlchemy + PostgreSQL API. The web app lives in [titancode_frontend](https://github.com/Josephjbassey/titancode_frontend).

## Local setup

Follow **Local Setup (without Docker)** in the [README](README.md), or use `docker-compose up -d --build`.

Run the tests before you push:

```bash
pytest -q
```

The tests use their own SQLite database and need no Postgres or Redis.

## Finding something to work on

Look for issues labelled `good first issue` or `help wanted`. Comment on the issue first so two people don't pick the same task. For bigger changes, open an issue to discuss it before you start.

## Branches

Create a branch from `main`:

- `feat/` new features
- `fix/` bug fixes
- `refactor/` changes that don't alter behaviour
- `docs/` documentation only
- `test/` tests only
- `chore/` tooling and housekeeping

Example: `fix/withdrawal-idempotency`. Never push directly to `main`.

## Commits

Use [Conventional Commits](https://www.conventionalcommits.org/), for example `feat: add pricing tiers endpoint` or `fix: reject expired OTP codes`. Keep each commit focused.

## Pull requests

1. `pytest -q` passes. Add or update tests for any behaviour you change.
2. Database changes need an Alembic migration (`alembic revision --autogenerate -m "message"`), and `alembic check` should be clean.
3. Never commit secrets, `.env` files or database files. Add new settings to `.env.example` with placeholder values only.
4. Keep PRs small and about one thing. Fill in the pull request template.
5. Please don't add always-on background work (polling loops, heartbeats, Celery workers) without discussing it first: the free-tier Redis quota is small.

## Code style

- Add type hints to new functions and use `from app.core.domain_enums import UserRole` instead of raw role strings in new code.
- Keep endpoints thin: put business logic in `app/services/`.
- Money is stored as `Numeric` and handled with `Decimal`, never `float`.
- Lint with `ruff check .` (`ruff check --fix .` for the safe fixes). The existing code has a backlog of lint and mypy findings, so please just don't add new ones.

## Reporting security problems

Please don't open a public issue for a security problem. Contact the maintainer privately through the email on their GitHub profile instead.
