"""Helpers of the api tests: the schema state /health and /health/ready read, a token keyring of a chosen age"""
from datetime import datetime
from pathlib import Path
from typing import Optional

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from app.backend.auth.tokens.keys import init_keyring
from app.backend.config import settings
from app.backend.migrations.support.compat import write_min_code_head


async def set_schema_state(engine: AsyncEngine, revision: str, min_code_head: Optional[str] = None) -> None:
    """The migration revision and the min code head the readiness check reads from the test database"""
    async with engine.begin() as conn:
        await conn.execute(sa.text("CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL)"))
        await conn.execute(sa.text("DELETE FROM alembic_version"))
        await conn.execute(sa.text("INSERT INTO alembic_version VALUES (:v)"), {"v": revision})
        await conn.run_sync(lambda sync: write_min_code_head(sync, min_code_head))


def use_keyring_created_at(monkeypatch: pytest.MonkeyPatch, directory: Path, created_at: datetime) -> Path:
    """A new token keyring in `directory` whose active key was created at `created_at`, which the settings point at
    for this test (the process cache follows at its next use); the session keyring of the other tests stays as is"""
    init_keyring(directory, created_at)
    monkeypatch.setattr(settings.security, "jwt_keys_dir", str(directory))
    return directory
