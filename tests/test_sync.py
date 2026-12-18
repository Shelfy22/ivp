import shutil
from datetime import timedelta
from uuid import UUID

import pytest

from ivp_indexer.repository import utcnow
from ivp_indexer.sftp import RemoteFile
from ivp_indexer.sync import Sync, digest_json, metadata_for
from ivp_indexer.worker import Worker


class FakeQdrant:
    def __init__(self):
        self.versions = {}
        self.fail = False

    def close(self):
        pass

    def validate(self):
        pass

    def upload(self, key, version, chunks, vectors, metadata, start):
        if self.fail:
            raise RuntimeError("simulated qdrant failure")
        data = self.versions.setdefault((key, version), {"active": False, "count": 0})
        data["count"] = start + len(chunks)
        data["metadata"] = dict(metadata)

    def verify(self, key, version, count):
        assert self.versions[key, version]["count"] == count

    def activate(self, key, version):
        for (k, v), value in self.versions.items():
            if k == key:
                value["active"] = v == version

    def set_metadata(self, key, version, meta):
        self.versions[key, version]["metadata"] = meta

    def delete_version(self, key, version):
        self.versions.pop((key, version), None)


@pytest.fixture
def pipeline(db, jobs, settings, tmp_path):
    source = tmp_path / "source.txt"
    source.write_text("Содержимое тестового документа. " * 300, encoding="utf-8")
    file = RemoteFile("source.txt", "/OneTeam_docs/source.txt", source.stat().st_size, utcnow())
    with db.transaction() as c:
        c.execute(
            "INSERT INTO ivp_rag_allowlist(file_name,source_description) VALUES('source.txt','Описание')"
        )
    sync = Sync(db, jobs, settings)
    sync.qdrant.close()
    sync.qdrant = FakeQdrant()
    sync.sftp.listing = lambda: [file]
    sync.sftp.download = lambda remote, target: shutil.copyfile(source, target) and source.stat().st_size
    sync.embeddings.embed = lambda texts: [[0.1] * 1024 for _ in texts]
    yield sync, file, source
    sync.close()


def run_job(sync, jobs, options=None):
    queued = jobs.enqueue(options=options)
    job = jobs.get(UUID(queued["job_id"]))
    report = sync.run(job)
    with jobs.db.transaction() as c:
        c.execute("UPDATE ivp_indexer_jobs SET status='completed' WHERE id=%s", (job["id"],))
    return report


@pytest.mark.postgres
def test_full_sync_unchanged_and_cleanup(pipeline, jobs):
    sync, file, _ = pipeline
    first = run_job(sync, jobs)
    assert first["new"] == 1 and first["chunks_created"] > 0
    assert list(sync.settings.temp_dir.iterdir()) == []
    sync.sftp.download = lambda *_: pytest.fail("unchanged file was downloaded")
    second = run_job(sync, jobs)
    assert second["unchanged"] == 1 and second["chunks_created"] == 0
    assert len(sync.qdrant.versions) == 1


@pytest.mark.postgres
def test_changed_timestamp_same_hash_no_embeddings(pipeline, jobs):
    sync, file, _ = pipeline
    run_job(sync, jobs)
    version = sync.files.get(file.key)["active_version"]
    file.modified += timedelta(seconds=20)
    sync.embeddings.embed = lambda *_: pytest.fail("same contents were embedded again")
    report = run_job(sync, jobs)
    assert report["unchanged"] == 1
    assert sync.files.get(file.key)["active_version"] == version


@pytest.mark.postgres
def test_source_metadata_change_refreshes_without_embedding(pipeline, jobs, db):
    sync, file, _ = pipeline
    run_job(sync, jobs)
    with db.transaction() as c:
        c.execute("UPDATE ivp_rag_allowlist SET source_description='Новое описание'")
    sync.embeddings.embed = lambda *_: pytest.fail("metadata-only change triggered embeddings")
    run_job(sync, jobs)
    state = sync.files.get(file.key)
    assert (
        sync.qdrant.versions[file.key, state["active_version"]]["metadata"]["source_description"]
        == "Новое описание"
    )


