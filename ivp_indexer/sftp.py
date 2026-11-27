import posixpath
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import PurePosixPath

import paramiko


@dataclass
class RemoteFile:
    name: str
    path: str
    size: int
    modified: datetime
    regular: bool = True

    @property
    def key(self):
        return "oneteam:" + self.name.lower()


def exclusion(file, settings, metadata):
    if not file.regular:
        return "not_regular_file"
    if (
        file.name.startswith(("~$", ".~"))
        or PurePosixPath(file.name).suffix.lower() not in settings.extensions
    ):
        return "extension"
    if settings.allowlist_mode == "strict" and (not metadata or not metadata.get("active")):
        return "allowlist"
    return None


class SFTP:
    def __init__(self, settings):
        self.settings = settings

    @contextmanager
    def connection(self):
        s = self.settings
        client = paramiko.SSHClient()
        try:
            if not s.sftp_known_hosts_path:
                raise ValueError("SFTP_KNOWN_HOSTS_PATH is required (host key verification)")
            client.load_host_keys(s.sftp_known_hosts_path)
            client.set_missing_host_key_policy(paramiko.RejectPolicy())
            client.connect(
                hostname=s.sftp_host,
                port=s.sftp_port,
                username=s.sftp_username,
                password=s.sftp_password.get_secret_value() or None,
                key_filename=s.sftp_private_key_path or None,
                timeout=s.sftp_timeout,
                banner_timeout=s.sftp_timeout,
                auth_timeout=s.sftp_timeout,
                look_for_keys=False,
                allow_agent=False,
            )
            with client.open_sftp() as channel:
                channel.get_channel().settimeout(s.sftp_timeout)
                yield channel
        finally:
            client.close()

    def retry(self, operation):
        for attempt in range(self.settings.http_retries):
            try:
                with self.connection() as channel:
                    return operation(channel)
            except (OSError, EOFError, paramiko.SSHException):
                if attempt + 1 == self.settings.http_retries:
                    raise
                time.sleep(min(2**attempt, 10))

    def test(self):
        self.retry(lambda c: c.stat(self.settings.sftp_root_path))
        return {"ok": True}

    def listing(self):
        # Complete a directory scan before the caller can mark anything MISSING.
        def scan(c):
            result = []
            for a in c.listdir_iter(self.settings.sftp_root_path):
                if a.filename in {".", ".."} or "/" in a.filename or "\\" in a.filename:
                    continue
                result.append(
                    RemoteFile(
                        a.filename,
                        posixpath.join(self.settings.sftp_root_path, a.filename),
                        a.st_size or 0,
                        datetime.fromtimestamp(a.st_mtime or 0, timezone.utc),
                        stat.S_ISREG(a.st_mode or 0),
                    )
                )
            names = [f.name.lower() for f in result if f.regular]
            if len(names) != len(set(names)):
                raise ValueError("SFTP contains case-insensitive duplicate names; source keys are ambiguous")
            return result

        return self.retry(scan)

    def download(self, file, target):
        s = self.settings
        if file.size > s.max_file_bytes:
            raise ValueError("File size exceeds MAX_FILE_BYTES")

        def fetch(c):
            before = c.lstat(file.path)
            if not stat.S_ISREG(before.st_mode or 0):
                raise ValueError("Source is no longer a regular file")
            if before.st_size != file.size or int(before.st_mtime) != int(file.modified.timestamp()):
                raise ValueError("Source changed since listing")
            count = 0
            with c.open(file.path, "rb") as source, target.open("wb") as dest:
                while block := source.read(1024 * 1024):
                    count += len(block)
                    if count > s.max_file_bytes:
                        raise ValueError("Download exceeds MAX_FILE_BYTES")
                    dest.write(block)
            after = c.lstat(file.path)
            if count != file.size or (before.st_mtime, before.st_size) != (after.st_mtime, after.st_size):
                raise ValueError("Source changed during download")
            return count

        return self.retry(fetch)
