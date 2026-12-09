"""
Tests for joining public channels: TelegramClientWrapper.join_channels() and tg_join.

Contracts verified:
  - a new chat is joined with channels.JoinChannelRequest, then muted forever
    (account.UpdateNotifySettingsRequest, mute_until=2**31-1) and archived
    (edit_folder(entity, 1)) — each only when asked for
  - a chat the account is already in is reported already_member and left
    untouched: no join, no mute, no archive
  - a mute or archive failure is reported on the result but does not fail the join
  - one bad chat (not found, a user, private, banned) fails alone; the batch goes on
  - a FloodWait within the budget is waited out and the chat retried; a longer
    one stops the batch, the rest are not_attempted with retry_after
  - chats are paced JOIN_PAUSE_SECONDS apart; at most MAX_JOIN_PER_CALL per call
  - a lost session propagates instead of being reported per chat

The Telethon client is the spec_set mock from conftest, and the requests are
real Telethon request types: a test cannot pass against a call that does not exist.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telethon.errors import (
    AuthKeyUnregisteredError,
    ChannelPrivateError,
    ChannelsTooMuchError,
    FloodWaitError,
    InviteRequestSentError,
    UserBannedInChannelError,
)
from telethon.tl import types
from telethon.tl.functions.account import UpdateNotifySettingsRequest
from telethon.tl.functions.channels import JoinChannelRequest

from tg_mcp.client import (
    JOIN_PAUSE_SECONDS,
    MAX_JOIN_PER_CALL,
    MUTE_FOREVER,
    TelegramClientWrapper,
)
from tg_mcp.server import WRITE_TOOLS, tg_join


def _channel(cid: int, *, left: bool = True, megagroup: bool = False, title: str | None = None) -> types.Channel:
    return types.Channel(
        id=cid,
        title=title or f"Chan {cid}",
        photo=types.ChatPhotoEmpty(),
        date=None,
        left=left,
        megagroup=megagroup,
        broadcast=not megagroup,
        access_hash=cid * 7,
    )


def _user(uid: int) -> types.User:
    return types.User(id=uid, access_hash=uid * 3, first_name="Bob")


@pytest.fixture
def sleep() -> Any:
    with patch("tg_mcp.client._sleep", new=AsyncMock()) as s:
        yield s


class _Telegram:
    """The spec_set Telethon mock plus a resolver table and per-channel join errors.

    spec_set forbids new attributes on the mock itself, so the tables live here
    and everything else is passed through to the mock.
    """

    _own = ("mock", "entities", "join_errors")

    def __init__(self, mock: AsyncMock) -> None:
        object.__setattr__(self, "mock", mock)
        object.__setattr__(self, "entities", {})
        object.__setattr__(self, "join_errors", {})

    def __getattr__(self, name: str) -> Any:
        return getattr(self.mock, name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self.mock, name, value)


@pytest.fixture
def tg(mock_client_wrapper: TelegramClientWrapper, mock_telegram_client: AsyncMock) -> _Telegram:
    world = _Telegram(mock_telegram_client)

    async def get_entity(handle: str) -> Any:
        if handle not in world.entities:
            raise ValueError(f'No user has "{handle}" as username')
        found = world.entities[handle]
        if isinstance(found, list):  # a queue: errors first, then the entity
            found = found.pop(0)
        if isinstance(found, BaseException):
            raise found
        return found

    async def call(request: Any) -> Any:
        if isinstance(request, JoinChannelRequest):
            queue = world.join_errors.get(request.channel.id)
            if queue:
                raise queue.pop(0)
        return MagicMock()

    mock_telegram_client.get_entity.side_effect = get_entity
    mock_telegram_client.side_effect = call
    mock_telegram_client.edit_folder.return_value = None
    return world


def _sent(tg: _Telegram, kind: type) -> list[Any]:
    return [c.args[0] for c in tg.call_args_list if isinstance(c.args[0], kind)]


class TestJoinNew:
    async def test_joins_mutes_and_archives_a_new_channel(self, mock_client_wrapper, tg, sleep) -> None:
        chan = _channel(111)
        tg.entities["jobs"] = chan

        [result] = await mock_client_wrapper.join_channels(["@jobs"])

        assert result == {
            "chat": "@jobs", "status": "joined", "id": -1000000000111,
            "title": "Chan 111", "kind": "channel", "muted": True, "archived": True,
        }
        [join] = _sent(tg, JoinChannelRequest)
        assert join.channel is chan
        [mute] = _sent(tg, UpdateNotifySettingsRequest)
        assert isinstance(mute.peer, types.InputNotifyPeer)
        assert mute.peer.peer == types.InputPeerChannel(channel_id=111, access_hash=777)
        assert mute.settings.mute_until == MUTE_FOREVER == 2**31 - 1
        tg.edit_folder.assert_awaited_once_with(chan, 1)

    async def test_supergroup_kind(self, mock_client_wrapper, tg, sleep) -> None:
        tg.entities["devchat"] = _channel(5, megagroup=True)
        [result] = await mock_client_wrapper.join_channels(["devchat"])
        assert result["kind"] == "supergroup"
        assert result["status"] == "joined"

    async def test_mute_and_archive_are_optional(self, mock_client_wrapper, tg, sleep) -> None:
        tg.entities["jobs"] = _channel(111)
        [result] = await mock_client_wrapper.join_channels(["jobs"], mute=False, archive=False)
        assert result["status"] == "joined"
        assert "muted" not in result and "archived" not in result
        assert len(_sent(tg, JoinChannelRequest)) == 1
        assert _sent(tg, UpdateNotifySettingsRequest) == []
        tg.edit_folder.assert_not_awaited()


class TestAlreadyMember:
    async def test_member_is_left_untouched(self, mock_client_wrapper, tg, sleep) -> None:
        """The owner's own mute and folder choices for a chat they are in stand."""
        tg.entities["mine"] = _channel(222, left=False)

        [result] = await mock_client_wrapper.join_channels(["mine"])

        assert result["status"] == "already_member"
        assert result["id"] == -1000000000222
        assert "muted" not in result and "archived" not in result
        tg.assert_not_awaited()  # no raw request at all: no join, no mute
        tg.edit_folder.assert_not_awaited()


