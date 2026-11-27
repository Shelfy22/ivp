from contextlib import contextmanager
from importlib.resources import files

import psycopg
from psycopg.rows import dict_row


class Database:
    def __init__(self, settings):
        self.settings = settings

    def connect(self, *, autocommit=False):
        s = self.settings
        kwargs = {
            "connect_timeout": 10,
            "row_factory": dict_row,
            "autocommit": autocommit,
            "options": "-c timezone=UTC -c statement_timeout=30000",
        }
        if s.database_url:
            return psycopg.connect(s.database_url.get_secret_value(), **kwargs)
        return psycopg.connect(
            host=s.postgres_host,
            port=s.postgres_port,
            dbname=s.postgres_db,
            user=s.postgres_user,
            password=s.postgres_password.get_secret_value(),
            **kwargs,
        )

    @contextmanager
    def transaction(self):
        with self.connect() as conn:
            yield conn

    def migrate(self):
        with self.transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('ivp-indexer:migrations',0))")
            conn.execute(files("ivp_indexer").joinpath("migrations/001_initial.sql").read_text("utf-8"))


def lock(conn, name, *, session=False):
    function = "pg_try_advisory_lock" if session else "pg_try_advisory_xact_lock"
    return conn.execute(f"SELECT {function}(hashtextextended(%s,0)) AS acquired", (name,)).fetchone()[
        "acquired"
    ]
