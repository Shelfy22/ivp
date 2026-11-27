import json
from uuid import UUID

import httpx
import pytest

from ivp_indexer.parsers import Block
from ivp_indexer.vectors import Embeddings, Qdrant


def client_for(service, handler):
    service.client.close()
    service.client = httpx.Client(transport=httpx.MockTransport(handler))
    return service


def test_embedding_validation_and_resource_batch_split(settings):
    def handler(request):
        texts = json.loads(request.content)["input"]
        if len(texts) > 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"embeddings": [[0.1] * settings.embedding_dimension]})

    e = client_for(Embeddings(settings), handler)
    try:
        assert len(e.embed(["one", "two", "three"])) == 3
    finally:
        e.close()


def test_embedding_wrong_dimension_rejected(settings):
    e = client_for(Embeddings(settings), lambda r: httpx.Response(200, json={"embeddings": [[0.1]]}))
    with pytest.raises(ValueError):
        e.embed(["text"])
    e.close()


def test_qdrant_deterministic_ids_payload_and_bm25(settings):
    received = []
    q = client_for(
        Qdrant(settings),
        lambda r: (
            received.append(json.loads(r.content))
            or httpx.Response(200, json={"result": {"status": "completed"}})
        ),
    )
    for _ in range(2):
        q.upload(
            "oneteam:a.xlsx",
            "version",
            [Block("Текст", {"sheet_name": "Лист"})],
            [[0.1] * 1024],
            {"source_type": "oneteam_file"},
            0,
        )
    point = received[0]["points"][0]
    UUID(point["id"])
    assert point["id"] == received[1]["points"][0]["id"]
    assert point["vector"]["bm25"] == {"text": "Текст", "model": "qdrant/bm25"}
    assert point["payload"]["metadata"]["is_active"] is False
    q.close()


def test_qdrant_verify_paginates_beyond_5000(settings):
    calls = []

    def handler(request):
        body = json.loads(request.content)
        offset = body.get("offset", 0)
        calls.append(offset)
        end = min(offset + 128, 5001)
        return httpx.Response(
            200,
            json={
                "result": {
                    "points": [
                        {"vector": {"": [0.1] * 1024, "bm25": {"indices": [1], "values": [1]}}}
                        for _ in range(offset, end)
                    ],
                    "next_page_offset": end if end < 5001 else None,
                }
            },
        )

    q = client_for(Qdrant(settings), handler)
    q.verify("oneteam:a", "v", 5001)
    assert len(calls) == 40
    q.close()


def test_qdrant_activation_order_and_delete_scope(settings):
    received = []
    q = client_for(
        Qdrant(settings),
        lambda r: received.append(json.loads(r.content)) or httpx.Response(200, json={"result": {}}),
    )
    q.activate("oneteam:a", "new")
    assert received[0]["payload"]["is_active"] is True
    assert received[1]["payload"]["is_active"] is False
    q.delete_version("oneteam:a", "old")
    assert len(received[2]["filter"]["must"]) == 2
    with pytest.raises(ValueError):
        q.delete_version("oneteam:a", "")
    q.close()
