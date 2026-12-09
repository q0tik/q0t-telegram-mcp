"""Regression tests: a reconnected session must stay on Telethon's TL layer.

The bug (0.11.1 and every Telethon bump before it): Telethon's auto-reconnect
starts a new MTProto session without ``invokeWithLayer``, Telegram answers it in
its own newest layer, and every User/Dialog after the first network blip failed
with ``TypeNotFoundError`` — ``31774388`` for a user, ``1b97dd66`` from
getDialogs — until the process was restarted.

No network: the Telethon client is real but never connected; its sender's
``send`` is replaced so we can see what would go on the wire.
"""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from telethon import TelegramClient
from telethon.errors import TypeNotFoundError
from telethon.extensions import BinaryReader
from telethon.sessions import StringSession
from telethon.tl import functions
from telethon.tl.alltlobjects import LAYER

from tg_mcp.client import TelegramClientWrapper
from tg_mcp.config import Config
from tg_mcp.layer import LayerPinnedClient

#: The head of a real answer from the 0.11.1 log: our own account, as a ``user``
#: of a layer newer than Telethon 1.46's (whose ``user`` is 0xb1b8cc83).
NEW_LAYER_USER = b"\x88Cw1\x7f\x1c\x00P\x10\x03\x00\x00\xb3\x1a\xf5 \x00\x00\x00\x00"

#: What getDialogs answered with after a reconnect.
NEW_LAYER_DIALOG_ID = 0x1B97DD66


def _type_not_found(raw: bytes) -> TypeNotFoundError:
    """The error Telethon itself raises while reading *raw*."""
    with pytest.raises(TypeNotFoundError) as caught:
        BinaryReader(raw).tgread_object()
    return caught.value


def _done(result: object = None) -> asyncio.Future:
    fut = asyncio.get_running_loop().create_future()
    fut.set_result(result)
    return fut


def _client() -> LayerPinnedClient:
    """A real, never-connected client built the way the wrapper builds it."""
    client = LayerPinnedClient(StringSession(), 12345, "fakehash", receive_updates=False)
    client._sender.send = MagicMock(side_effect=lambda *a, **k: _done())
    return client


def _sent(client: LayerPinnedClient) -> list[object]:
    return [c.args[0] for c in client._sender.send.call_args_list]


def _assert_layer_request(req: object) -> None:
    assert isinstance(req, functions.InvokeWithLayerRequest)
    assert req.layer == LAYER
    # receive_updates=False is mirrored, exactly as Telethon's connect() does.
    assert isinstance(req.query, functions.InvokeWithoutUpdatesRequest)
    init = req.query.query
    assert isinstance(init, functions.InitConnectionRequest)
    assert init.api_id == 12345
    assert isinstance(init.query, functions.help.GetConfigRequest)


# ---------------------------------------------------------------------------
# The failure itself, from real bytes
# ---------------------------------------------------------------------------


class TestTheFailure:
    def test_new_layer_user_is_unreadable_by_installed_telethon(self) -> None:
        """If a Telethon upgrade ever learns this constructor, the fix is still
        needed (the next layer will bring another) but this sample is stale."""
        assert _type_not_found(NEW_LAYER_USER).invalid_constructor_id == 0x31774388


# ---------------------------------------------------------------------------
# Re-declaring the layer
# ---------------------------------------------------------------------------


class TestReconnectRedeclaresLayer:
    async def test_layer_is_sent_before_telethons_own_post_reconnect_request(self) -> None:
        client = _client()
        order: list[str] = []
        client._sender.send.side_effect = lambda *a, **k: (order.append("layer"), _done())[1]
        client.get_me = AsyncMock(side_effect=lambda *a, **k: order.append("get_me"))

        await client._handle_auto_reconnect()

        assert order == ["layer", "get_me"]
        (req,) = _sent(client)
        _assert_layer_request(req)

    async def test_a_failed_redeclare_does_not_kill_the_reconnect_task(self) -> None:
        client = _client()
        client._sender.send.side_effect = ConnectionError("gone again")
        client.get_me = AsyncMock()

        await client._handle_auto_reconnect()  # must not raise

        client.get_me.assert_awaited_once()

    async def test_shared_init_request_is_left_untouched(self) -> None:
        """Telethon reassigns ``_init_request.query`` and serializes lazily;
        mutating it could corrupt a concurrent connect/export."""
        client = _client()
        sentinel = object()
        client._init_request.query = sentinel

        await client.pin_layer()

        assert client._init_request.query is sentinel


class TestUnparseableAnswer:
    async def test_redeclares_on_the_failing_sender_and_reraises(self, monkeypatch) -> None:
        client = _client()
        other_dc = MagicMock()
        other_dc.send = MagicMock(side_effect=lambda *a, **k: _done())
        err = _type_not_found(NEW_LAYER_USER)
        monkeypatch.setattr(TelegramClient, "_call", AsyncMock(side_effect=err))

        with pytest.raises(TypeNotFoundError):
            await client._call(other_dc, functions.users.GetUsersRequest([]))

        (req,) = [c.args[0] for c in other_dc.send.call_args_list]
        _assert_layer_request(req)
        client._sender.send.assert_not_called()

    async def test_other_errors_pass_through_without_redeclare(self, monkeypatch) -> None:
        client = _client()
        monkeypatch.setattr(TelegramClient, "_call", AsyncMock(side_effect=ValueError("nope")))

        with pytest.raises(ValueError):
            await client._call(client._sender, functions.users.GetUsersRequest([]))

        client._sender.send.assert_not_called()


