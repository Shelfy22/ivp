import stat
from types import SimpleNamespace

import paramiko
import pytest

from ivp_indexer.repository import utcnow
from ivp_indexer.sftp import SFTP, RemoteFile


class Connection:
    def __init__(self):
        self.closed = False
        self.channel_closed = False
        self.policy = None
        self.auth = {}
        self.channel = SimpleNamespace()

    def load_host_keys(self, path):
        assert path == "known_hosts"

    def set_missing_host_key_policy(self, policy):
        self.policy = policy

    def connect(self, **kwargs):
        self.auth = kwargs

    def close(self):
        self.closed = True

    def open_sftp(self):
        owner = self

        class Channel:
            def __enter__(self):
                return owner.channel

            def __exit__(self, *_):
                owner.channel_closed = True

        return Channel()


def test_host_verification_readonly_listing_and_close(settings, monkeypatch):
    owner = Connection()
    owner.channel.get_channel = lambda: SimpleNamespace(settimeout=lambda _: None)
    owner.channel.listdir_iter = lambda _: [
        SimpleNamespace(filename="document.pdf", st_size=1, st_mtime=0, st_mode=stat.S_IFREG),
        SimpleNamespace(filename="video.mp4", st_size=1, st_mtime=0, st_mode=stat.S_IFREG),
        SimpleNamespace(filename="link.pdf", st_size=1, st_mtime=0, st_mode=stat.S_IFLNK),
    ]
    monkeypatch.setattr(paramiko, "SSHClient", lambda: owner)
    sftp = SFTP(settings.model_copy(update={"sftp_known_hosts_path": "known_hosts"}))
    result = sftp.listing()
    assert len(result) == 3 and result[-1].regular is False
    assert isinstance(owner.policy, paramiko.RejectPolicy)
    assert owner.auth["allow_agent"] is False and owner.auth["look_for_keys"] is False
    assert owner.closed and owner.channel_closed


def test_missing_known_hosts_fails_closed(settings):
    with pytest.raises(ValueError, match="KNOWN_HOSTS"):
        SFTP(settings).test()


def test_retry_reconnects(settings, monkeypatch):
    settings = settings.model_copy(update={"http_retries": 2})
    service = SFTP(settings)
    calls = []
    from contextlib import contextmanager

    @contextmanager
    def connection():
        calls.append(1)
        yield None

    service.connection = connection
    monkeypatch.setattr("ivp_indexer.sftp.time.sleep", lambda _: None)

    def operation(_):
        if len(calls) == 1:
            raise EOFError()
        return True

    assert service.retry(operation)
    assert len(calls) == 2


def test_download_size_limit_before_network(settings, tmp_path):
    file = RemoteFile("huge.txt", "/huge.txt", settings.max_file_bytes + 1, utcnow())
    with pytest.raises(ValueError, match="MAX_FILE"):
        SFTP(settings).download(file, tmp_path / "huge.txt")
