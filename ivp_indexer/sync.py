import hashlib
import json
import tempfile
import time
from pathlib import Path

from .chunking import chunks
from .parsers import parse
from .repository import Files, file_data, utcnow
from .sftp import SFTP, exclusion
from .vectors import Embeddings, Qdrant, batches


def digest_json(data):
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def checksum(path):
    sha, md5 = hashlib.sha256(), hashlib.md5(usedforsecurity=False)
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            sha.update(block)
            md5.update(block)
    return sha.hexdigest(), md5.hexdigest()


def decision(file, state, metadata_hash, force=False):
    if force:
        return "UPDATED", "force"
    if not state or not state.get("indexed_at"):
        return "NEW", "no_successful_index"
    if state["status"] == "ERROR":
        return "ERROR", "retry_error"
    if state["sftp_modified"] != file.modified or state["sftp_size"] != file.size:
        return "UPDATED", "remote_metadata"
    if state["metadata_sha256"] != metadata_hash:
        return "UPDATED", "source_metadata"
    return "UNCHANGED", "unchanged"


def metadata_for(file, allow, legacy):
    # Preserve metadata absent from SFTP (especially old Yandex URLs and IVP fields).
    allow = allow or {
        name: legacy.get(name) for name in ("source_description", "cabinet_path", "download_url")
    }
    meta = {
        name: legacy.get(name) or ""
        for name in (
            "yandex_path",
            "ivp_id",
            "ivp_date",
            "document_type_name",
            "source_url",
            "sheet_names",
            "excel_rows",
            "source_text_length",
        )
    }
    meta.update(
        source_type="oneteam_file",
        file_name=file.name,
        extension=Path(file.name).suffix.lower().lstrip("."),
        source_description=allow.get("source_description") or "",
        cabinet_path=allow.get("cabinet_path") or "",
        download_url=allow.get("download_url") or "",
        document_title=allow.get("source_description") or legacy.get("document_title") or "",
        document_type="OneTeam " + Path(file.name).suffix[1:].upper(),
    )
    return meta


