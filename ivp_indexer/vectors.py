import math
import re
import time
from itertools import islice
from uuid import NAMESPACE_URL, uuid5

import httpx


def batches(items, size):
    iterator = iter(items)
    while batch := list(islice(iterator, size)):
        yield batch


class HTTP:
    def __init__(self, settings):
        self.settings = settings
        self.client = httpx.Client(timeout=settings.http_timeout)

    def close(self):
        self.client.close()

    def request(self, method, url, **kwargs):
        for attempt in range(self.settings.http_retries):
            try:
                response = self.client.request(method, url, **kwargs)
                response.raise_for_status()
                return response.json()
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                retry = not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code in {
                    408,
                    429,
                    500,
                    502,
                    503,
                    504,
                }
                if not retry or attempt + 1 == self.settings.http_retries:
                    raise
                time.sleep(min(2**attempt, 8))


class Embeddings(HTTP):
    def embed(self, texts):
        s = self.settings
        try:
            data = self.request(
                "POST",
                s.ollama_url.rstrip("/") + "/api/embed",
                json={"model": s.embedding_model, "input": texts, "truncate": False},
            )
        except httpx.HTTPStatusError as exc:
            if len(texts) > 1 and exc.response.status_code in {413, 429, 500, 503}:
                middle = len(texts) // 2
                return self.embed(texts[:middle]) + self.embed(texts[middle:])
            raise
        vectors = data.get("embeddings", [])
        if len(vectors) != len(texts) or any(
            len(v) != s.embedding_dimension
            or any(not isinstance(x, (float, int)) or not math.isfinite(x) for x in v)
            for v in vectors
        ):
            raise ValueError("Ollama returned invalid embeddings")
        return vectors


def source_filter(key, version=None):
    must = [{"key": "metadata.source_key", "match": {"value": key}}]
    if version is not None:
        must.append({"key": "metadata.document_version", "match": {"value": version}})
    return {"must": must}


class Qdrant(HTTP):
    def request(self, method, path, **kwargs):
        s = self.settings
        return super().request(
            method,
            s.qdrant_url.rstrip("/") + path,
            headers={"api-key": s.qdrant_api_key.get_secret_value()},
            **kwargs,
        )

    @property
    def base(self):
        from urllib.parse import quote

        return "/collections/" + quote(self.settings.qdrant_collection, safe="")

    def validate(self):
        root = self.request("GET", "/")
        version = re.match(r"^(\d+)\.(\d+)", root.get("version", ""))
        if version is None or tuple(map(int, version.groups())) < (1, 15):
            raise ValueError("Qdrant >=1.15 is required")
        info = self.request("GET", self.base)["result"]["config"]["params"]
        dense = info.get("vectors", {})
        if (
            dense.get("size") != self.settings.embedding_dimension
            or dense.get("distance", "").lower() != "cosine"
        ):
            raise ValueError("Expected unnamed Cosine dense vector with configured dimension")
        sparse = info.get("sparse_vectors", {}).get("bm25", {})
        if sparse.get("modifier", "").lower() != "idf":
            raise ValueError("Expected bm25 sparse vector with idf modifier")
        return {"version": root.get("version"), "collection": self.settings.qdrant_collection}

    def upload(self, key, version, chunk_batch, vectors, metadata, start):
        points = []
        for offset, (chunk, vector) in enumerate(zip(chunk_batch, vectors, strict=True)):
            index = start + offset
            points.append(
                {
                    "id": str(uuid5(NAMESPACE_URL, f"{key}:{version}:{index}")),
                    "vector": {"": vector, "bm25": {"text": chunk.text, "model": "qdrant/bm25"}},
                    "payload": {
                        "pageContent": chunk.text,
                        "metadata": {
                            **metadata,
                            **chunk.metadata,
                            "source_key": key,
                            "document_id": key,
                            "document_version": version,
                            "chunk_index": index,
                            "is_active": False,
                        },
                    },
                }
            )
        self.request("PUT", self.base + "/points?wait=true", json={"points": points})

    def verify(self, key, version, expected):
        # Inspect every point; count alone cannot detect absent sparse/dense vectors.
        total, offset = 0, None
        while True:
            body = {
                "filter": source_filter(key, version),
                "limit": 128,
                "with_payload": False,
                "with_vector": True,
            }
            if offset is not None:
                body["offset"] = offset
            result = self.request("POST", self.base + "/points/scroll", json=body)["result"]
            for point in result["points"]:
                vector = point.get("vector", {})
                if not isinstance(vector, dict) or "bm25" not in vector or "" not in vector:
                    raise ValueError("Qdrant point lacks dense or BM25 vector (check inference support)")
                if len(vector[""]) != self.settings.embedding_dimension:
                    raise ValueError("Qdrant dense dimension mismatch")
                sparse = vector["bm25"]
                if not isinstance(sparse, dict) or len(sparse.get("indices", [])) != len(
                    sparse.get("values", [])
                ):
                    raise ValueError("Qdrant sparse vector is invalid")
                total += 1
            offset = result.get("next_page_offset")
            if offset is None:
                break
        if expected <= 0 or total != expected:
            raise ValueError("Qdrant point count mismatch")

    def set_metadata(self, key, version, payload):
        self.request(
            "POST",
            self.base + "/points/payload?wait=true",
            json={"key": "metadata", "payload": payload, "filter": source_filter(key, version)},
        )

    def activate(self, key, version):
        self.set_metadata(key, version, {"is_active": True})
        old = source_filter(key)
        old["must_not"] = [{"key": "metadata.document_version", "match": {"value": version}}]
        self.request(
            "POST",
            self.base + "/points/payload?wait=true",
            json={"key": "metadata", "payload": {"is_active": False}, "filter": old},
        )

    def delete_version(self, key, version):
        if not key or not version:
            raise ValueError("A source key and exact version are required")
        self.request(
            "POST", self.base + "/points/delete?wait=true", json={"filter": source_filter(key, version)}
        )
