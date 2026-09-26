import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from clients import storage_client as storage_client_module
from clients.storage_client import get_storage_client

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def reset_storage_client():
    storage_client_module._storage_client = None
    yield
    storage_client_module._storage_client = None


@pytest.fixture
def storage_config(monkeypatch, tmp_path):
    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text("45.197.133.108 ssh-ed25519 AAAA\n")
    monkeypatch.setattr(storage_client_module, "STORAGE_HOST", "45.197.133.108")
    monkeypatch.setattr(storage_client_module, "STORAGE_PORT", 22)
    monkeypatch.setattr(storage_client_module, "STORAGE_USER", "user1")
    monkeypatch.setattr(storage_client_module, "STORAGE_PASSWORD", None)
    monkeypatch.setattr(storage_client_module, "STORAGE_PRIVATE_KEY_PATH", "/tmp/id_ed25519")
    monkeypatch.setattr(storage_client_module, "STORAGE_KNOWN_HOSTS", str(known_hosts))
    monkeypatch.setattr(storage_client_module, "STORAGE_PATH", "/var/www/html/downloads/")
    monkeypatch.setattr(storage_client_module, "STORAGE_PUBLIC_URL_PREFIX", "http://45.197.133.108/downloads/")
    return known_hosts


def test_import_without_storage_config_does_not_fail(tmp_path):
    """Импорт clients.storage_client не должен требовать STORAGE_* (иначе бот не стартует)."""
    script = (
        "import os; "
        "assert not [k for k in os.environ if k.startswith('STORAGE_')], os.environ; "
        "import clients.storage_client as m; "
        "assert m.get_storage_client is not None"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            "PATH": "/usr/bin:/bin",
            "PYTHONPATH": str(REPO_ROOT),
            "DB_DSN": "x", "TOKEN": "x",
            "ADMIN_CHAT_ID": "1", "ADMIN_USER_ID": "1",
        },
    )

    assert result.returncode == 0, result.stderr


def test_get_storage_client_without_config_raises():
    """Без STORAGE_HOST клиент не создаётся, но падает только в момент реального обращения."""
    monkey = pytest.MonkeyPatch()
    monkey.setattr(storage_client_module, "STORAGE_HOST", None)
    try:
        with pytest.raises(ValueError, match="STORAGE_HOST"):
            get_storage_client()
    finally:
        monkey.undo()


def test_get_storage_client_without_known_hosts_raises(storage_config, monkeypatch):
    """Без STORAGE_KNOWN_HOSTS загрузка не должна идти с проверкой host key = None."""
    monkeypatch.setattr(storage_client_module, "STORAGE_KNOWN_HOSTS", None)

    with pytest.raises(ValueError, match="STORAGE_KNOWN_HOSTS"):
        get_storage_client()


def test_get_storage_client_returns_singleton(storage_config):
    """Клиент создаётся один раз и переиспользуется."""
    assert get_storage_client() is get_storage_client()


@pytest.mark.asyncio
async def test_upload_file_passes_known_hosts(storage_config, tmp_path, mocker):
    """В asyncssh.connect уходит путь known_hosts, а не None."""
    local_file = tmp_path / "video.mp4"
    local_file.write_bytes(b"data")

    conn = MagicMock()

    class FakeAsyncContextManager:
        def __init__(self, value):
            self.value = value

        async def __aenter__(self):
            return self.value

        async def __aexit__(self, *args):
            return False

    sftp = MagicMock()
    sftp.put = mocker.AsyncMock()
    sftp.chmod = mocker.AsyncMock()
    conn.start_sftp_client = MagicMock(return_value=FakeAsyncContextManager(sftp))

    connect = mocker.patch.object(
        storage_client_module.asyncssh, "connect",
        return_value=FakeAsyncContextManager(conn),
    )

    client = get_storage_client()
    url = await client.upload_file(str(local_file))

    assert url == "http://45.197.133.108/downloads/video.mp4"
    conn_opts = connect.call_args.kwargs
    assert conn_opts["known_hosts"] == str(storage_config)
    assert conn_opts["known_hosts"] is not None
    assert conn_opts["client_keys"] == ["/tmp/id_ed25519"]
    sftp.put.assert_called_once_with(str(local_file), "/var/www/html/downloads/video.mp4")