class Sync:
    def __init__(self, db, jobs, settings, guard=lambda check_database=False: None):
        self.settings, self.jobs, self.guard = settings, jobs, guard
        self.files = Files(db, settings.qdrant_collection)
        self.sftp, self.embeddings, self.qdrant = SFTP(settings), Embeddings(settings), Qdrant(settings)

    def close(self):
        self.embeddings.close()
        self.qdrant.close()

    def finalize(self, key, version, data):
        # Idempotent recovery: activate NEW first, then hide OLD, then commit PostgreSQL.
        # There is a short duplicate window between the two Qdrant payload updates.
        self.guard(check_database=True)
        self.qdrant.activate(key, version)
        self.guard(check_database=True)
        self.files.commit(key, data, version)

    def recover(self):
        for state in self.files.pending_files():
            self.guard(check_database=True)
            if state["pending_stage"] == "verified":
                self.finalize(state["source_key"], state["pending_version"], state["pending_data"])
            else:
                self.qdrant.delete_version(state["source_key"], state["pending_version"])
                self.files.pending(state["source_key"], None, None)

    def process(self, file, state, meta, meta_hash, options):
        s = self.settings
        started = time.monotonic()
        status, reason = decision(file, state, meta_hash, options.get("force", False))
        result = {
            "file_name": file.name,
            "source_key": file.key,
            "status": status,
            "reason": reason,
            "size": file.size,
            "modified": file.modified.isoformat(),
            "chunks_created": 0,
            "downloaded_bytes": 0,
            "metadata_missing": not bool(meta["source_description"]),
            "download_seconds": 0,
            "parse_seconds": 0,
            "vector_seconds": 0,
        }
        if status == "UNCHANGED" or options.get("dry_run"):
            return result
        s.temp_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="ivp-", dir=s.temp_dir) as folder:
            path = Path(folder, file.name)
            tick = time.monotonic()
            result["downloaded_bytes"] = self.sftp.download(file, path)
            result["download_seconds"] = time.monotonic() - tick
            sha, _md5 = checksum(path)
            if (
                state
                and state.get("content_sha256") == sha
                and state.get("active_version")
                and not options.get("force")
            ):
                # Metadata changes do not require another embedding pass.
                version = state["active_version"]
                for derived in ("excel_rows", "sheet_names", "source_text_length"):
                    meta.pop(derived, None)
                meta.update(
                    remote_modified=file.modified.isoformat(), sftp_path=file.path, content_sha256=sha
                )
                self.guard(check_database=True)
                self.qdrant.set_metadata(file.key, version, meta)
                legacy = self.files.legacy(file.key)
                data = {
                    "file": file_data(file),
                    "metadata": meta,
                    "sha256": sha,
                    "metadata_sha256": meta_hash,
                    "chunks": legacy.get("chunks_count", 0),
                }
                self.files.commit(file.key, data, version)
                result.update(status="UNCHANGED", reason="same_content_metadata_refreshed")
                return result
            version = digest_json(
                {
                    "sha": sha,
                    "meta": meta_hash,
                    "model": s.embedding_model,
                    "size": s.chunk_size,
                    "overlap": s.chunk_overlap,
                }
            )
            # Force repeats use deterministic IDs; delete only an incomplete pending version.
            if state and state.get("active_version") == version:
                # Do not overwrite active chunks with is_active=false during forced reindex.
                version = digest_json({"version": version, "attempt": str(time.time_ns())})
            self.files.pending(file.key, version, "staging")
            meta.update(
                remote_modified=file.modified.isoformat(),
                indexed_at=utcnow().isoformat(),
                sftp_path=file.path,
                content_sha256=sha,
            )
            count, rows, text_length, pages = 0, 0, 0, 0
            sheets = set()
            # Spool parsed chunks to disk: full parse must succeed before embedding begins.
            spool = Path(folder, "chunks.jsonl")

            def blocks():
                nonlocal rows, text_length, pages
                for block in parse(path, s):
                    self.guard()
                    if time.monotonic() - started > s.document_timeout_seconds:
                        raise TimeoutError("Document processing timeout")
                    text_length += len(block.text)
                    if "row_number" in block.metadata:
                        rows += 1
                    if "page_number" in block.metadata:
                        pages += 1
                    if "sheet_name" in block.metadata:
                        sheets.add(block.metadata["sheet_name"])
                    yield block

            tick = time.monotonic()
            with spool.open("w", encoding="utf-8") as stream:
                for chunk in chunks(blocks(), s.chunk_size, s.chunk_overlap):
                    if chunk.text.strip():
                        stream.write(
                            json.dumps({"text": chunk.text, "metadata": chunk.metadata}, ensure_ascii=False)
                            + "\n"
                        )
                        count += 1
            result["parse_seconds"] = time.monotonic() - tick
            if not count:
                raise ValueError("Document has no extractable text")
            meta.update(
                excel_rows=rows if file.name.lower().endswith((".xlsx", ".xls")) else "",
                sheet_names=", ".join(sorted(sheets)),
                source_text_length=text_length,
            )
            from .parsers import Block

            def from_spool():
                with spool.open(encoding="utf-8") as stream:
                    for line in stream:
                        data = json.loads(line)
                        yield Block(data["text"], data["metadata"])

            tick = time.monotonic()
            written = 0
            for batch in batches(from_spool(), min(s.embedding_batch_size, s.qdrant_batch_size)):
                self.guard()
                if time.monotonic() - started > s.document_timeout_seconds:
                    raise TimeoutError("Document vectorization timeout")
                vectors = self.embeddings.embed([chunk.text for chunk in batch])
                self.guard(check_database=True)
                self.qdrant.upload(file.key, version, batch, vectors, meta, written)
                written += len(batch)
            self.qdrant.verify(file.key, version, count)
            data = {
                "file": file_data(file),
                "metadata": meta,
                "sha256": sha,
                "metadata_sha256": meta_hash,
                "chunks": count,
            }
            self.files.pending(file.key, version, "verified", data)
            self.finalize(file.key, version, data)
            result.update(
                status="UPDATED" if status == "ERROR" else status,
                chunks_created=count,
                extracted_rows=rows,
                extracted_pages=pages,
                vector_seconds=time.monotonic() - tick,
                duration_seconds=time.monotonic() - started,
            )
            return result

    def run(self, job):
        started, scan_started = time.monotonic(), utcnow()
        options = job["options"]
        report = {
            name: 0
            for name in (
                "total_files",
                "supported_files",
                "excluded_by_extension",
                "blocked_by_allowlist",
                "new",
                "updated",
                "unchanged",
                "missing",
                "errors",
                "downloaded_bytes",
                "chunks_created",
                "chunks_deleted",
            )
        }
        if not options.get("dry_run"):
            self.qdrant.validate()
            self.recover()
        allowlist = self.files.allowlist()
        listing = self.sftp.listing()
        seen = {f.key for f in listing if f.regular}
        for file in listing:
            self.guard()
            if options.get("source_key") and file.key != options["source_key"]:
                continue
            report["total_files"] += 1
            allow = allowlist.get(file.name.lower())
            excluded = exclusion(file, self.settings, allow)
            if excluded in {"extension", "not_regular_file"}:
                report["excluded_by_extension"] += 1
            else:
                report["supported_files"] += 1
            if excluded:
                if excluded == "allowlist":
                    report["blocked_by_allowlist"] += 1
                self.jobs.file_result(
                    job["id"], file.key, {"file_name": file.name, "status": "SKIPPED", "reason": excluded}
                )
                continue
            meta = metadata_for(file, allow, self.files.legacy(file.key))
            meta_hash = digest_json(meta)
            if not options.get("dry_run"):
                self.files.ensure(file)
            for attempt in range(self.settings.document_max_attempts):
                try:
                    result = self.process(file, self.files.get(file.key), meta.copy(), meta_hash, options)
                    break
                except Exception as exc:
                    self.guard()
                    # Exception text from clients can contain URLs or document text; store class only.
                    error = type(exc).__name__
                    if not options.get("dry_run"):
                        self.files.error(file.key, error)
                    result = {
                        "file_name": file.name,
                        "status": "ERROR",
                        "error": error,
                        "attempts": attempt + 1,
                    }
                    if attempt + 1 < self.settings.document_max_attempts:
                        time.sleep(min(2**attempt, 8))
                        self.recover()
            if result["status"] == "ERROR":
                report["errors"] += 1
            elif result["status"].lower() in report:
                report[result["status"].lower()] += 1
            for name in ("downloaded_bytes", "chunks_created"):
                report[name] += result.get(name, 0)
            self.jobs.file_result(job["id"], file.key, result)
        if options.get("source_key"):
            if options["source_key"] not in seen:
                raise ValueError("Requested source not found on SFTP")
        else:
            missing = self.files.mark_missing(scan_started, seen, options.get("dry_run", False))
            report["missing"] = len(missing)
            for file in missing:
                self.jobs.file_result(job["id"], file["source_key"], {**file, "status": "MISSING"})
        if self.settings.enable_ivp_articles and not options.get("source_key"):
            self.run_articles(job, report)
        report["duration_seconds"] = time.monotonic() - started
        report["dry_run"] = options.get("dry_run", False)
        return report

    def run_articles(self, job, report):
        from .articles import Articles, index_article

        stats = {"total": 0, "new": 0, "updated": 0, "unchanged": 0, "skipped": 0, "errors": 0}
        report["articles"] = stats
        client = Articles(self.settings)
        try:
            for item in client.listing():
                self.guard()
                stats["total"] += 1
                key = "ivp_article:ivp_" + str(item["id"]).lower() + ".md"
                for attempt in range(self.settings.document_max_attempts):
                    try:
                        result = index_article(self, client.detail(item), job["options"])
                        break
                    except Exception as exc:
                        self.guard()
                        result = {
                            "source_key": key,
                            "status": "ERROR",
                            "error": type(exc).__name__,
                            "attempts": attempt + 1,
                        }
                        if not job["options"].get("dry_run"):
                            if self.files.get(key):
                                self.files.error(key, type(exc).__name__)
                            self.recover()
                        if attempt + 1 < self.settings.document_max_attempts:
                            time.sleep(min(2**attempt, 8))
                name = result["status"].lower()
                stats["errors" if name == "error" else name] += 1
                report["errors"] += int(name == "error")
                report["chunks_created"] += result.get("chunks_created", 0)
                self.jobs.file_result(job["id"], key, result)
        except Exception as exc:
            self.guard()
            stats["errors"] += 1
            stats["listing_error"] = type(exc).__name__
            report["errors"] += 1
        finally:
            client.close()