@pytest.mark.postgres
@pytest.mark.parametrize("failure", ["download", "parse", "ollama", "qdrant"])
def test_failed_update_preserves_old_version(pipeline, jobs, monkeypatch, failure):
    sync, file, source = pipeline
    run_job(sync, jobs)
    before = sync.files.get(file.key)
    source.write_text("Другая новая версия. " * 1000, encoding="utf-8")
    file.size = source.stat().st_size
    file.modified += timedelta(minutes=1)

    def fail(*_):
        raise RuntimeError("simulated failure")

    if failure == "download":
        sync.sftp.download = fail
    elif failure == "parse":
        monkeypatch.setattr("ivp_indexer.sync.parse", fail)
    elif failure == "ollama":
        sync.embeddings.embed = fail
    else:
        sync.qdrant.fail = True
    report = run_job(sync, jobs)
    after = sync.files.get(file.key)
    assert report["errors"] == 1
    assert after["active_version"] == before["active_version"]
    assert after["content_sha256"] == before["content_sha256"]
    assert sync.qdrant.versions[file.key, before["active_version"]]["active"]
    assert list(sync.settings.temp_dir.iterdir()) == []


@pytest.mark.postgres
def test_retry_after_crash_in_activation(pipeline, jobs, monkeypatch):
    sync, file, source = pipeline
    run_job(sync, jobs)
    before = sync.files.get(file.key)
    source.write_text("Новые данные. " * 500, encoding="utf-8")
    file.size = source.stat().st_size
    commit = sync.files.commit
    monkeypatch.setattr(sync.files, "commit", lambda *_: (_ for _ in ()).throw(RuntimeError("crash")))
    report = run_job(sync, jobs)
    assert report["errors"] == 1
    pending = sync.files.get(file.key)
    assert pending["pending_stage"] == "verified"
    assert pending["active_version"] == before["active_version"]
    monkeypatch.setattr(sync.files, "commit", commit)
    sync.recover()
    after = sync.files.get(file.key)
    assert after["pending_version"] is None
    assert after["active_version"] == pending["pending_version"]
    assert sum(v["active"] for v in sync.qdrant.versions.values()) == 1


@pytest.mark.postgres
def test_failed_document_succeeds_on_next_sync_without_duplicates(pipeline, jobs):
    sync, file, source = pipeline
    run_job(sync, jobs)
    source.write_text("Обновлённый документ. " * 1000, encoding="utf-8")
    file.size = source.stat().st_size
    sync.qdrant.fail = True
    assert run_job(sync, jobs)["errors"] == 1
    sync.qdrant.fail = False
    result = run_job(sync, jobs)
    assert result["errors"] == 0 and result["updated"] == 1
    assert sum(v["active"] for v in sync.qdrant.versions.values()) == 1


@pytest.mark.postgres
def test_dry_run_changes_no_document_or_qdrant_state(pipeline, jobs):
    sync, file, _ = pipeline
    sync.sftp.download = lambda *_: pytest.fail("dry-run downloaded a file")
    report = run_job(sync, jobs, {"dry_run": True})
    assert report["new"] == 1 and sync.files.get(file.key) is None
    assert sync.qdrant.versions == {}


@pytest.mark.postgres
def test_missing_does_not_delete_manual_or_ivp_documents(pipeline, db, jobs):
    sync, file, _ = pipeline
    run_job(sync, jobs)
    with db.transaction() as c:
        c.execute(
            "INSERT INTO ivp_rag_state(source_key,source_type,file_name) "
            "VALUES('ivp_article:manual.md','ivp_article','manual.md'),"
            "('oneteam:video.docx','oneteam_file','video.docx')"
        )
    sync.sftp.listing = lambda: []
    report = run_job(sync, jobs)
    assert report["missing"] == 1
    assert sync.files.get(file.key)["status"] == "MISSING"
    assert len(sync.qdrant.versions) == 1
    with db.transaction() as c:
        assert c.execute("SELECT count(*) AS n FROM ivp_rag_state").fetchone()["n"] == 3


@pytest.mark.postgres
def test_sftp_failure_never_marks_missing(pipeline, jobs):
    sync, file, _ = pipeline
    run_job(sync, jobs)
    sync.sftp.listing = lambda: (_ for _ in ()).throw(ConnectionError())
    with pytest.raises(ConnectionError):
        run_job(sync, jobs)
    assert sync.files.get(file.key)["status"] == "UNCHANGED"


def test_payload_preserves_existing_metadata(settings):
    file = RemoteFile("a.xlsx", "/a.xlsx", 1, utcnow())
    metadata = metadata_for(
        file,
        {"source_description": "Описание", "download_url": "https://example.test/a"},
        {"yandex_path": "disk:/old", "ivp_id": "123"},
    )
    assert metadata["document_title"] == "Описание"
    assert metadata["yandex_path"] == "disk:/old" and metadata["ivp_id"] == "123"
    assert digest_json(metadata) == digest_json(dict(reversed(list(metadata.items()))))
    previous = metadata_for(
        file, None, {"download_url": "https://example.test/legacy", "source_description": "Старое описание"}
    )
    assert previous["download_url"] == "https://example.test/legacy"
    assert previous["source_description"] == "Старое описание"


