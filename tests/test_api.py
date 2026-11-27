import pytest
from fastapi.testclient import TestClient

from ivp_indexer.main import create_app


@pytest.mark.postgres
def test_authenticated_async_manual_request_and_history(db, settings):
    app = create_app(settings, db, run_scheduler=False)
    with TestClient(app) as client:
        assert client.get("/health/live").status_code == 200
        assert client.post("/v1/sync").status_code == 401
        headers = {"X-API-Key": "test-key"}
        response = client.post("/v1/sync", headers=headers, json={"dry_run": True})
        assert response.status_code == 202
        job = response.json()
        assert job["status"] == "queued"
        again = client.post("/v1/sync", headers=headers).json()
        assert again["job_id"] == job["job_id"] and not again["created"]
        assert client.get("/v1/sync/" + job["job_id"], headers=headers).json()["status"] == "queued"
        assert len(client.get("/v1/sync/history", headers=headers).json()) == 2
        assert client.get("/v1/scheduler/status", headers=headers).status_code == 200
        assert client.get("/v1/files?limit=0", headers=headers).status_code == 422
