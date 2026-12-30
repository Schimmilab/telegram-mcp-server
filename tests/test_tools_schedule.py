import asyncio
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from telegram_mcp_server import server


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    """Fixed local zone (CET/CEST) and confined dirs, independent of the host."""
    monkeypatch.setenv("TZ", "Europe/Berlin")
    time.tzset()
    monkeypatch.setenv("TELEGRAM_SEND_DIR", str(tmp_path / "outbox"))
    monkeypatch.setenv("TELEGRAM_SESSION", str(tmp_path / "sess" / "telegram.session"))
    yield
    monkeypatch.undo()
    time.tzset()


NOW = datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc)  # 10:00 CET


@pytest.fixture
def client(monkeypatch):
    c = AsyncMock()
    c.send_message.return_value = SimpleNamespace(id=5)
    c.send_file.return_value = SimpleNamespace(id=6)
    monkeypatch.setattr(server, "_get_client", AsyncMock(return_value=c))
    monkeypatch.setattr(server, "_resolve_entity", AsyncMock(return_value="ENT"))
    monkeypatch.setattr(server, "_utcnow", lambda: NOW)
    return c


def test_time_without_zone_is_local_not_utc():
    # Telethon itself would read a naive datetime as UTC: one hour late in winter.
    got = server._parse_schedule("2026-12-26T16:35", NOW)
    assert got == datetime(2026, 12, 26, 15, 35, tzinfo=timezone.utc)


def test_time_without_zone_uses_summer_time():
    got = server._parse_schedule("2027-07-01 16:35", NOW)
    assert got == datetime(2027, 7, 1, 14, 35, tzinfo=timezone.utc)


def test_time_with_offset_is_kept():
    got = server._parse_schedule("2026-12-26T16:35:00Z", NOW)
    assert got == datetime(2026, 12, 26, 16, 35, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "value",
    [
        "", "   ", "heute abend", "16:35", "2026-12-26", 1798300000, True,
        "2026-12-26T09:59",  # past
        "2026-12-26T10:00:30",  # too close: Telegram would send at once
        "2027-12-28T10:00",  # beyond 365 days
        "2027-03-28T02:30",  # skipped by the switch to summer time
        "2027-10-31T02:30",  # exists twice at the switch to winter time
    ],
)
def test_bad_times_refused_and_nothing_sent(client, value):
    with pytest.raises(server.TelegramMCPError):
        asyncio.run(server.send_message("@x", "hi", schedule_at=value))
    client.send_message.assert_not_awaited()


def test_ambiguous_hour_accepted_with_offset():
    got = server._parse_schedule("2027-10-31T02:30+01:00", NOW)
    assert got == datetime(2027, 10, 31, 1, 30, tzinfo=timezone.utc)


def test_send_message_scheduled(client):
    out = asyncio.run(server.send_message("@x", "hi", schedule_at="2026-12-26T16:35"))
    assert out == {
        "sent": False,
        "scheduled": True,
        "scheduled_for": "2026-12-26T16:35:00+01:00",
        "message_id": 5,
    }
    assert client.send_message.await_args.kwargs["schedule"].utcoffset() == timedelta(0)


def test_send_file_scheduled(client, tmp_path):
    f = tmp_path / "outbox" / "pic.jpg"
    f.parent.mkdir()
    f.write_bytes(b"x")
    out = asyncio.run(server.send_file("@x", str(f), "cap", schedule_at="2026-12-26T16:35"))
    assert out["scheduled"] is True and out["sent"] is False and out["message_id"] == 6
    client.send_file.assert_awaited_once_with(
        "ENT", str(f.resolve()), caption="cap",
        schedule=datetime(2026, 12, 26, 15, 35, tzinfo=timezone.utc),
    )


def test_missing_reply_is_reported_not_raised(client):
    # An exception here would invite a second send of an already queued message.
    client.send_message.return_value = None
    out = asyncio.run(server.send_message("@x", "hi", schedule_at="2026-12-26T16:35"))
    assert out["message_id"] is None and "list_scheduled" in out["note"]


def _msg(i, text="t"):
    return SimpleNamespace(id=i, chat_id=-1, date=NOW, sender_id=1, message=text)


def _history(client, *rounds):
    """Answer each scheduled-history request with the next list of messages."""
    rounds = list(rounds)

    async def call(request):
        if type(request).__name__ == "GetScheduledHistoryRequest":
            return SimpleNamespace(messages=rounds.pop(0))

    client.side_effect = call


def _requests(client):
    return [c.args[0] for c in client.await_args_list]


def test_list_scheduled_newer_id_with_earlier_date(client):
    # Telegram sorts by date, so ids may rise. All of them must be listed.
    _history(client, [_msg(7, "later"), _msg(8, "sooner")])
    out = asyncio.run(server.list_scheduled("@x"))
    assert [m["id"] for m in out] == [7, 8]


def test_list_scheduled(client):
    _history(client, [_msg(3, "a")])
    out = asyncio.run(server.list_scheduled("@x"))
    assert out[0]["id"] == 3 and out[0]["scheduled_for"] == "2026-12-26T10:00:00+01:00"
    assert "date" not in out[0]
    (req,) = _requests(client)
    assert type(req).__name__ == "GetScheduledHistoryRequest" and req.peer == "ENT"


def test_cancel_scheduled(client):
    _history(client, [_msg(4), _msg(3)], [_msg(4)])
    out = asyncio.run(server.cancel_scheduled("@x", [3]))
    assert out == {"cancelled": [3]}
    req = _requests(client)[1]
    assert type(req).__name__ == "DeleteScheduledMessagesRequest" and req.id == [3]


def test_cancel_unknown_id_cancels_nothing(client):
    _history(client, [_msg(3)])
    with pytest.raises(server.TelegramMCPError, match="99"):
        asyncio.run(server.cancel_scheduled("@x", [3, 99]))
    assert [type(r).__name__ for r in _requests(client)] == ["GetScheduledHistoryRequest"]


def test_cancel_empty_refused(client):
    with pytest.raises(server.TelegramMCPError):
        asyncio.run(server.cancel_scheduled("@x", []))


def test_cancel_that_did_not_work_is_an_error(client):
    _history(client, [_msg(3)], [_msg(3)])
    with pytest.raises(server.TelegramMCPError, match="still scheduled"):
        asyncio.run(server.cancel_scheduled("@x", [3]))