@pytest.mark.postgres
def test_worker_completes_queue_and_prevents_second_executor(db, jobs, settings, monkeypatch):
    queued = jobs.enqueue()

    class FakeSync:
        def __init__(self, *args):
            pass

        def run(self, job):
            assert not Worker(db, jobs, settings).once()
            return {"errors": 0}

        def close(self):
            pass

    monkeypatch.setattr("ivp_indexer.worker.Sync", FakeSync)
    assert Worker(db, jobs, settings).once()
    assert jobs.get(UUID(queued["job_id"]))["status"] == "completed"


@pytest.mark.postgres
def test_articles_use_same_sync_and_are_not_marked_missing(pipeline, jobs, monkeypatch):
    sync, _, _ = pipeline
    sync.settings = sync.settings.model_copy(update={"enable_ivp_articles": True})
    article = {"id": 1037, "name": "Статья", "desc": "Текст статьи", "TypeDocName": "Справка"}
    monkeypatch.setattr("ivp_indexer.articles.Articles.listing", lambda _: iter([article]))
    monkeypatch.setattr("ivp_indexer.articles.Articles.detail", lambda _, item: item)
    report = run_job(sync, jobs)
    assert report["articles"]["new"] == 1
    key = "ivp_article:ivp_1037.md"
    old_version = sync.files.get(key)["active_version"]
    report = run_job(sync, jobs)
    assert report["missing"] == 0 and report["articles"]["unchanged"] == 1
    assert sync.files.get(key)["status"] == "UNCHANGED"
    article["desc"] = "Изменённая статья"
    report = run_job(sync, jobs)
    assert report["articles"]["updated"] == 1
    assert sync.files.get(key)["active_version"] != old_version
    sync.sftp.listing = lambda: []
    run_job(sync, jobs)
    assert sync.files.get(key)["status"] == "UNCHANGED"


@pytest.mark.postgres
def test_article_path_change_updates_active_version_with_real_database(pipeline, jobs, monkeypatch):
    sync, _, _ = pipeline
    sync.settings = sync.settings.model_copy(update={"enable_ivp_articles": True})
    article = {"id": 88, "name": "Тема", "desc": "Текст", "_ivp_query_classes": ["4010"]}
    monkeypatch.setattr("ivp_indexer.articles.Articles.listing", lambda _: iter([article]))
    monkeypatch.setattr("ivp_indexer.articles.Articles.detail", lambda _, item: item)
    assert run_job(sync, jobs)["articles"]["new"] == 1
    key = "ivp_article:ivp_88.md"
    first = sync.files.get(key)["active_version"]
    assert sync.qdrant.versions[key, first]["metadata"]["article_section"] == "Часто задаваемые вопросы"
    article["_ivp_query_classes"] = ["4020", "402010"]
    assert run_job(sync, jobs)["articles"]["updated"] == 1
    second = sync.files.get(key)["active_version"]
    assert first != second
    assert not sync.qdrant.versions[key, first]["active"]
    assert sync.qdrant.versions[key, second]["active"]
    assert (
        sync.qdrant.versions[key, second]["metadata"]["article_section"]
        == "База знаний - Управление каталогом"
    )
    assert run_job(sync, jobs)["articles"]["unchanged"] == 1


@pytest.mark.postgres
def test_link_change_updates_real_database_and_active_qdrant_version(pipeline, jobs, monkeypatch):
    sync, _, _ = pipeline
    sync.settings = sync.settings.model_copy(update={"enable_ivp_articles": True})
    article = {
        "id": 4344,
        "name": "Тема",
        "desc": '<p><a href="https://files.test/v1">Шаблон</a></p>',
        "_ivp_query_classes": ["4010"],
    }
    monkeypatch.setattr("ivp_indexer.articles.Articles.listing", lambda _: iter([article]))
    monkeypatch.setattr("ivp_indexer.articles.Articles.detail", lambda _, item: item)
    assert run_job(sync, jobs)["articles"]["new"] == 1
    key = "ivp_article:ivp_4344.md"
    first = sync.files.get(key)["active_version"]
    assert sync.qdrant.versions[key, first]["metadata"]["article_links"][0]["url"] == "https://files.test/v1"
    assert run_job(sync, jobs)["articles"]["unchanged"] == 1
    article["desc"] = article["desc"].replace("/v1", "/v2")
    assert run_job(sync, jobs)["articles"]["updated"] == 1
    second = sync.files.get(key)["active_version"]
    assert not sync.qdrant.versions[key, first]["active"]
    assert sync.qdrant.versions[key, second]["active"]
    assert sync.qdrant.versions[key, second]["metadata"]["article_links"][0]["url"] == "https://files.test/v2"
