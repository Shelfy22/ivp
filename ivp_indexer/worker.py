import logging
import signal
import threading

from psycopg.types.json import Jsonb

from .config import Settings
from .db import Database, lock
from .jobs import Jobs
from .sync import Sync

log = logging.getLogger(__name__)


class Worker:
    def __init__(self, db, jobs, settings):
        self.db, self.jobs, self.settings = db, jobs, settings
        self.stop = threading.Event()

    def claim(self, conn):
        # Only call while holding the collection's session advisory lock.
        # Never steal from a live holder merely because a parser paused its heartbeat.
        with conn.transaction():
            job = conn.execute(
                "SELECT * FROM ivp_indexer_jobs WHERE collection=%s "
                "AND status IN ('queued','running') ORDER BY created_at LIMIT 1 FOR UPDATE",
                (self.jobs.collection,),
            ).fetchone()
            if not job:
                return None
            if job["attempts"] >= self.settings.job_max_attempts:
                conn.execute(
                    "UPDATE ivp_indexer_jobs SET status='failed',error='RetryLimit',finished_at=NOW() "
                    "WHERE id=%s",
                    (job["id"],),
                )
                return None
            return conn.execute(
                "UPDATE ivp_indexer_jobs SET status='running',started_at=COALESCE(started_at,NOW()),"
                "heartbeat_at=NOW(),attempts=attempts+1 WHERE id=%s RETURNING *",
                (job["id"],),
            ).fetchone()

    def once(self):
        with self.db.connect(autocommit=True) as conn:
            if not lock(conn, "ivp-indexer:worker:" + self.jobs.collection, session=True):
                return False
            job = self.claim(conn)
            if not job:
                return False
            done, lost = threading.Event(), threading.Event()

            def heartbeat():
                while not done.wait(self.settings.heartbeat_seconds):
                    try:
                        conn.execute(
                            "UPDATE ivp_indexer_jobs SET heartbeat_at=NOW() WHERE id=%s", (job["id"],)
                        )
                    except Exception:
                        lost.set()
                        return

            def guard(check_database=False):
                if lost.is_set():
                    raise ConnectionError("Collection lock connection lost")
                if self.stop.is_set():
                    raise InterruptedError("Worker is stopping")
                if check_database:
                    # Fail before another side effect, without a query per parsed spreadsheet row.
                    try:
                        conn.execute("SELECT 1")
                    except Exception:
                        lost.set()
                        raise ConnectionError("Collection lock connection lost") from None

            thread = threading.Thread(target=heartbeat, daemon=True)
            thread.start()
            sync = Sync(self.db, self.jobs, self.settings, guard)
            try:
                report = sync.run(job)
                guard()
                conn.execute(
                    "UPDATE ivp_indexer_jobs SET status=%s,report=%s,finished_at=NOW(),error=NULL WHERE id=%s",
                    ("completed_with_errors" if report["errors"] else "completed", Jsonb(report), job["id"]),
                )
            except InterruptedError:
                # Retain running state: next lock holder resumes it after restart.
                pass
            except Exception as exc:
                if not lost.is_set():
                    # Retry job-wide dependency errors without requiring n8n or a manual request.
                    terminal = job["attempts"] >= self.settings.job_max_attempts
                    conn.execute(
                        "UPDATE ivp_indexer_jobs SET status=%s,error=%s,"
                        "finished_at=CASE WHEN %s THEN NOW() ELSE NULL END WHERE id=%s",
                        ("failed" if terminal else "queued", type(exc).__name__, terminal, job["id"]),
                    )
            finally:
                done.set()
                thread.join(timeout=35)
                sync.close()
        return True

    def run(self):
        while not self.stop.is_set():
            try:
                self.once()
            except Exception as exc:
                log.error("Worker unavailable (%s)", type(exc).__name__)
            self.stop.wait(self.settings.worker_poll_seconds)


def main():
    logging.basicConfig(level=logging.INFO)
    settings = Settings()
    db = Database(settings)
    db.migrate()
    worker = Worker(db, Jobs(db, settings.qdrant_collection), settings)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: worker.stop.set())
    worker.run()


if __name__ == "__main__":
    main()
