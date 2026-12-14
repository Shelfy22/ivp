import json
from types import SimpleNamespace

import httpx
import pytest

from ivp_indexer.articles import ARTICLE_SECTIONS, Articles, article_sections, extract_text, index_article


def mock_client(settings, handler):
    client = Articles(settings)
    client.client.close()
    client.client = httpx.Client(transport=httpx.MockTransport(handler))
    return client


def test_all_classes_pagination_dedup_and_detail(settings):
    settings = settings.model_copy(update={"ivp_class120": "4010,4020,402010", "ivp_page_size": 2})
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path.endswith("/1"):
            assert request.url.params["preview"] == "false"
            return httpx.Response(200, json={"data": {"id": 1, "desc": "full"}})
        category, page = request.url.params["class120"], request.url.params["page"]
        assert request.url.params["code"] == "28"
        rows = (
            {
                ("4010", "1"): [{"id": 1}, {"id": 2}],
                ("4010", "2"): [{"id": 3}],
                ("4020", "1"): [],
                ("402010", "1"): [{"id": 1}],
            }
        ).get((category, page), [])
        return httpx.Response(200, json={"data": {"rows": rows}})

    client = mock_client(settings, handler)
    try:
        rows = list(client.listing())
        assert [r["id"] for r in rows] == [1, 2, 3]
        assert rows[0]["_ivp_query_classes"] == ["4010", "402010"]
        assert client.detail(rows[0])["desc"] == "full"
        assert client.detail(rows[0])["_ivp_query_classes"] == ["4010", "402010"]
        assert len(calls) == 6
    finally:
        client.close()


def test_invalid_response_and_repeated_page_fail_closed(settings):
    settings = settings.model_copy(update={"ivp_class120": "4010", "ivp_page_size": 1})
    client = mock_client(settings, lambda r: httpx.Response(200, json={"data": {"rows": [{"id": 1}]}}))
    with pytest.raises(ValueError, match="same page"):
        list(client.listing())
    client.close()
    client = mock_client(settings, lambda r: httpx.Response(200, json={"error": "unavailable"}))
    with pytest.raises(ValueError, match="data.rows"):
        list(client.listing())
    client.close()


def test_html_extraction():
    assert (
        extract_text("<p>Текст &amp; смысл</p><script>ignore</script><p>Конец</p>")
        == "Текст & смысл\n\nКонец"
    )


@pytest.mark.parametrize("code,section", list(ARTICLE_SECTIONS.items()))
def test_class_mapping(code, section):
    assert article_sections([code]) == ([code], [section])


def test_parent_suppressed_only_when_specific_child_is_observed():
    codes, sections = article_sections(["4020", "402010", "402031", "4010", "402010"])
    assert codes == ["4010", "4020", "402010", "402031"]
    assert sections == [
        "Часто задаваемые вопросы",
        "База знаний - Управление каталогом",
        "База знаний - Заявка EDI",
    ]
    assert article_sections(["4020"])[1] == ["База знаний"]
    assert article_sections(["999"])[1] == []


def test_later_class_membership_is_retained_and_detail_cannot_replace_it(settings):
    settings = settings.model_copy(update={"ivp_class120": "4020,402010", "ivp_page_size": 30})

    def handler(request):
        if request.url.path.endswith("/7"):
            return httpx.Response(
                200, json={"data": {"id": 7, "desc": "full", "_ivp_query_classes": ["4010"]}}
            )
        return httpx.Response(200, json={"data": {"rows": [{"id": 7}]}})

    client = mock_client(settings, handler)
    try:
        rows = list(client.listing())
        assert len(rows) == 1
        assert client.detail(rows[0])["_ivp_query_classes"] == ["4020", "402010"]
    finally:
        client.close()


class MemoryFiles:
    def __init__(self):
        self.data = {}

    def get(self, key):
        return self.data.get(key)

    def ensure(self, file):
        self.data.setdefault(file.key, {})

    def pending(self, key, version, stage, data=None):
        self.data[key]["pending"] = (version, stage, data)


