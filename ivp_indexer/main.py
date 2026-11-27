import hmac
from contextlib import asynccontextmanager
from uuid import UUID

import httpx
from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Response
from pydantic import BaseModel, Field

from .config import Settings
from .db import Database
from .jobs import Jobs
from .repository import Files
from .scheduler import Scheduler
from .sftp import SFTP, exclusion
from .vectors import Qdrant


class SyncRequest(BaseModel):
    force: bool = False
    dry_run: bool = False


class ReindexRequest(BaseModel):
    file_name: str | None = Field(None, min_length=1)
    source_key: str | None = Field(None, min_length=1)


def create_app(settings=None, database=None, *, run_scheduler=True):
    settings = settings or Settings()
    db = database or Database(settings)
    jobs = Jobs(db, settings.qdrant_collection)
    scheduler = Scheduler(db, jobs, settings)
    files = Files(db, settings.qdrant_collection)

    @asynccontextmanager
    async def lifespan(app):
        db.migrate()
        if run_scheduler:
            scheduler.start()
        yield
        scheduler.close()

    app = FastAPI(title="ivp-indexer", version="1.0.0", lifespan=lifespan)

    def auth(x_api_key: str = Header(default="")):
        if not hmac.compare_digest(x_api_key.encode(), settings.api_key.get_secret_value().encode()):
            raise HTTPException(401, "Invalid API key")

    secured = [Depends(auth)]

    @app.get("/health/live")
    def live():
        return {"status": "ok"}

    @app.get("/health/ready", dependencies=secured)
    def ready(response: Response):
        checks = {}
        operations = {
            "postgres": lambda: jobs.history(1),
            "sftp": lambda: SFTP(settings).test(),
            "ollama": lambda: httpx.get(
                settings.ollama_url.rstrip("/") + "/api/tags", timeout=10
            ).raise_for_status(),
        }
        qdrant = Qdrant(settings)
        operations["qdrant"] = qdrant.validate
        try:
            for name, operation in operations.items():
                try:
                    operation()
                    checks[name] = "ok"
                except Exception as exc:
                    checks[name] = type(exc).__name__
        finally:
            qdrant.close()
        response.status_code = 200 if all(v == "ok" for v in checks.values()) else 503
        return checks

    @app.post("/v1/sync", status_code=202, dependencies=secured)
    def start(body: SyncRequest = Body(default_factory=SyncRequest)):
        return jobs.enqueue(options=body.model_dump())

    @app.get("/v1/scheduler/status", dependencies=secured)
    def scheduler_status():
        return scheduler.status()

    @app.get("/v1/sync/history", dependencies=secured)
    def history(limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0)):
        return jobs.history(limit, offset)

    def get_job(job_id):
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        return job

    @app.get("/v1/sync/{job_id}", dependencies=secured)
    def status(job_id: UUID):
        job = get_job(job_id)
        return {"job_id": job["id"], **{k: v for k, v in job.items() if k not in {"id", "options"}}}

    @app.get("/v1/sync/{job_id}/report", dependencies=secured)
    def report(job_id: UUID, limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0)):
        job = get_job(job_id)
        with db.transaction() as conn:
            rows = conn.execute(
                "SELECT result FROM ivp_indexer_job_files WHERE job_id=%s "
                "ORDER BY source_key LIMIT %s OFFSET %s",
                (job_id, limit, offset),
            ).fetchall()
        return {
            "job_id": job_id,
            "status": job["status"],
            "summary": job["report"],
            "files": [r["result"] for r in rows],
            "limit": limit,
            "offset": offset,
        }

    @app.get("/v1/files", dependencies=secured)
    def list_files(
        status: str | None = None, limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0)
    ):
        return files.listing(status, limit, offset)

    @app.post("/v1/files/reindex", status_code=202, dependencies=secured)
    def reindex(body: ReindexRequest):
        if not body.source_key and not body.file_name:
            raise HTTPException(422, "Specify file_name or source_key")
        key = body.source_key or "oneteam:" + body.file_name.lower()
        if not key.startswith("oneteam:") or "/" in key or "\\" in key:
            raise HTTPException(422, "Only OneTeam SFTP sources are supported")
        return jobs.enqueue(options={"force": True, "source_key": key})

    @app.post("/v1/sftp/test", dependencies=secured)
    def sftp_test():
        try:
            return SFTP(settings).test()
        except Exception as exc:
            raise HTTPException(503, type(exc).__name__) from None

    @app.get("/v1/sftp/files", dependencies=secured)
    def sftp_files(limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0)):
        from dataclasses import asdict

        try:
            allowlist = files.allowlist()
            listing = SFTP(settings).listing()
            return [
                {**asdict(f), "excluded": exclusion(f, settings, allowlist.get(f.name.lower()))}
                for f in listing[offset : offset + limit]
            ]
        except Exception as exc:
            raise HTTPException(503, type(exc).__name__) from None

    return app
