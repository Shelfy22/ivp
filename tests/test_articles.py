import json
from types import SimpleNamespace

import httpx
import pytest

from ivp_indexer.articles import Articles, extract_text, index_article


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
        assert client.detail(rows[0])["desc"] == "full"
        assert len(calls) == 5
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