# ---------------------------------------------------------------------------
# The private Telethon hooks this rests on
# ---------------------------------------------------------------------------


class TestTelethonHooksStillExist:
    """If a Telethon upgrade renames these, the fix silently stops working —
    fail here instead."""

    async def test_sender_calls_our_hook_after_reconnect(self) -> None:
        client = LayerPinnedClient(StringSession(), 12345, "fakehash", receive_updates=False)
        callback = client._sender._auto_reconnect_callback
        assert callback.__func__ is LayerPinnedClient._handle_auto_reconnect

    def test_reconnect_resets_the_session(self) -> None:
        """The reason the layer is lost: a fresh MTProto session per reconnect.
        If Telethon stops doing this the hook is harmless but worth revisiting."""
        from telethon.network.mtprotosender import MTProtoSender

        src = inspect.getsource(MTProtoSender._reconnect)
        assert "self._state.reset()" in src
        assert "_auto_reconnect_callback" in src

    def test_call_signature(self) -> None:
        params = list(inspect.signature(TelegramClient._call).parameters)
        assert params == ["self", "sender", "request", "ordered", "flood_sleep_threshold"]

    async def test_init_request_and_no_updates_flag(self) -> None:
        client = LayerPinnedClient(StringSession(), 12345, "fakehash", receive_updates=False)
        assert isinstance(client._init_request, functions.InitConnectionRequest)
        assert client._no_updates is True


# ---------------------------------------------------------------------------
# Wrapper: reads retry once, writes never
# ---------------------------------------------------------------------------


def _wrapper(tc: MagicMock) -> TelegramClientWrapper:
    w = TelegramClientWrapper(Config(app_id=1, api_hash="h", session_path=Path("/tmp/test/session")))
    w._client = tc
    return w


class TestWrapperRetry:
    async def test_wrapper_builds_the_layer_pinned_client(self) -> None:
        from unittest.mock import patch

        w = _wrapper(MagicMock())
        built = MagicMock()
        built.connect = AsyncMock()
        built.is_user_authorized = AsyncMock(return_value=True)
        with patch("tg_mcp.client.LayerPinnedClient", return_value=built) as cls:
            await w.connect()
        cls.assert_called_once()

    async def test_get_me_retries_once_on_new_layer_user(self) -> None:
        me = MagicMock(id=1, first_name="Max", last_name="Top", username="q0tik", phone="1")
        tc = MagicMock()
        tc.get_me = AsyncMock(side_effect=[_type_not_found(NEW_LAYER_USER), me])

        info = await _wrapper(tc).get_me()

        assert info.username == "q0tik"
        assert tc.get_me.await_count == 2

    async def test_get_dialogs_retries_once_on_new_layer_dialog(self) -> None:
        dialog = MagicMock(id=7, unread_count=0, is_user=True, is_group=False, is_channel=False, message=None, date=None)
        dialog.name = "Someone"
        dialog.entity = MagicMock(username="someone")
        tc = MagicMock()
        tc.get_dialogs = AsyncMock(side_effect=[TypeNotFoundError(NEW_LAYER_DIALOG_ID, b""), [dialog]])

        result = await _wrapper(tc).get_dialogs(limit=5)

        assert [d.id for d in result] == [7]

    async def test_a_second_failure_is_not_retried_forever(self) -> None:
        tc = MagicMock()
        tc.get_dialogs = AsyncMock(side_effect=TypeNotFoundError(NEW_LAYER_DIALOG_ID, b""))

        with pytest.raises(TypeNotFoundError):
            await _wrapper(tc).get_dialogs()
        assert tc.get_dialogs.await_count == 2

    async def test_username_resolution_retries_but_the_send_does_not(self) -> None:
        """tg_send username=…: resolving the user is a read and is retried; the
        send itself ran on Telegram's side and must never be repeated."""
        entity = MagicMock()
        tc = MagicMock()
        tc.get_entity = AsyncMock(side_effect=[_type_not_found(NEW_LAYER_USER), entity])
        tc.send_message = AsyncMock(side_effect=TypeNotFoundError(0x31774388, b""))

        with pytest.raises(TypeNotFoundError):
            await _wrapper(tc).send_message("hi", username="someone")

        assert tc.get_entity.await_count == 2
        tc.send_message.assert_awaited_once()

    async def test_dialog_id_layer_error_is_not_reported_as_missing_dialog(self) -> None:
        tc = MagicMock()
        tc.get_entity = AsyncMock(side_effect=[TypeNotFoundError(0x31774388, b""), MagicMock()])
        tc.get_messages = AsyncMock(return_value=[])

        assert await _wrapper(tc).get_messages(dialog_id=42, limit=1) == []
        assert tc.get_entity.await_count == 2
