import logging
import os
import socket
import threading
from datetime import datetime, timedelta, timezone

import psutil
from apscheduler.triggers.cron import CronTrigger

from .db import lock

log = logging.getLogger(__name__)
UTC = timezone.utc


class Schedule:
    """Five-field CronTrigger syntax, weekdays 0=Monday (APScheduler 3)."""

    def __init__(self, cron, tz):
        self.trigger = CronTrigger.from_crontab(cron, timezone=tz)

    def next_after(self, value):
        result = self.trigger.get_next_fire_time(None, value + timedelta(microseconds=1))
        return result.astimezone(UTC) if result else None


class Scheduler:
    """One elected leader, durable cursor; tick only inserts into PostgreSQL queue."""

    def __init__(self, db, jobs, settings):
        self.db, self.jobs, self.settings = db, jobs, settings
        self.schedule = Schedule(settings.sync_cron, settings.sync_timezone)
        self.stop = threading.Event()
        self.thread = None
        self.startup_id = settings.sync_startup_id or (
            f"{socket.gethostname()}:{psutil.Process(1 if os.name != 'nt' else os.getpid()).create_time()}"
        )

    def tick(self, conn, now=None):
        s, collection = self.settings, self.jobs.collection
        now = now or conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
        with conn.transaction():
            row = conn.execute(
                "SELECT * FROM ivp_indexer_scheduler WHERE collection=%s FOR UPDATE", (collection,)
            ).fetchone()
            if row is None:
                row = conn.execute(
                    "INSERT INTO ivp_indexer_scheduler(collection,cron,timezone,enabled,next_run_at) "
                    "VALUES(%s,%s,%s,%s,%s) RETURNING *",
                    (
                        collection,
                        s.sync_cron,
                        s.sync_timezone,
                        s.enable_scheduler,
                        self.schedule.next_after(now),
                    ),
                ).fetchone()
            elif (row["cron"], row["timezone"]) != (s.sync_cron, s.sync_timezone):
                row["next_run_at"] = self.schedule.next_after(now)
            if s.sync_on_startup and row["startup_id"] != self.startup_id:
                self.jobs.enqueue("startup", conn=conn)
                conn.execute(
                    "UPDATE ivp_indexer_scheduler SET startup_id=%s WHERE collection=%s",
                    (self.startup_id, collection),
                )
            due = row["next_run_at"]
            if s.enable_scheduler and due is not None and due <= now:
                grace = s.scheduler_misfire_grace_seconds
                if grace is None or (now - due).total_seconds() <= grace:
                    result = self.jobs.enqueue("cron", scheduled_at=due, conn=conn)
                    if result["created"]:
                        conn.execute(
                            "UPDATE ivp_indexer_scheduler SET last_enqueued_at=%s WHERE collection=%s",
                            (now, collection),
                        )
                else:
                    conn.execute(
                        "INSERT INTO ivp_indexer_runs(collection,trigger,scheduled_at,outcome) "
                        "VALUES(%s,'cron',%s,'skipped_misfire')",
                        (collection, due),
                    )
                conn.execute(
                    "UPDATE ivp_indexer_scheduler SET previous_run_at=%s WHERE collection=%s",
                    (due, collection),
                )
                row["next_run_at"] = self.schedule.next_after(now)
            conn.execute(
                "UPDATE ivp_indexer_scheduler SET cron=%s,timezone=%s,enabled=%s,next_run_at=%s,"
                "leader_heartbeat_at=%s,updated_at=%s WHERE collection=%s",
                (s.sync_cron, s.sync_timezone, s.enable_scheduler, row["next_run_at"], now, now, collection),
            )

    def run(self):
        # Session lock stays on this dedicated connection. Other API workers only campaign.
        # On failure, close it before retrying; PostgreSQL releases leadership on disconnect.
        while not self.stop.is_set():
            try:
                with self.db.connect(autocommit=True) as conn:
                    if not lock(conn, "ivp-indexer:scheduler:" + self.jobs.collection, session=True):
                        self.stop.wait(self.settings.scheduler_poll_seconds)
                        continue
                    while not self.stop.is_set():
                        self.tick(conn)
                        self.stop.wait(self.settings.scheduler_poll_seconds)
            except Exception as exc:
                log.error("Scheduler unavailable (%s)", type(exc).__name__)
                self.stop.wait(self.settings.scheduler_poll_seconds)

    def start(self):
        self.thread = threading.Thread(target=self.run, name="ivp-scheduler", daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=35)

    def status(self):
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM ivp_indexer_scheduler WHERE collection=%s", (self.jobs.collection,)
            ).fetchone()
        if row is None:
            return {
                "enabled": self.settings.enable_scheduler,
                "leader_alive": False,
                "cron": self.settings.sync_cron,
                "timezone": self.settings.sync_timezone,
                "previous_run_at": None,
                "next_run_at": None,
            }
        heartbeat = row["leader_heartbeat_at"]
        row["leader_alive"] = bool(
            heartbeat
            and (datetime.now(UTC) - heartbeat).total_seconds()
            < max(30, self.settings.scheduler_poll_seconds * 3)
        )
        if not row["enabled"]:
            row["next_run_at"] = None
        return row
