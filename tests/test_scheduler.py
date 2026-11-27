import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from ivp_indexer.db import lock
from ivp_indexer.scheduler import Schedule, Scheduler
from ivp_indexer.worker import Worker

UTC = timezone.utc
START = datetime(2026, 11, 20, 23, 59, tzinfo=UTC)  # 02:59 Moscow


def test_timezone_and_next_time():
    assert Schedule("0 3 * * *", "Europe/Moscow").next_after(START) == START + timedelta(minutes=1)
    assert Schedule("0 3 * * *", "Asia/Krasnoyarsk").next_after(START).hour == 20


def test_exact_boundary_does_not_repeat():
    instant = START + timedelta(minutes=1)
    assert Schedule("0 3 * * *", "Europe/Moscow").next_after(instant) == instant + timedelta(days=1)


def test_weekdays_and_dst():
    assert Schedule("0 3 * * mon", "Europe/Moscow").next_after(START).weekday() == 0
    spring = datetime(2026, 3, 28, 23, tzinfo=UTC)
    result = Schedule("0 4 * * *", "Europe/Berlin").next_after(spring)
    assert result == datetime(2026, 3, 29, 2, tzinfo=UTC)


@pytest.mark.parametrize("cron,tz", [("invalid", "UTC"), ("0 25 * * *", "UTC"), ("* * * * *", "No/Such")])
def test_invalid_schedule_rejected(settings, cron, tz):
    with pytest.raises((ValueError, KeyError)):
        settings.__class__(_env_file=None, api_key="x", sync_cron=cron, sync_timezone=tz)


def tick(db, jobs, settings, when):
    scheduler = Scheduler(db, jobs, settings)
    with db.connect(autocommit=True) as c:
        scheduler.tick(c, when)
    return scheduler


@pytest.mark.postgres
def test_automatic_enqueue_and_restart(db, jobs, settings):
    tick(db, jobs, settings, START)
    assert jobs.history() == []
    tick(db, jobs, settings, START + timedelta(minutes=1))
    first = jobs.history()[0]
    assert first["trigger"] == "cron" and first["outcome"] == "queued"
    # A fresh Scheduler object models an API/container restart.
    scheduler = tick(db, jobs, settings, START + timedelta(minutes=2))
    assert len(jobs.history()) == 1
    assert scheduler.status()["next_run_at"] == START + timedelta(days=1, minutes=1)


@pytest.mark.postgres
def test_missed_fires_coalesce_and_are_not_lost(db, jobs, settings):
    tick(db, jobs, settings, START)
    scheduler = tick(db, jobs, settings, START + timedelta(days=12, hours=1))
    history = jobs.history()
    assert len(history) == 1 and history[0]["scheduled_at"] == START + timedelta(minutes=1)
    assert scheduler.status()["next_run_at"] > START + timedelta(days=12, hours=1)
    tick(db, jobs, settings, START + timedelta(days=12, hours=1, minutes=1))
    assert len(jobs.history()) == 1


@pytest.mark.postgres
def test_misfire_grace_skips_with_history(db, jobs, settings):
    settings = settings.model_copy(update={"scheduler_misfire_grace_seconds": 60})
    tick(db, jobs, settings, START)
    tick(db, jobs, settings, START + timedelta(hours=2))
    assert jobs.history()[0]["outcome"] == "skipped_misfire"


@pytest.mark.postgres
def test_busy_cron_and_manual_share_one_job(db, jobs, settings):
    tick(db, jobs, settings, START)
    manual = jobs.enqueue()
    tick(db, jobs, settings, START + timedelta(minutes=1))
    history = jobs.history()
    assert len(history) == 2 and {str(r["job_id"]) for r in history} == {manual["job_id"]}
    assert history[0]["outcome"] == "skipped_busy"


@pytest.mark.postgres
def test_disabled_scheduler_allows_manual_and_startup(db, jobs, settings):
    disabled = settings.model_copy(update={"enable_scheduler": False})
    tick(db, jobs, disabled, START)
    scheduler = tick(db, jobs, disabled, START + timedelta(days=2))
    assert jobs.history() == [] and scheduler.status()["next_run_at"] is None
    assert jobs.enqueue()["created"]


@pytest.mark.postgres
def test_startup_deduplication_across_api_workers(db, jobs, settings):
    settings = settings.model_copy(update={"sync_on_startup": True})
    tick(db, jobs, settings, START)
    with db.transaction() as c:
        c.execute("UPDATE ivp_indexer_jobs SET status='completed'")
    tick(db, jobs, settings, START)
    assert len(jobs.history()) == 1
    new_container = settings.model_copy(update={"sync_startup_id": "next-container"})
    tick(db, jobs, new_container, START)
    assert len(jobs.history()) == 2


@pytest.mark.postgres
def test_schedule_config_change(db, jobs, settings):
    tick(db, jobs, settings, START)
    changed = settings.model_copy(update={"sync_cron": "0 5 * * *"})
    scheduler = tick(db, jobs, changed, START)
    assert scheduler.status()["next_run_at"] == START + timedelta(hours=2, minutes=1)


@pytest.mark.postgres
def test_concurrent_manual_and_automatic_requests(jobs):
    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(lambda i: jobs.enqueue("manual" if i % 2 else "cron"), range(24)))
    assert len({r["job_id"] for r in results}) == 1
    assert sum(r["created"] for r in results) == 1
    assert len(jobs.history()) == 24


@pytest.mark.postgres
def test_only_one_scheduler_and_worker_lock(db, jobs):
    for role in ("scheduler", "worker"):
        key = "ivp-indexer:" + role + ":" + jobs.collection
        with db.connect(autocommit=True) as a:
            assert lock(a, key, session=True)
            with db.connect(autocommit=True) as b:
                assert not lock(b, key, session=True)
        with db.connect(autocommit=True) as b:
            assert lock(b, key, session=True)  # released on connection/process exit


@pytest.mark.postgres
def test_resume_running_job_after_worker_crash(db, jobs, settings):
    queued = jobs.enqueue()
    worker = Worker(db, jobs, settings)
    with db.connect(autocommit=True) as c:
        assert lock(c, "ivp-indexer:worker:" + jobs.collection, session=True)
        first = worker.claim(c)
    with db.connect(autocommit=True) as c:
        assert lock(c, "ivp-indexer:worker:" + jobs.collection, session=True)
        recovered = worker.claim(c)
    assert str(recovered["id"]) == queued["job_id"]
    assert recovered["attempts"] == first["attempts"] + 1


@pytest.mark.postgres
def test_migration_is_repeatable(db):
    db.migrate()
    db.migrate()


@pytest.mark.postgres
def test_scheduler_threads_elect_leader_and_fail_over(db, jobs, settings):
    settings = settings.model_copy(update={"scheduler_poll_seconds": 0.05})
    schedulers = [Scheduler(db, jobs, settings), Scheduler(db, jobs, settings)]
    entered = [threading.Event(), threading.Event()]
    for index, scheduler in enumerate(schedulers):
        original = scheduler.tick

        def record(conn, now=None, index=index, original=original):
            original(conn, now)
            entered[index].set()

        scheduler.tick = record
        scheduler.start()
    try:
        for _ in range(100):
            if any(event.is_set() for event in entered):
                break
            threading.Event().wait(0.05)
        assert sum(event.is_set() for event in entered) == 1
        leader = 0 if entered[0].is_set() else 1
        schedulers[leader].close()
        assert entered[1 - leader].wait(5)
    finally:
        for scheduler in schedulers:
            scheduler.close()
