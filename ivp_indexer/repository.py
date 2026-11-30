from dataclasses import asdict
from datetime import datetime, timezone

from psycopg.types.json import Jsonb


class Files:
    def __init__(self, db, collection):
        self.db, self.collection = db, collection

    def allowlist(self):
        with self.db.transaction() as c:
            rows = c.execute("SELECT * FROM ivp_rag_allowlist").fetchall()
        result = {}
        for row in rows:
            key = row["file_name"].lower()
            if key in result:
                raise ValueError("Allowlist contains ambiguous case-insensitive duplicate names")
            result[key] = row
        return result

    def get(self, key):
        with self.db.transaction() as c:
            return c.execute(
                "SELECT * FROM ivp_indexer_files WHERE collection=%s AND source_key=%s",
                (self.collection, key),
            ).fetchone()

    def legacy(self, key):
        with self.db.transaction() as c:
            return (
                c.execute(
                    "SELECT * FROM ivp_rag_state WHERE source_key=%s AND qdrant_collection=%s",
                    (key, self.collection),
                ).fetchone()
                or {}
            )

    def ensure(self, file):
        with self.db.transaction() as c:
            c.execute(
                "INSERT INTO ivp_indexer_files(collection,source_key,file_name,sftp_path) "
                "VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (self.collection, file.key, file.name, file.path),
            )
            c.execute(
                "UPDATE ivp_indexer_files SET last_seen_at=NOW(),missing_since=NULL "
                "WHERE collection=%s AND source_key=%s",
                (self.collection, file.key),
            )

    def pending(self, key, version, stage, data=None):
        with self.db.transaction() as c:
            c.execute(
                "UPDATE ivp_indexer_files SET pending_version=%s,pending_stage=%s,pending_data=%s,"
                "last_attempt_at=NOW() WHERE collection=%s AND source_key=%s",
                (version, stage, Jsonb(data) if data else None, self.collection, key),
            )

    def pending_files(self):
        with self.db.transaction() as c:
            return c.execute(
                "SELECT * FROM ivp_indexer_files WHERE collection=%s AND pending_version IS NOT NULL",
                (self.collection,),
            ).fetchall()

    def error(self, key, error):
        with self.db.transaction() as c:
            c.execute(
                "UPDATE ivp_indexer_files SET status='ERROR',last_error=%s,retry_count=retry_count+1,"
                "last_attempt_at=NOW() WHERE collection=%s AND source_key=%s",
                (error, self.collection, key),
            )

    def commit(self, key, data, version):
        f, m = data["file"], data["metadata"]
        with self.db.transaction() as c:
            c.execute(
                "UPDATE ivp_indexer_files SET sftp_modified=%s,sftp_size=%s,content_sha256=%s,metadata_sha256=%s,"
                "active_version=%s,pending_version=NULL,pending_stage=NULL,pending_data=NULL,status='UNCHANGED',"
                "last_error=NULL,retry_count=0,indexed_at=NOW(),sftp_path=%s WHERE collection=%s AND source_key=%s",
                (
                    f["modified"],
                    f["size"],
                    data["sha256"],
                    data["metadata_sha256"],
                    version,
                    f["path"],
                    self.collection,
                    key,
                ),
            )
            # Keep the existing state table usable by the old workflow and the allowlist import.
            c.execute(
                "INSERT INTO ivp_rag_state(source_key,source_type,file_name,extension,qdrant_collection,"
                "document_title,document_type,source_description,cabinet_path,download_url,chunks_count,"
                "last_sync_status,indexed_at,last_seen_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'ok',NOW(),NOW()) "
                "ON CONFLICT(source_key) DO UPDATE SET document_title=excluded.document_title,"
                "document_type=excluded.document_type,source_description=excluded.source_description,"
                "cabinet_path=excluded.cabinet_path,download_url=excluded.download_url,"
                "chunks_count=excluded.chunks_count,last_sync_status='ok',last_error=NULL,indexed_at=NOW(),"
                "last_seen_at=NOW(),sync_updated_at=NOW()",
                (
                    key,
                    m["source_type"],
                    f["name"],
                    m["extension"],
                    self.collection,
                    m["document_title"],
                    m["document_type"],
                    m["source_description"],
                    m["cabinet_path"],
                    m["download_url"],
                    data["chunks"],
                ),
            )

    def mark_missing(self, scan_started, seen, dry_run=False):
        with self.db.transaction() as c:
            rows = c.execute(
                "SELECT source_key,file_name FROM ivp_indexer_files WHERE collection=%s "
                "AND source_key LIKE 'oneteam:%%' AND NOT(source_key=ANY(%s))",
                (self.collection, list(seen)),
            ).fetchall()
            if not dry_run:
                c.execute(
                    "UPDATE ivp_indexer_files SET status='MISSING',missing_since=COALESCE(missing_since,%s) "
                    "WHERE collection=%s AND source_key LIKE 'oneteam:%%' AND NOT(source_key=ANY(%s))",
                    (scan_started, self.collection, list(seen)),
                )
            return rows

    def listing(self, status=None, limit=100, offset=0):
        with self.db.transaction() as c:
            return c.execute(
                "SELECT * FROM ivp_indexer_files WHERE collection=%s AND (%s::text IS NULL OR status=%s) "
                "ORDER BY source_key LIMIT %s OFFSET %s",
                (self.collection, status, status, limit, offset),
            ).fetchall()


def file_data(file):
    data = asdict(file)
    data["modified"] = file.modified.isoformat()
    return data


def utcnow():
    return datetime.now(timezone.utc)