def test_article_new_unchanged_updated_dryrun_and_version_recovery(settings):
    files = MemoryFiles()
    points = {}

    class Qdrant:
        def upload(self, key, version, batch, vectors, meta, count):
            points.setdefault((key, version), []).extend([b.text for b in batch])
            assert meta["source_type"] == "ivp_article"

        def verify(self, key, version, count):
            assert len(points[key, version]) == count

    def finalize(key, version, data):
        files.data[key].update(
            indexed_at="yes",
            active_version=version,
            content_sha256=data["sha256"],
            metadata_sha256=data["metadata_sha256"],
        )

    sync = SimpleNamespace(
        settings=settings,
        files=files,
        qdrant=Qdrant(),
        embeddings=SimpleNamespace(embed=lambda texts: [[0.1] for _ in texts]),
        guard=lambda **kw: None,
        finalize=finalize,
    )
    record = {"id": 1037, "name": "Статья", "desc": "<p>Первый текст</p>", "TypeDocName": "Справка"}
    dry = index_article(sync, record, {"dry_run": True})
    assert dry["status"] == "NEW" and not files.data and not points
    first = index_article(sync, record, {})
    assert first["status"] == "NEW" and first["source_key"] == "ivp_article:ivp_1037.md"
    assert index_article(sync, record, {})["status"] == "UNCHANGED"
    updated = index_article(sync, {**record, "desc": "Другой текст"}, {})
    assert updated["status"] == "UPDATED" and len(points) == 2
    assert json.dumps(files.data, ensure_ascii=False).find("ivp_article:ivp_1037.md") >= 0


def test_chunk_metadata_section_and_category_change_triggers_update(settings):
    files = MemoryFiles()
    uploaded = []

    class Qdrant:
        def upload(self, key, version, batch, vectors, meta, start):
            uploaded.append(dict(meta))

        def verify(self, key, version, count):
            assert count > 0

    def finalize(key, version, data):
        files.data[key].update(
            indexed_at="yes",
            active_version=version,
            content_sha256=data["sha256"],
            metadata_sha256=data["metadata_sha256"],
        )

    sync = SimpleNamespace(
        settings=settings,
        files=files,
        qdrant=Qdrant(),
        embeddings=SimpleNamespace(embed=lambda texts: [[0.1] for _ in texts]),
        guard=lambda **kw: None,
        finalize=finalize,
    )
    article = {"id": 1, "name": "Тест", "desc": "Текст", "_ivp_query_classes": ["4020", "402010"]}
    assert index_article(sync, article, {})["status"] == "NEW"
    assert uploaded[-1]["article_section"] == "База знаний - Управление каталогом"
    assert uploaded[-1]["article_sections"] == ["База знаний - Управление каталогом"]
    assert uploaded[-1]["article_class_codes"] == ["4020", "402010"]
    assert index_article(sync, article, {})["status"] == "UNCHANGED"
    assert index_article(sync, {**article, "_ivp_query_classes": ["4010"]}, {})["status"] == "UPDATED"
    assert uploaded[-1]["article_section"] == "Часто задаваемые вопросы"


def test_failed_embedding_keeps_existing_state(settings):
    files = MemoryFiles()
    key = "ivp_article:ivp_1.md"
    files.data[key] = {"indexed_at": "yes", "active_version": "old", "content_sha256": "old"}

    def fail(_):
        raise RuntimeError("offline")

    sync = SimpleNamespace(
        settings=settings, files=files, guard=lambda **kw: None, embeddings=SimpleNamespace(embed=fail)
    )
    with pytest.raises(RuntimeError):
        index_article(sync, {"id": 1, "name": "Тест", "desc": "new"}, {})
    assert files.data[key]["active_version"] == "old"
    assert files.data[key]["pending"][1] == "staging"


@pytest.mark.parametrize("body", ["", "   ", "<p>&nbsp;</p>", None])
@pytest.mark.parametrize("dry_run", [True, False])
def test_empty_article_is_skipped_and_preserves_existing_version(settings, body, dry_run):
    files = MemoryFiles()
    key = "ivp_article:ivp_3994.md"
    files.data[key] = {"active_version": "old", "indexed_at": "yes"}
    sync = SimpleNamespace(settings=settings, files=files)
    result = index_article(sync, {"id": 3994, "desc": body}, {"dry_run": dry_run})
    assert result["status"] == "SKIPPED" and result["reason"] == "empty_article"
    assert files.data[key] == {"active_version": "old", "indexed_at": "yes"}


def test_missing_text_fields_are_an_error(settings):
    with pytest.raises(ValueError, match="no text fields"):
        index_article(SimpleNamespace(settings=settings), {"id": 3994}, {})


def test_empty_article_counted_once_without_retries(settings, monkeypatch):
    from ivp_indexer.sync import Sync

    calls = []
    records = []
    monkeypatch.setattr(Articles, "listing", lambda _: iter([{"id": 3994}]))
    monkeypatch.setattr(Articles, "detail", lambda _, item: calls.append(item) or {**item, "desc": ""})
    sync = SimpleNamespace(
        settings=settings,
        guard=lambda **kwargs: None,
        jobs=SimpleNamespace(file_result=lambda job, key, result: records.append(result)),
    )
    report = {"errors": 0, "chunks_created": 0}
    Sync.run_articles(sync, {"id": "job", "options": {"dry_run": True}}, report)
    assert report["errors"] == 0 and report["articles"]["skipped"] == 1
    assert len(calls) == 1 and records[0]["reason"] == "empty_article"