class TestSideStepFailures:
    async def test_mute_failure_does_not_fail_the_join(self, mock_client_wrapper, tg, sleep) -> None:
        tg.entities["jobs"] = _channel(111)

        async def call(request: Any) -> Any:
            if isinstance(request, UpdateNotifySettingsRequest):
                raise ConnectionError("notify settings broke")
            return MagicMock()

        tg.side_effect = call
        [result] = await mock_client_wrapper.join_channels(["jobs"])
        assert result["status"] == "joined"
        assert result["muted"] is False
        assert "notify settings broke" in result["mute_error"]
        assert result["archived"] is True  # archive still attempted

    async def test_archive_failure_does_not_fail_the_join(self, mock_client_wrapper, tg, sleep) -> None:
        tg.entities["jobs"] = _channel(111)
        tg.edit_folder.side_effect = RuntimeError("folder broke")
        [result] = await mock_client_wrapper.join_channels(["jobs"])
        assert result["status"] == "joined"
        assert result["muted"] is True
        assert result["archived"] is False
        assert "folder broke" in result["archive_error"]


class TestPartialFailure:
    async def test_bad_chats_fail_alone_and_the_batch_continues(self, mock_client_wrapper, tg, sleep) -> None:
        tg.entities["somebody"] = _user(9)
        tg.entities["basic"] = types.Chat(id=4, title="Old group", photo=types.ChatPhotoEmpty(),
                                          participants_count=3, date=None, version=1)
        tg.entities["closed"] = types.ChannelForbidden(id=6, access_hash=1, title="Closed")
        tg.entities["private"] = _channel(7)
        tg.entities["banned"] = _channel(8)
        tg.entities["askfirst"] = _channel(10)
        tg.entities["good"] = _channel(11)
        tg.join_errors[7] = [ChannelPrivateError(request=None)]
        tg.join_errors[8] = [UserBannedInChannelError(request=None)]
        tg.join_errors[10] = [InviteRequestSentError(request=None)]

        results = await mock_client_wrapper.join_channels(
            ["missing", "somebody", "basic", "closed", "private", "banned", "askfirst",
             "t.me/+AbCdEf", "good"]
        )

        status = {r["chat"]: (r["status"], r.get("reason", "")) for r in results}
        assert status["missing"][0] == "failed" and "not found" in status["missing"][1]
        assert status["somebody"][0] == "failed" and "not a channel" in status["somebody"][1]
        assert status["basic"][0] == "failed" and "basic group" in status["basic"][1]
        assert status["closed"][0] == "failed" and "private" in status["closed"][1]
        assert status["private"][0] == "failed" and "private" in status["private"][1]
        assert status["banned"][0] == "failed" and "banned" in status["banned"][1]
        assert status["askfirst"][0] == "failed" and "approve" in status["askfirst"][1]
        assert status["t.me/+AbCdEf"][0] == "failed" and "invite link" in status["t.me/+AbCdEf"][1]
        assert status["good"] == ("joined", "")
        # Nothing but the good chat got muted or archived.
        assert len(_sent(tg, UpdateNotifySettingsRequest)) == 1
        tg.edit_folder.assert_awaited_once()
        # The invite link never reached Telegram.
        assert "+AbCdEf" not in [c.args[0] for c in tg.get_entity.call_args_list]

    async def test_channel_limit_stops_the_batch(self, mock_client_wrapper, tg, sleep) -> None:
        tg.entities["a"] = _channel(1)
        tg.entities["b"] = _channel(2)
        tg.join_errors[1] = [ChannelsTooMuchError(request=None)]
        first, second = await mock_client_wrapper.join_channels(["a", "b"])
        assert first["status"] == "failed" and "too many channels" in first["reason"]
        assert second["status"] == "not_attempted"
        assert "b" not in [c.args[0] for c in tg.get_entity.call_args_list]

    async def test_lost_session_propagates(self, mock_client_wrapper, tg, sleep) -> None:
        tg.entities["a"] = _channel(1)
        tg.join_errors[1] = [AuthKeyUnregisteredError(request=None)]
        with pytest.raises(AuthKeyUnregisteredError):
            await mock_client_wrapper.join_channels(["a", "b"])


