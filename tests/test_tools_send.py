import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from telegram_mcp_server import server


def _patch_client(monkeypatch, client):
    monkeypatch.setattr(server, "_get_client", AsyncMock(return_value=client))


@pytest.fixture(autouse=True)
def _confined_dirs(monkeypatch, tmp_path):
    """Point send root and session at tmp_path so no test touches $HOME."""
    outbox = tmp_path / "outbox"
    monkeypatch.setenv("TELEGRAM_SEND_DIR", str(outbox))
    monkeypatch.setenv("TELEGRAM_SESSION", str(tmp_path / "sess" / "telegram.session"))
    return outbox


def _sending_client(monkeypatch):
    client = MagicMock()
    client.send_file = AsyncMock(return_value=SimpleNamespace(id=77))
    _patch_client(monkeypatch, client)
    monkeypatch.setattr(server, "_resolve_entity", AsyncMock(return_value="ENT"))
    return client


def test_send_message(monkeypatch):
    client = MagicMock()
    client.send_message = AsyncMock(return_value=SimpleNamespace(id=55))
    _patch_client(monkeypatch, client)
    monkeypatch.setattr(server, "_resolve_entity", AsyncMock(return_value="ENT"))

    out = asyncio.run(server.send_message("@arcanara", "hallo"))
    assert out == {"sent": True, "message_id": 55}
    client.send_message.assert_awaited_with("ENT", "hallo")


def test_send_message_empty_text_raises(monkeypatch):
    # mock the client so the guard is what raises — not a fall-through to _get_client
    _patch_client(monkeypatch, MagicMock())
    monkeypatch.setattr(server, "_resolve_entity", AsyncMock(return_value="ENT"))
    with pytest.raises(server.TelegramMCPError):
        asyncio.run(server.send_message("@arcanara", "   "))


def test_send_file_missing_file_raises(monkeypatch, tmp_path):
    _patch_client(monkeypatch, MagicMock())
    monkeypatch.setattr(server, "_resolve_entity", AsyncMock(return_value="ENT"))
    with pytest.raises(server.TelegramMCPError, match="not found"):
        asyncio.run(server.send_file("@arcanara", str(tmp_path / "nope.jpg")))


def test_send_file_ok(monkeypatch, _confined_dirs):
    _confined_dirs.mkdir()
    f = _confined_dirs / "pic.jpg"
    f.write_bytes(b"x")
    client = _sending_client(monkeypatch)

    out = asyncio.run(server.send_file("@arcanara", str(f), caption="hi"))
    assert out == {"sent": True, "message_id": 77}
    client.send_file.assert_awaited_with("ENT", str(f.resolve()), caption="hi")


def test_send_file_passes_resolved_path(monkeypatch, _confined_dirs):
    (_confined_dirs / "sub").mkdir(parents=True)
    f = _confined_dirs / "pic.jpg"
    f.write_bytes(b"x")
    client = _sending_client(monkeypatch)

    indirect = _confined_dirs / "sub" / ".." / "pic.jpg"
    asyncio.run(server.send_file("@arcanara", str(indirect)))
    client.send_file.assert_awaited_once_with("ENT", str(f.resolve()), caption=None)


def test_send_root_created_0700(_confined_dirs):
    root = server._send_root()
    assert root == _confined_dirs.resolve()
    assert (root.stat().st_mode & 0o777) == 0o700


def test_send_file_outside_send_dir_raises(monkeypatch, tmp_path):
    f = tmp_path / "secret.txt"
    f.write_bytes(b"x")
    client = _sending_client(monkeypatch)

    with pytest.raises(server.TelegramMCPError, match="send dir"):
        asyncio.run(server.send_file("@arcanara", str(f)))
    client.send_file.assert_not_awaited()


def test_send_file_symlink_pointing_outside_refused(monkeypatch, tmp_path, _confined_dirs):
    _confined_dirs.mkdir()
    target = tmp_path / "secret.txt"
    target.write_bytes(b"x")
    link = _confined_dirs / "innocent.jpg"
    link.symlink_to(target)
    client = _sending_client(monkeypatch)

    with pytest.raises(server.TelegramMCPError, match="send dir"):
        asyncio.run(server.send_file("@arcanara", str(link)))
    client.send_file.assert_not_awaited()


def test_send_file_session_refused_even_if_send_dir_is_its_parent(monkeypatch, tmp_path):
    sess_dir = tmp_path / "sess"
    sess_dir.mkdir()
    session = sess_dir / "telegram.session"
    session.write_bytes(b"auth-key")
    monkeypatch.setenv("TELEGRAM_SESSION", str(session))
    monkeypatch.setenv("TELEGRAM_SEND_DIR", str(sess_dir))
    client = _sending_client(monkeypatch)

    with pytest.raises(server.TelegramMCPError, match="session"):
        asyncio.run(server.send_file("@arcanara", str(session)))
    client.send_file.assert_not_awaited()


def test_send_file_session_copy_dir_refused(monkeypatch, tmp_path):
    copy_dir = tmp_path / (server._SESSION_COPY_PREFIX + "abc")
    copy_dir.mkdir()
    copy = copy_dir / "telegram.session"
    copy.write_bytes(b"auth-key")
    monkeypatch.setenv("TELEGRAM_SEND_DIR", str(tmp_path))
    client = _sending_client(monkeypatch)

    with pytest.raises(server.TelegramMCPError, match="session"):
        asyncio.run(server.send_file("@arcanara", str(copy)))
    client.send_file.assert_not_awaited()
