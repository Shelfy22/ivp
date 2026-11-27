from uuid import uuid4

from psycopg.types.json import Jsonb


class Jobs:
    def __init__(self, db, collection):
        self.db, self.collection = db, collection

    def enqueue(self, trigger="manual", options=None, scheduled_at=None, conn=None):
        if conn is None:
            with self.db.transaction() as tx:
                return self.enqueue(trigger, options, scheduled_at, tx)
        # Shared by manual, startup and cron requests, including multiple API workers.
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            ("ivp-indexer:enqueue:" + self.collection,),
        )
        job = conn.execute(
            "SELECT * FROM ivp_indexer_jobs WHERE collection=%s AND status IN ('queued','running')",
            (self.collection,),
        ).fetchone()
        created = job is None
        if created:
            job = conn.execute(
                "INSERT INTO ivp_indexer_jobs(id,collection,trigger,options,scheduled_at) "
                "VALUES(%s,%s,%s,%s,%s) RETURNING *",
                (uuid4(), self.collection, trigger, Jsonb(options or {}), scheduled_at),
            ).fetchone()
        conn.execute(
            "INSERT INTO ivp_indexer_runs(collection,trigger,scheduled_at,outcome,job_id) "
            "VALUES(%s,%s,%s,%s,%s)",
            (self.collection, trigger, scheduled_at, "queued" if created else "skipped_busy", job["id"]),
        )
        return {"job_id": str(job["id"]), "status": job["status"], "created": created}

    def get(self, job_id):
        with self.db.transaction() as conn:
            return conn.execute(
                "SELECT * FROM ivp_indexer_jobs WHERE id=%s AND collection=%s", (job_id, self.collection)
            ).fetchone()

    def history(self, limit=100, offset=0):
        with self.db.transaction() as conn:
            return conn.execute(
                "SELECT r.*,j.status AS job_status FROM ivp_indexer_runs r "
                "LEFT JOIN ivp_indexer_jobs j ON j.id=r.job_id WHERE r.collection=%s "
                "ORDER BY r.id DESC LIMIT %s OFFSET %s",
                (self.collection, limit, offset),
            ).fetchall()

    def file_result(self, job_id, key, result):
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO ivp_indexer_job_files(job_id,source_key,result) VALUES(%s,%s,%s) "
                "ON CONFLICT(job_id,source_key) DO UPDATE SET result=excluded.result",
                (job_id, key, Jsonb(result)),
            )