class TestHandles:
    @pytest.mark.parametrize("raw", ["jobs", "@jobs", " @jobs ", "https://t.me/jobs", "t.me/jobs/123", "http://telegram.me/jobs"])
    async def test_handle_forms_resolve_to_the_username(self, mock_client_wrapper, tg, sleep, raw: str) -> None:
        tg.entities["jobs"] = _channel(111)
        [result] = await mock_client_wrapper.join_channels([raw])
        assert result["status"] == "joined"
        assert result["chat"] == raw
        tg.get_entity.assert_awaited_once_with("jobs")


class TestFloodWait:
    async def test_short_wait_is_sat_out_and_the_chat_retried(self, mock_client_wrapper, tg, sleep) -> None:
        tg.entities["a"] = _channel(1)
        tg.join_errors[1] = [FloodWaitError(request=None, capture=30)]
        [result] = await mock_client_wrapper.join_channels(["a"])
        assert result["status"] == "joined"
        sleep.assert_awaited_once_with(30)
        assert len(_sent(tg, JoinChannelRequest)) == 2

    async def test_short_wait_on_resolve_is_sat_out(self, mock_client_wrapper, tg, sleep) -> None:
        tg.entities["a"] = [FloodWaitError(request=None, capture=20), _channel(1)]
        [result] = await mock_client_wrapper.join_channels(["a"])
        assert result["status"] == "joined"
        sleep.assert_awaited_once_with(20)

    async def test_long_wait_stops_the_batch(self, mock_client_wrapper, tg, sleep) -> None:
        tg.entities["a"] = _channel(1)
        tg.entities["b"] = _channel(2)
        tg.entities["c"] = _channel(3)
        tg.join_errors[2] = [FloodWaitError(request=None, capture=3600)]

        a, b, c = await mock_client_wrapper.join_channels(["a", "b", "c"])

        assert a["status"] == "joined"
        assert b == {"chat": "b", "status": "not_attempted", "retry_after": 3600,
                     "reason": "Telegram flood limit: retry after 3600s"}
        assert c["status"] == "not_attempted" and c["retry_after"] == 3600
        assert "c" not in [call.args[0] for call in tg.get_entity.call_args_list]
        assert 3600 not in [call.args[0] for call in sleep.await_args_list]

    async def test_long_wait_on_resolve_stops_the_batch(self, mock_client_wrapper, tg, sleep) -> None:
        tg.entities["a"] = FloodWaitError(request=None, capture=900)
        tg.entities["b"] = _channel(2)
        a, b = await mock_client_wrapper.join_channels(["a", "b"])
        assert a["status"] == "not_attempted" and a["retry_after"] == 900
        assert b["status"] == "not_attempted"
        tg.assert_not_awaited()

    async def test_waits_share_one_budget(self, mock_client_wrapper, tg, sleep) -> None:
        """Two 200s waits fit the per-wait limit but not one call's patience."""
        tg.entities["a"] = _channel(1)
        tg.entities["b"] = _channel(2)
        tg.join_errors[1] = [FloodWaitError(request=None, capture=200)]
        tg.join_errors[2] = [FloodWaitError(request=None, capture=200)]
        a, b = await mock_client_wrapper.join_channels(["a", "b"])
        assert a["status"] == "joined"
        assert b["status"] == "not_attempted" and b["retry_after"] == 200


