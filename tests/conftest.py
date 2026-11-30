import os
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from ivp_indexer.config import Settings
from ivp_indexer.db import Database
from ivp_indexer.jobs import Jobs


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        api_key="test-key",
        temp_dir=tmp_path / "work",
        sync_cron="0 3 * * *",
        sync_startup_id="test-container",
        document_max_attempts=1,
        http_retries=1,
        enable_ivp_articles=False,
    )


@pytest.fixture
def db(settings):
    url = os.environ.get("IVP_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set IVP_TEST_DATABASE_URL to run PostgreSQL integration tests")
    schema = "ivp_test_" + uuid4().hex
    with psycopg.connect(url, autocommit=True) as c:
        c.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))

    class IsolatedDatabase(Database):
        def connect(self, *, autocommit=False):
            conn = super().connect(autocommit=autocommit)
            conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            if not autocommit:
                conn.commit()
            return conn

    isolated = IsolatedDatabase(settings.model_copy(update={"database_url": settings.api_key.__class__(url)}))
    isolated.migrate()
    yield isolated
    with psycopg.connect(url, autocommit=True) as c:
        c.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture
def jobs(db, settings):
    return Jobs(db, settings.qdrant_collection)