class TestPacing:
    async def test_chats_are_paced_apart(self, mock_client_wrapper, tg, sleep) -> None:
        for i, h in enumerate(["a", "b", "c"], start=1):
            tg.entities[h] = _channel(i)
        await mock_client_wrapper.join_channels(["a", "b", "c"])
        assert [c.args[0] for c in sleep.await_args_list] == [JOIN_PAUSE_SECONDS] * 2

    async def test_too_many_chats_is_refused_up_front(self, mock_client_wrapper, tg, sleep) -> None:
        with pytest.raises(ValueError, match="At most 20"):
            await mock_client_wrapper.join_channels([f"c{i}" for i in range(MAX_JOIN_PER_CALL + 1)])
        tg.get_entity.assert_not_awaited()


def _ctx(client: Any) -> MagicMock:
    ctx = MagicMock()
    ctx.request_context.lifespan_context.client = client
    return ctx


class TestTgJoinTool:
    def test_is_a_write_tool(self) -> None:
        assert tg_join in WRITE_TOOLS

    async def test_passes_args_and_summarises(self) -> None:
        client = MagicMock(spec_set=TelegramClientWrapper)
        client.join_channels = AsyncMock(return_value=[
            {"chat": "a", "status": "joined"},
            {"chat": "b", "status": "already_member"},
            {"chat": "c", "status": "failed", "reason": "not found"},
            {"chat": "d", "status": "not_attempted", "retry_after": 600},
        ])
        result = await tg_join(_ctx(client), chats=["a", "b", "c", "d"], mute=False, archive=True)
        client.join_channels.assert_awaited_once_with(["a", "b", "c", "d"], mute=False, archive=True)
        assert result["ok"] is True
        assert result["summary"] == {"joined": 1, "already_member": 1, "failed": 1, "not_attempted": 1}
        assert [r["chat"] for r in result["results"]] == ["a", "b", "c", "d"]

    async def test_error_is_returned_not_raised(self) -> None:
        client = MagicMock(spec_set=TelegramClientWrapper)
        client.join_channels = AsyncMock(side_effect=ValueError("At most 20 chats per call"))
        result = await tg_join(_ctx(client), chats=["a"])
        assert result == {"error": "ValueError: At most 20 chats per call"}
