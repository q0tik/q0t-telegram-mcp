from __future__ import annotations

import asyncio
import functools
import os
import sys
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any, TypeVar

import telethon.utils
from telethon.errors import (
    AuthKeyError,
    ChannelInvalidError,
    ChannelPrivateError,
    ChannelsTooMuchError,
    FloodPremiumWaitError,
    FloodWaitError,
    InviteRequestSentError,
    TypeNotFoundError,
    UnauthorizedError,
    UserBannedInChannelError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
)
from telethon.errors.common import AuthKeyNotFound
from telethon.tl import types
from telethon.tl.functions.account import UpdateNotifySettingsRequest
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import (
    GetDialogFiltersRequest,
    SendReactionRequest,
    UpdateDialogFilterRequest,
)
from telethon.tl.functions.updates import GetStateRequest
from telethon.tl.types import ReactionEmoji

from .config import Config
from .folders import (
    ALL_FLAGS,
    EMPTY_FOLDER_MESSAGE,
    INCLUSION_FLAGS,
    KIND_DEFAULT,
    KIND_SHARED,
    check_title,
    filter_kind,
    filter_title,
    has_any_source,
    merge_peers,
    next_free_id,
    parse_chat_ref,
    patched_filter,
    peer_ids,
    peer_key,
    shared_folder_message,
    subtract_peers,
    title_value,
    to_folder,
    would_empty_message,
)
from .layer import LayerPinnedClient
from .media import expand_paths, group_for_albums, missing_files
from .models import Button, Dialog, Folder, Message, Reaction, UserInfo


class AuthLostError(RuntimeError):
    """The session is no longer authorized and reconnecting cannot fix it.

    Raised by :meth:`TelegramClientWrapper.ensure_connected` once Telegram has
    answered with one of :data:`AUTH_LOSS_ERRORS` (the session was terminated
    from another device, the auth key was revoked or duplicated). Only a fresh
    ``q0t-telegram-mcp auth`` brings it back.
    """


class PartialSendError(RuntimeError):
    """Some albums reached Telegram before a later one failed.

    Raised only by :meth:`TelegramClientWrapper.send_files`, so the caller can
    report what was actually delivered instead of a bare error that implies
    nothing was sent.
    """

    def __init__(self, message: str, message_ids: list[int]) -> None:
        super().__init__(message)
        self.message_ids = message_ids


def _sent_ids(sent: Any) -> list[int]:
    """Collect message IDs from Telethon's send_file result.

    A list of files comes back as a list of messages, but a mocked or
    single-item result may be one message, so both shapes are accepted.
    """
    messages = sent if isinstance(sent, (list, tuple)) else [sent]
    return [mid for mid in (getattr(m, "id", None) for m in messages) if mid is not None]


def _classify_button(b) -> Button:
    """Classify one Telethon MessageButton by its underlying TL type.

    Only ``callback`` buttons can be pressed via tg_click. Everything else is
    labelled honestly so callers do not aim tg_click at a target that cannot
    respond: ``url``/``webview`` carry a link to open, and ``reply`` is a bottom
    keyboard that only sends its own text back.
    """
    # Since Telethon 1.46 (layer with KeyboardButton/KeyboardInlineButton) the
    # button kind lives in ``raw.type`` (ButtonType* / InlineButtonType*), not
    # in the class of the button itself.
    raw = getattr(b, "button", None)
    btype = getattr(raw, "type", None)
    if isinstance(btype, (types.InlineButtonTypeUrl, types.InlineButtonTypeUrlAuth)):
        return Button(text=b.text, kind="url", url=btype.url)
    if isinstance(btype, (types.InlineButtonTypeWebView, types.ButtonTypeSimpleWebView)):
        return Button(text=b.text, kind="webview", url=btype.url)
    if isinstance(btype, types.InlineButtonTypeCallback):
        return Button(text=b.text, kind="callback")
    if isinstance(raw, types.KeyboardButton) and isinstance(btype, types.ButtonTypeDefault):
        return Button(text=b.text, kind="reply")
    # Fall back to duck-typing so unknown//future TL button types still degrade
    # usefully rather than all collapsing into "other".
    url = getattr(b, "url", None)
    if url:
        return Button(text=b.text, kind="url", url=url)
    if getattr(b, "data", None) is not None:
        return Button(text=b.text, kind="callback")
    return Button(text=b.text, kind="other")


def _extract_buttons(message) -> list[list[Button]] | None:
    """Map a Telethon message's keyboard to nested Button rows."""
    rows = getattr(message, "buttons", None)
    if not rows:
        return None
    return [[_classify_button(b) for b in row] for row in rows]


def _extract_reactions(message) -> list[Reaction] | None:
    """Map a Telethon message's reactions to Reaction buckets, newest API shapes included."""
    reactions = getattr(message, "reactions", None)
    results = getattr(reactions, "results", None) if reactions else None
    if not results:
        return None
    out: list[Reaction] = []
    for rc in results:
        # chosen_order is an index, so 0 means "my first reaction" — check for
        # None explicitly rather than truthiness.
        chosen = getattr(rc, "chosen_order", None) is not None
        r = rc.reaction
        if isinstance(r, types.ReactionEmoji):
            out.append(Reaction(kind="emoji", count=rc.count, chosen=chosen, emoji=r.emoticon))
        elif isinstance(r, types.ReactionCustomEmoji):
            out.append(
                Reaction(kind="custom", count=rc.count, chosen=chosen, custom_emoji_id=r.document_id)
            )
        elif isinstance(r, types.ReactionPaid):
            out.append(Reaction(kind="paid", count=rc.count, chosen=chosen))
        else:
            out.append(Reaction(kind="other", count=rc.count, chosen=chosen))
    return out


def _pm(parse_mode: str | None) -> str | None:
    """Normalize a public parse_mode value to what Telethon expects."""
    if parse_mode is None:
        return "md"
    p = parse_mode.strip().lower()
    if p in ("none", "plain", ""):
        return None
    if p == "html":
        return "html"
    return "md"  # markdown / md / anything else


def _describe_media(message) -> str | None:
    """Return a short human-readable descriptor of a message's media, or None."""
    if getattr(message, "photo", None):
        return "photo"
    if getattr(message, "voice", None):
        return "voice"
    if getattr(message, "video_note", None):
        return "video_note"
    if getattr(message, "gif", None):
        return "gif"
    if getattr(message, "video", None):
        return "video"
    if getattr(message, "audio", None):
        return "audio"
    if getattr(message, "sticker", None):
        return "sticker"
    document = getattr(message, "document", None)
    if document:
        name = None
        for attr in getattr(document, "attributes", []):
            if hasattr(attr, "file_name"):
                name = attr.file_name
        return f"document: {name}" if name else "document"
    if getattr(message, "poll", None):
        return "poll"
    if getattr(message, "contact", None):
        return "contact"
    if getattr(message, "geo", None):
        return "geo"
    if getattr(message, "web_preview", None):
        return "webpage"
    return None


#: Seconds Telethon sleeps between reconnect attempts. With unlimited retries
#: this is the only thing pacing the loop while the network is gone (a closed
#: laptop lid fails each attempt instantly with ENETUNREACH), so it trades how
#: soon a woken machine is back against how much stderr a night of sleep writes.
RETRY_DELAY_SECONDS = 5

#: Upper bound on the reconnect a tool call performs when it finds the client
#: dead. The Telethon client retries forever, so without this a call made with
#: no network would hang instead of answering with an error.
RECONNECT_TIMEOUT_SECONDS = 30

#: Values of :meth:`TelegramClientWrapper.connection_state`.
CONNECTED = "connected"
RECONNECTING = "reconnecting"
DISCONNECTED = "disconnected"
UNAUTHORIZED = "unauthorized"

#: Errors that mean the *session* is gone, not the network: SESSION_REVOKED and
#: AUTH_KEY_UNREGISTERED are UnauthorizedError (401), AUTH_KEY_DUPLICATED is an
#: AuthKeyError (406), and AuthKeyNotFound is the transport-level 404 for a key
#: the server has forgotten. Reconnecting succeeds after all of them — MTProto
#: does not care — and every request after it fails again.
AUTH_LOSS_ERRORS: tuple[type[BaseException], ...] = (
    UnauthorizedError,
    AuthKeyError,
    AuthKeyNotFound,
)

#: Most chats one :meth:`TelegramClientWrapper.join_channels` call takes. Each
#: chat is paced :data:`JOIN_PAUSE_SECONDS` apart, so a full batch already runs
#: about a minute; a longer one risks the MCP client timing out and losing the
#: result of joins that did happen.
MAX_JOIN_PER_CALL = 20

#: Seconds between consecutive chats in one join batch. Joining in a burst is
#: what gets an account flood-limited, or flagged as a spam bot.
JOIN_PAUSE_SECONDS = 3

#: How long one join batch will sit out Telegram's FloodWait in total. A wait
#: that would take the batch past it stops the batch instead: the rest is
#: reported ``not_attempted`` with Telegram's ``retry_after``.
MAX_JOIN_FLOOD_WAIT_SECONDS = 300

#: ``mute_until`` that means "forever" — the largest 32-bit timestamp, which is
#: what Telegram's own apps send for "Disable notifications".
MUTE_FOREVER = 2**31 - 1

#: Folder ID of the Archive in ``folders.editPeerFolders``; 0 is the main list.
ARCHIVE_FOLDER_ID = 1

_TELEGRAM_HOSTS = ("t.me/", "telegram.me/", "telegram.dog/")


class _JoinRefused(Exception):
    """A chat that cannot be joined, known before or after resolving it; ``str()`` is the reason."""


def _public_handle(raw: str) -> str:
    """Reduce a chat reference to the bare public username it names.

    Accepts ``name``, ``@name`` and ``t.me/name`` links (with or without a
    scheme, and a trailing post number). Invite links are refused: they name a
    private chat, which ``channels.joinChannel`` cannot join.

    Raises:
        _JoinRefused: If *raw* is empty or is an invite link.
    """
    text = raw.strip()
    for scheme in ("https://", "http://"):
        if text.lower().startswith(scheme):
            text = text[len(scheme):]
    for host in _TELEGRAM_HOSTS:
        if text.lower().startswith(host):
            text = text[len(host):]
            break
    text = text.lstrip("@").split("?", 1)[0]
    if text.startswith("+") or text.lower().startswith("joinchat/"):
        raise _JoinRefused("invite link to a private chat; only public @handles can be joined")
    text = text.split("/", 1)[0]
    if not text:
        raise _JoinRefused("empty chat handle")
    return text


def _short_error(exc: BaseException) -> str:
    """One line, bounded: a per-chat reason must not flood the result."""
    text = " ".join(str(exc).split())[:200]
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _join_failure(exc: BaseException) -> str:
    """Why one chat could not be joined, in words a caller can act on."""
    if isinstance(exc, _JoinRefused):
        return str(exc)
    if isinstance(exc, (ValueError, UsernameNotOccupiedError, ChannelInvalidError)):
        return "not found: no public chat has this username"
    if isinstance(exc, UsernameInvalidError):
        return "invalid username"
    if isinstance(exc, ChannelPrivateError):
        return "private, or the account is banned from it"
    if isinstance(exc, UserBannedInChannelError):
        return "the account is banned in this chat"
    if isinstance(exc, InviteRequestSentError):
        return "join request sent; an admin has to approve it"
    return _short_error(exc)


class _FloodStop(Exception):
    """Telegram asked for a wait longer than the batch may still spend."""

    def __init__(self, seconds: int) -> None:
        super().__init__(f"flood wait of {seconds}s")
        self.seconds = seconds


#: Sleep used by join batches; a module attribute so tests can stub it without
#: replacing asyncio.sleep for the whole event loop.
_sleep = asyncio.sleep


_R = TypeVar("_R")


def _retry_read(fn: Callable[..., Awaitable[_R]]) -> Callable[..., Awaitable[_R]]:
    """Run a read-only method once more if Telegram's answer did not parse.

    A ``TypeNotFoundError`` means the session drifted onto a TL layer newer than
    Telethon's; :class:`~tg_mcp.layer.LayerPinnedClient` has re-declared the
    right one by the time the error reaches here, so a second attempt parses.
    Only for methods that change nothing on Telegram — repeating a write would
    repeat its effect, since the request itself did go through.
    """

    @functools.wraps(fn)
    async def again_once(self: Any, *args: Any, **kwargs: Any) -> _R:
        try:
            return await fn(self, *args, **kwargs)
        except TypeNotFoundError:
            print(f"{fn.__name__}: unparseable answer, retrying on the re-declared layer", file=sys.stderr)
            return await fn(self, *args, **kwargs)

    return again_once


class TelegramClientWrapper:
    """Async wrapper around :class:`telethon.TelegramClient`.

    Provides the subset of Telegram operations needed by the MCP tools.
    The underlying Telethon client is created lazily on :meth:`connect`.
    """

    def __init__(self, config: Config) -> None:
        self._config = config
        self._client: LayerPinnedClient | None = None
        # Several tool calls can find the client dead at the same instant; only
        # one of them should reconnect, the rest wait for it.
        self._reconnect_lock = asyncio.Lock()
        # Sticky: once Telegram says the session is gone it stays gone for the
        # life of this process. Telethon's own record of it (_updates_error) is
        # reset by the next connect(), so it is copied here before that.
        self._auth_error: BaseException | None = None

    async def connect(self) -> None:
        """Open a connection to Telegram and verify the session is authorized.

        Raises:
            RuntimeError: If no valid session exists. Run
                ``q0t-telegram-mcp auth --phone <phone>`` to authenticate first.
        """
        # LayerPinnedClient: Telethon's auto-reconnect opens a new MTProto
        # session without re-declaring the TL layer, and Telegram then answers
        # in its own newest layer — TypeNotFoundError on User/Dialog/... until
        # restart. The subclass re-declares it; see tg_mcp.layer.
        #
        # receive_updates=False: this MCP is strictly request/response and never
        # consumes the update stream, so Telethon need not fetch or deserialize
        # the update difference.
        #
        # connection_retries=-1: Telethon's default is 5, after which its
        # background reconnect gives up, marks the client disconnected for good
        # and every later request fails with "Cannot send requests while
        # disconnected". A long-lived daemon on a laptop loses the network on
        # every lid close, so 5 attempts lasted seconds. Negative means
        # unlimited (telethon.helpers.retry_range), for both the initial connect
        # and the auto-reconnect loop (MTProtoSender._connect / _reconnect).
        # The cost: connecting with no network waits for it instead of failing.
        self._client = LayerPinnedClient(
            str(self._config.session_path),
            self._config.app_id,
            self._config.api_hash,
            receive_updates=False,
            connection_retries=-1,
            retry_delay=RETRY_DELAY_SECONDS,
            auto_reconnect=True,
        )
        await self._client.connect()
        if not await self._client.is_user_authorized():
            raise RuntimeError(
                "Not authorized. Run: q0t-telegram-mcp auth --phone <phone>"
            )

    async def disconnect(self) -> None:
        """Close the Telegram connection. Safe to call even if not connected."""
        if self._client is not None:
            await self._client.disconnect()

    def connection_state(self) -> str:
        """Return :data:`CONNECTED`, :data:`RECONNECTING`, or :data:`DISCONNECTED`.

        ``TelegramClient.is_connected()`` alone is not enough: it reports the
        *user's intent* (``MTProtoSender._user_connected``), which stays True for
        the whole of a background reconnect while no request can get through.
        The transport check is what tells "up" from "trying". It is a private
        Telethon method, read defensively so a future rename degrades to the
        coarser answer rather than an exception in ``/health``.
        """
        if self.auth_error() is not None:
            return UNAUTHORIZED
        client = self._client
        if client is None or not client.is_connected():
            return DISCONNECTED
        transport_up = getattr(getattr(client, "_sender", None), "_transport_connected", None)
        if callable(transport_up) and not transport_up():
            return RECONNECTING
        return CONNECTED

    def auth_error(self) -> BaseException | None:
        """The error that showed this session is no longer authorized, or None.

        Two sources. Ours: a check after reconnecting. Telethon's: its update
        loop polls ``getDifference`` and, on a 401/406 from it, records the
        error in ``_updates_error`` and **calls disconnect() itself** — the
        locally initiated "Disconnecting from …" with nothing reconnecting
        afterwards. That private attribute is read defensively; a rename only
        delays detection until the next reconnect check.
        """
        if self._auth_error is None and self._client is not None:
            err = getattr(self._client, "_updates_error", None)
            if isinstance(err, AUTH_LOSS_ERRORS):
                self._auth_error = err
        return self._auth_error

    async def _verify_authorized(self) -> None:
        """Make one request that needs a logged-in account.

        ``is_user_authorized()`` cannot be used for this: Telethon caches its
        first answer for the life of the client, so it keeps saying True after
        the session has been revoked.
        """
        try:
            await self._client(GetStateRequest())
        except AUTH_LOSS_ERRORS as e:
            self._auth_error = e
            raise AuthLostError(f"Telegram session is no longer authorized: {type(e).__name__}") from e

    async def ensure_connected(self) -> bool:
        """Reconnect if Telethon has given up on the connection.

        With unlimited retries Telethon should never give up on a network
        outage, but it still does on some errors (an auth key the server no
        longer knows, an unexpected failure) — and then stays down until
        someone calls ``connect()``. This is that someone, called before every
        tool call. A reconnect already in progress in the background is left
        alone: requests queue behind it.

        Returns:
            True if a reconnect was performed, False if none was needed.

        A disconnect caused by losing the session is not reconnected: Telethon
        would connect fine and every request would fail again. That raises
        :class:`AuthLostError` instead, and so does a reconnect after which the
        account turns out to be logged out.

        Raises:
            AuthLostError: If the session is no longer authorized.
            ConnectionError: If the reconnect does not finish within
                :data:`RECONNECT_TIMEOUT_SECONDS`.
        """
        client = self._client
        lost = self.auth_error()
        if lost is not None:
            raise AuthLostError(f"Telegram session is no longer authorized: {type(lost).__name__}")
        if client is None or client.is_connected():
            return False
        async with self._reconnect_lock:
            if client.is_connected():  # another caller got there first
                return False
            print("Telegram client is disconnected; reconnecting before the call", file=sys.stderr)
            try:
                await asyncio.wait_for(client.connect(), RECONNECT_TIMEOUT_SECONDS)
                await asyncio.wait_for(self._verify_authorized(), RECONNECT_TIMEOUT_SECONDS)
            except TimeoutError:
                # A cancelled connect can leave a half-open connection behind;
                # close it so the next attempt starts clean.
                await client.disconnect()
                raise ConnectionError(
                    f"Telegram is unreachable: reconnect did not finish in {RECONNECT_TIMEOUT_SECONDS}s"
                ) from None
            return True

    async def is_authorized(self) -> bool:
        """Return True if the current session is authorized with Telegram."""
        return await self._client.is_user_authorized()

    @_retry_read
    async def get_me(self) -> UserInfo:
        """Return information about the currently authenticated account."""
        me = await self._client.get_me()
        return UserInfo(
            id=me.id,
            first_name=me.first_name,
            last_name=me.last_name,
            username=me.username,
            phone=me.phone,
        )

    @_retry_read
    async def get_dialogs(
        self,
        unread_only: bool = False,
        limit: int = 20,
        offset: int = 0,
    ) -> list[Dialog]:
        """Return a paginated list of dialogs (chats, groups, channels).

        Args:
            unread_only: When True, only return dialogs that have unread messages.
            limit: Maximum number of dialogs to return.
            offset: Number of dialogs to skip (for pagination).
        """
        dialogs = await self._client.get_dialogs(limit=None)
        if unread_only:
            dialogs = [d for d in dialogs if d.unread_count > 0]
        dialogs = dialogs[offset : offset + limit]
        return [
            Dialog(
                id=d.id,
                name=d.name,
                username=getattr(d.entity, "username", None),
                unread_count=d.unread_count,
                is_user=d.is_user,
                is_group=d.is_group,
                is_channel=d.is_channel,
                last_message=d.message.text if d.message else None,
                date=d.date.isoformat() if d.date else None,
            )
            for d in dialogs
        ]

    async def _to_message(self, m, chat_id: int | None = None, chat_name: str | None = None) -> Message:
        """Convert a Telethon message into the Message model (with buttons/media)."""
        sender = await m.get_sender()
        sender_name: str | None = None
        if sender is not None:
            sender_name = telethon.utils.get_display_name(sender) or None
        return Message(
            id=m.id,
            date=m.date.isoformat(),
            text=m.text,
            out=bool(m.out),
            sender=sender_name,
            buttons=_extract_buttons(m),
            media=_describe_media(m),
            chat_id=chat_id,
            chat_name=chat_name,
            reply_to=getattr(m, "reply_to_msg_id", None),
            reactions=_extract_reactions(m),
        )

    @_retry_read
    async def get_messages(
        self,
        dialog_id: int | None = None,
        username: str | None = None,
        name: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> list[Message]:
        """Return messages from a dialog, newest first.

        Args:
            dialog_id: Numeric Telegram ID from tg_dialogs. Most reliable.
            username: Telegram @handle (leading @ optional).
            name: Dialog display name. Least reliable; resolved by scanning dialogs.
            limit: Maximum number of messages to return.
            offset: Number of messages to skip (for pagination).

        Raises:
            ValueError: If no dialog matching the provided selector can be found.
        """
        entity = await self._resolve_entity(dialog_id=dialog_id, username=username, name=name)
        msgs = await self._client.get_messages(entity, limit=limit, add_offset=offset)
        return [await self._to_message(m) for m in msgs]

    async def send_message(
        self,
        text: str,
        dialog_id: int | None = None,
        username: str | None = None,
        name: str | None = None,
        reply_to: int | None = None,
        parse_mode: str | None = "markdown",
    ) -> int | None:
        """Send a text message to a dialog.

        Args:
            text: Message body to send.
            dialog_id: Numeric Telegram ID from tg_dialogs. Most reliable.
            username: Telegram @handle (leading @ optional).
            name: Dialog display name. Least reliable; resolved by scanning dialogs.
            reply_to: Message ID to reply to.
            parse_mode: Text formatting: "markdown" (default), "html", or "none".

        Returns:
            The ID of the sent message, so callers can edit/delete/click it
            without re-fetching the dialog and guessing which one is theirs.

        Raises:
            ValueError: If no dialog matching the provided selector can be found.
        """
        entity = await self._resolve_entity(dialog_id=dialog_id, username=username, name=name)
        sent = await self._client.send_message(
            entity, text, reply_to=reply_to, parse_mode=_pm(parse_mode)
        )
        return getattr(sent, "id", None)

    async def send_files(
        self,
        file_paths: list[str],
        dialog_id: int | None = None,
        username: str | None = None,
        name: str | None = None,
        caption: str | None = None,
    ) -> list[int]:
        """Send one or more files to a dialog as album(s).

        Files of one media class travel as a single album; a list mixing
        classes is split by :func:`media.group_for_albums`, because Telegram
        rejects an album holding, say, a photo and a PDF. Telethon chunks each
        group by ten on its own.

        Args:
            file_paths: Local filesystem paths. One path is still a list.
            dialog_id: Numeric Telegram ID from tg_dialogs. Most reliable.
            username: Telegram @handle (leading @ optional).
            name: Dialog display name. Least reliable; resolved by scanning dialogs.
            caption: Optional text caption. Attached to the first album only,
                the way Telegram captions a group of photos once.

        Returns:
            The IDs of every message sent, in the order they were sent.

        Raises:
            ValueError: If file_paths is empty, if any path is not a file, or
                if no dialog matching the provided selector can be found.
            PartialSendError: If a later album fails after earlier ones were
                delivered. Carries the IDs of what did get through.
        """
        if not file_paths:
            raise ValueError("file_paths must contain at least one path")
        paths = expand_paths(file_paths)
        missing = missing_files(paths)
        if missing:
            raise ValueError(f"File(s) not found: {', '.join(missing)}")

        entity = await self._resolve_entity(dialog_id=dialog_id, username=username, name=name)
        message_ids: list[int] = []
        for index, group in enumerate(group_for_albums(paths)):
            try:
                sent = await self._client.send_file(
                    entity, group, caption=caption if index == 0 else None
                )
            except Exception as e:
                if message_ids:
                    raise PartialSendError(
                        f"{type(e).__name__}: {e}", message_ids=message_ids
                    ) from e
                raise
            message_ids.extend(_sent_ids(sent))
        return message_ids

    async def forward_message(
        self,
        from_dialog_id: int | None = None,
        from_username: str | None = None,
        from_name: str | None = None,
        to_dialog_id: int | None = None,
        to_username: str | None = None,
        to_name: str | None = None,
        message_id: int = 0,
    ) -> None:
        """Forward a message from one dialog to another.

        Args:
            from_dialog_id: Source dialog numeric ID.
            from_username: Source dialog @handle.
            from_name: Source dialog display name.
            to_dialog_id: Destination dialog numeric ID.
            to_username: Destination dialog @handle.
            to_name: Destination dialog display name.
            message_id: ID of the message to forward.

        Raises:
            ValueError: If source or destination dialog cannot be found.
        """
        from_entity = await self._resolve_entity(
            dialog_id=from_dialog_id, username=from_username, name=from_name
        )
        to_entity = await self._resolve_entity(
            dialog_id=to_dialog_id, username=to_username, name=to_name
        )
        await self._client.forward_messages(to_entity, message_id, from_entity)

    async def mark_read(
        self,
        dialog_id: int | None = None,
        username: str | None = None,
        name: str | None = None,
    ) -> None:
        """Mark all messages in a dialog as read.

        Args:
            dialog_id: Numeric Telegram ID from tg_dialogs. Most reliable.
            username: Telegram @handle (leading @ optional).
            name: Dialog display name. Least reliable; resolved by scanning dialogs.

        Raises:
            ValueError: If no dialog matching the provided selector can be found.
        """
        entity = await self._resolve_entity(dialog_id=dialog_id, username=username, name=name)
        await self._client.send_read_acknowledge(entity)

    async def react(
        self,
        dialog_id: int | None = None,
        username: str | None = None,
        name: str | None = None,
        message_id: int = 0,
        emoji: str = "",
        big: bool = False,
        remove: bool = False,
    ) -> None:
        """React to a message with an emoji or remove the reaction.

        Args:
            dialog_id: Numeric Telegram ID from tg_dialogs. Most reliable.
            username: Telegram @handle (leading @ optional).
            name: Dialog display name. Least reliable; resolved by scanning dialogs.
            message_id: ID of the message to react to.
            emoji: Single unicode emoji, e.g. '👍'. Ignored when remove=True.
            big: Play a big/animated reaction.
            remove: Remove the reaction instead of adding one.

        Raises:
            ValueError: If no dialog matching the provided selector can be found.
        """
        entity = await self._resolve_entity(dialog_id=dialog_id, username=username, name=name)
        # Telethon has no TelegramClient.send_reaction; reactions go through the raw
        # TL request. An empty reaction list is how Telegram spells "remove mine".
        reaction = [] if remove else [ReactionEmoji(emoticon=emoji)]
        await self._client(
            SendReactionRequest(peer=entity, msg_id=message_id, reaction=reaction, big=big)
        )

    async def click_button(
        self,
        dialog_id: int | None = None,
        username: str | None = None,
        name: str | None = None,
        message_id: int = 0,
        text: str = "",
        row: int | None = None,
        col: int | None = None,
    ) -> dict:
        """Press an inline keyboard button on a bot message by its visible label.

        Args:
            dialog_id: Numeric Telegram ID from tg_dialogs. Most reliable.
            username: Telegram @handle (leading @ optional).
            name: Dialog display name. Least reliable; resolved by scanning dialogs.
            message_id: ID of the bot message whose inline keyboard to click.
            text: Visible label of the button to press.
            row: Row index to disambiguate duplicate labels.
            col: Column index to disambiguate duplicate labels.

        Returns:
            For callback buttons: {"answer": str | None, "alert": bool, "message": Message | None}.
            For URL buttons: {"answer": None, "alert": False, "url": str, "message": Message}.

        Raises:
            ValueError: If the dialog/message cannot be found, has no inline
                buttons, or no button matches the given text/row/col.
        """
        entity = await self._resolve_entity(dialog_id=dialog_id, username=username, name=name)
        message = await self._client.get_messages(entity, ids=message_id)
        if message is None:
            raise ValueError(f"Message not found: id={message_id}")
        rows = message.buttons
        if not rows:
            raise ValueError(f"Message {message_id} has no inline buttons")
        target = None
        labels: list[str] = []
        for i, brow in enumerate(rows):
            for j, b in enumerate(brow):
                labels.append(b.text)
                if b.text == text and (row is None or row == i) and (col is None or col == j):
                    target = (i, j, b)
                    break
            if target is not None:
                break
        if target is None:
            raise ValueError(f"Button not found: {text}. Available: {labels}")
        i, j, btn = target
        info = _classify_button(btn)
        if info.kind in ("url", "webview"):
            return {"answer": None, "alert": False, "url": info.url,
                    "message": await self._to_message(message)}
        if info.kind != "callback":
            # Pressing these via message.click() is a silent no-op, which the
            # caller cannot distinguish from "the bot stayed quiet". Say so.
            raise ValueError(
                f"Button {text!r} is not clickable (kind={info.kind}); "
                "only callback buttons can be pressed"
            )
        answer = await message.click(i, j)
        updated = await self._client.get_messages(entity, ids=message_id)
        return {
            "answer": getattr(answer, "message", None),
            "alert": bool(getattr(answer, "alert", False)),
            "message": await self._to_message(updated) if updated else None,
        }

    async def delete(
        self,
        dialog_id: int | None = None,
        username: str | None = None,
        name: str | None = None,
        message_ids: list[int] | None = None,
        revoke: bool = True,
    ) -> int:
        """Delete one or more messages from a dialog.

        Args:
            dialog_id: Numeric Telegram ID from tg_dialogs. Most reliable.
            username: Telegram @handle (leading @ optional).
            name: Dialog display name. Least reliable; resolved by scanning dialogs.
            message_ids: List of message IDs to delete.
            revoke: Delete for everyone (default) or just for self (False).

        Returns:
            The number of messages deleted.

        Raises:
            ValueError: If no dialog matching the provided selector can be found.
        """
        entity = await self._resolve_entity(dialog_id=dialog_id, username=username, name=name)
        ids = message_ids or []
        await self._client.delete_messages(entity, ids, revoke=revoke)
        return len(ids)

    async def edit_message(
        self,
        dialog_id: int | None = None,
        username: str | None = None,
        name: str | None = None,
        message_id: int = 0,
        text: str = "",
        parse_mode: str | None = "markdown",
    ) -> None:
        """Edit one of your own sent messages.

        Args:
            dialog_id: Numeric Telegram ID from tg_dialogs. Most reliable.
            username: Telegram @handle (leading @ optional).
            name: Dialog display name. Least reliable; resolved by scanning dialogs.
            message_id: ID of the message to edit.
            text: New message text.
            parse_mode: Text formatting: "markdown" (default), "html", or "none".

        Raises:
            ValueError: If no dialog matching the provided selector can be found.
        """
        entity = await self._resolve_entity(dialog_id=dialog_id, username=username, name=name)
        await self._client.edit_message(entity, message_id, text, parse_mode=_pm(parse_mode))

    @_retry_read
    async def search(
        self,
        query: str,
        dialog_id: int | None = None,
        username: str | None = None,
        name: str | None = None,
        limit: int = 20,
    ) -> list[Message]:
        """Search messages by text, globally or within a single dialog.

        Args:
            query: Text to search for.
            dialog_id: Numeric Telegram ID from tg_dialogs. Most reliable.
            username: Telegram @handle (leading @ optional).
            name: Dialog display name. Least reliable; resolved by scanning dialogs.
            limit: Maximum number of results to return.

        When none of dialog_id/username/name is given, searches across all
        dialogs. Otherwise, restricts the search to the resolved dialog.

        Raises:
            ValueError: If a dialog selector is given but no matching dialog
                can be found.
        """
        if dialog_id is None and username is None and name is None:
            msgs = await self._client.get_messages(None, search=query, limit=limit)
        else:
            entity = await self._resolve_entity(dialog_id=dialog_id, username=username, name=name)
            msgs = await self._client.get_messages(entity, search=query, limit=limit)
        results: list[Message] = []
        for m in msgs:
            chat = await m.get_chat()
            chat_id = getattr(chat, "id", None)
            chat_name = telethon.utils.get_display_name(chat) or None if chat else None
            results.append(await self._to_message(m, chat_id=chat_id, chat_name=chat_name))
        return results

    @_retry_read
    async def download_media(
        self,
        dialog_id: int | None = None,
        username: str | None = None,
        name: str | None = None,
        message_id: int = 0,
        dest_dir: str | None = None,
    ) -> dict:
        """Download a message's media (photo/voice/document/…) to disk.

        Args:
            dialog_id: Numeric Telegram ID from tg_dialogs. Most reliable.
            username: Telegram @handle (leading @ optional).
            name: Dialog display name. Least reliable; resolved by scanning dialogs.
            message_id: ID of the message whose media to download.
            dest_dir: Directory to save into. Defaults to <cwd>/.telegram-mcp/downloads/.

        Returns:
            {"path": str | None, "media": str | None, "size": int}

        Raises:
            ValueError: If no dialog matching the provided selector can be found,
                or the message has no downloadable media.
        """
        entity = await self._resolve_entity(dialog_id=dialog_id, username=username, name=name)
        message = await self._client.get_messages(entity, ids=message_id)
        if message is None or not getattr(message, "media", None):
            raise ValueError(f"Message {message_id} has no downloadable media")
        dest = Path(dest_dir) if dest_dir else (Path.cwd() / ".telegram-mcp" / "downloads")
        dest.mkdir(parents=True, exist_ok=True)
        path = await self._client.download_media(message, file=str(dest))
        size = os.path.getsize(path) if path else 0
        return {"path": str(Path(path).resolve()) if path else None,
                "media": _describe_media(message), "size": size}

    async def join_channels(
        self,
        chats: Sequence[str],
        mute: bool = True,
        archive: bool = True,
    ) -> list[dict[str, Any]]:
        """Join public channels and supergroups, one result per chat, in order.

        Each result has ``chat`` (as given) and ``status``:

        * ``joined`` — newly joined; also ``muted``/``archived`` when asked for,
          with ``mute_error``/``archive_error`` if that step failed. Those
          failures never undo or fail the join.
        * ``already_member`` — the account was in it already. Nothing is
          touched: the owner's own mute and folder choices stand.
        * ``failed`` — with ``reason``. The batch goes on to the next chat.
        * ``not_attempted`` — the batch stopped before this chat: a flood wait
          over the budget (``retry_after`` seconds) or the channel limit.

        Resolved chats also carry ``id`` (same form as tg_dialogs), ``title``
        and ``kind`` (``channel`` or ``supergroup``).

        Chats are paced :data:`JOIN_PAUSE_SECONDS` apart. A FloodWait is sat
        out while the batch's total waiting stays within
        :data:`MAX_JOIN_FLOOD_WAIT_SECONDS`; past that the batch stops.

        Raises:
            ValueError: If more than :data:`MAX_JOIN_PER_CALL` chats are given.
            AuthLostError-class errors (:data:`AUTH_LOSS_ERRORS`) propagate:
                a dead session is not a per-chat failure.
        """
        if len(chats) > MAX_JOIN_PER_CALL:
            raise ValueError(
                f"At most {MAX_JOIN_PER_CALL} chats per call, got {len(chats)}; split the list"
            )
        results: list[dict[str, Any]] = []
        stopped: dict[str, Any] | None = None
        budget = [MAX_JOIN_FLOOD_WAIT_SECONDS]
        for i, raw in enumerate(chats):
            if stopped is not None:
                results.append({"chat": raw, "status": "not_attempted", **stopped})
                continue
            if i:
                await _sleep(JOIN_PAUSE_SECONDS)
            try:
                results.append(await self._join_one(raw, mute=mute, archive=archive, budget=budget))
            except _FloodStop as e:
                stopped = {
                    "reason": f"Telegram flood limit: retry after {e.seconds}s",
                    "retry_after": e.seconds,
                }
                results.append({"chat": raw, "status": "not_attempted", **stopped})
            except ChannelsTooMuchError:
                results.append({
                    "chat": raw, "status": "failed",
                    "reason": "the account is in too many channels and supergroups (Telegram's limit)",
                })
                stopped = {"reason": "stopped: the account is at Telegram's channel limit"}
            except AUTH_LOSS_ERRORS:
                raise
            except Exception as e:
                results.append({"chat": raw, "status": "failed", "reason": _join_failure(e)})
        return results

    async def _join_one(
        self, raw: str, *, mute: bool, archive: bool, budget: list[int]
    ) -> dict[str, Any]:
        """Join one chat; see :meth:`join_channels` for the result shape."""
        handle = _public_handle(raw)
        entity = await self._sit_out_flood(lambda: self._client.get_entity(handle), budget)
        if isinstance(entity, types.ChannelForbidden):
            raise _JoinRefused("private, or the account is banned from it")
        if not isinstance(entity, types.Channel):
            what = "a user or bot" if isinstance(entity, types.User) else "a basic group"
            raise _JoinRefused(f"not a channel or supergroup: @{handle} is {what}")
        result: dict[str, Any] = {
            "chat": raw,
            "id": telethon.utils.get_peer_id(entity),
            "title": entity.title,
            "kind": "supergroup" if entity.megagroup else "channel",
        }
        if not entity.left:
            # Already in it. The owner's mute and folder settings are theirs;
            # a bulk join must not quietly archive a chat they read every day.
            result["status"] = "already_member"
            return result

        await self._sit_out_flood(lambda: self._client(JoinChannelRequest(channel=entity)), budget)
        result["status"] = "joined"
        if mute:
            try:
                await self._client(UpdateNotifySettingsRequest(
                    peer=types.InputNotifyPeer(peer=telethon.utils.get_input_peer(entity)),
                    settings=types.InputPeerNotifySettings(mute_until=MUTE_FOREVER),
                ))
                result["muted"] = True
            except AUTH_LOSS_ERRORS:
                raise
            except Exception as e:
                result["muted"] = False
                result["mute_error"] = _short_error(e)
        if archive:
            try:
                await self._client.edit_folder(entity, ARCHIVE_FOLDER_ID)
                result["archived"] = True
            except AUTH_LOSS_ERRORS:
                raise
            except Exception as e:
                result["archived"] = False
                result["archive_error"] = _short_error(e)
        return result

    @staticmethod
    async def _sit_out_flood(call: Callable[[], Awaitable[_R]], budget: list[int]) -> _R:
        """Run *call*, waiting out FloodWaits while *budget* (seconds, shared) lasts.

        Raises:
            _FloodStop: When Telegram asks for more than the budget has left.
        """
        while True:
            try:
                return await call()
            except (FloodWaitError, FloodPremiumWaitError) as e:
                seconds = int(e.seconds)
                if seconds > budget[0]:
                    raise _FloodStop(seconds) from e
                budget[0] -= max(seconds, 1)  # a 0s wait must still spend budget, or this never ends
                print(f"tg_join: flood wait {seconds}s, sitting it out", file=sys.stderr)
                await _sleep(seconds)

    @_retry_read
    async def get_folders(self, resolve_names: bool = True) -> list[Folder]:
        """Every chat folder on the account, including the "All chats" entry.

        Names are best-effort: a peer the session cannot resolve comes back with
        ``name: None`` rather than failing the listing. ``resolve_names=False``
        skips the lookups entirely, which is the cheap path when the caller only
        needs IDs.
        """
        filters = await self._dialog_filters()
        self_id = (await self._client.get_me()).id
        names = await self._folder_names(filters, self_id) if resolve_names else {}
        return [to_folder(f, names, self_id) for f in filters]

    async def create_folder(
        self,
        title: str,
        emoji: str | None = None,
        chats: Sequence[str] = (),
        **flags: bool | None,
    ) -> tuple[Folder, list[dict[str, str]]]:
        """Create a folder and return it, along with any chats that did not resolve."""
        check_title(title)
        filters = await self._dialog_filters()
        folder_id = next_free_id(getattr(f, "id", None) for f in filters)
        peers, skipped = await self._resolve_peers(chats or ())
        if not has_any_source(len(peers), flags):
            raise ValueError(EMPTY_FOLDER_MESSAGE)
        new = types.DialogFilter(
            id=folder_id,
            title=title_value(title),
            pinned_peers=[],
            include_peers=peers,
            exclude_peers=[],
            emoticon=emoji,
            # TL flags are set-or-absent; sending False and sending nothing are the
            # same bit, so None keeps the request minimal.
            **{name: (True if flags.get(name) else None) for name in ALL_FLAGS},
        )
        await self._client(UpdateDialogFilterRequest(id=folder_id, filter=new))
        return await self._folder_snapshot(folder_id), skipped

    async def delete_folder(
        self,
        folder_id: int | None = None,
        title: str | None = None,
    ) -> tuple[int, str]:
        """Delete a folder. The chats in it are untouched — a folder is a view."""
        f, _ = await self._find_filter(folder_id, title)
        self._require_editable(f)
        deleted_title = filter_title(f)
        await self._client(UpdateDialogFilterRequest(id=f.id, filter=None))
        return f.id, deleted_title

    async def update_folder(
        self,
        folder_id: int | None = None,
        title: str | None = None,
        new_title: str | None = None,
        emoji: str | None = None,
        **flags: bool | None,
    ) -> Folder:
        """Change a folder's name, emoji, or auto-filters. Membership is untouched.

        Every argument is optional and ``None`` means "leave alone". The current
        filter is read and copied rather than rebuilt, so a field this server does
        not model survives the round trip.
        """
        if new_title is not None:
            check_title(new_title)
        f, _ = await self._find_filter(folder_id, title)
        self._require_editable(f)
        changes: dict[str, Any] = {name: flags.get(name) for name in ALL_FLAGS}
        if new_title is not None:
            changes["title"] = title_value(new_title)
        if emoji is not None:
            changes["emoticon"] = emoji
        updated = patched_filter(f, **changes)
        if not has_any_source(
            len(updated.include_peers or []),
            {name: getattr(updated, name, None) for name in INCLUSION_FLAGS},
        ):
            raise ValueError(EMPTY_FOLDER_MESSAGE)
        await self._client(UpdateDialogFilterRequest(id=f.id, filter=updated))
        return await self._folder_snapshot(f.id)

    async def add_folder_chats(
        self,
        chats: Sequence[str],
        folder_id: int | None = None,
        title: str | None = None,
    ) -> tuple[Folder, list[int], list[dict[str, str]]]:
        """Add chats to a folder. Returns the folder, what was added, what was skipped."""
        f, _ = await self._find_filter(folder_id, title)
        self._require_editable(f)
        self_id = (await self._client.get_me()).id
        peers, skipped = await self._resolve_peers(chats)
        if not peers:
            raise ValueError(self._nothing_resolved(skipped))
        before = set(peer_ids(f.include_peers, self_id))
        merged = merge_peers(f.include_peers, peers, self_id)
        added = [i for i in peer_ids(merged, self_id) if i not in before]
        await self._client(
            UpdateDialogFilterRequest(id=f.id, filter=patched_filter(f, include_peers=merged))
        )
        return await self._folder_snapshot(f.id), added, skipped

    async def remove_folder_chats(
        self,
        chats: Sequence[str],
        folder_id: int | None = None,
        title: str | None = None,
    ) -> tuple[Folder, list[int], list[dict[str, str]]]:
        """Remove chats from a folder, from the pinned list as well as the members."""
        f, _ = await self._find_filter(folder_id, title)
        self._require_editable(f)
        self_id = (await self._client.get_me()).id
        peers, skipped = await self._resolve_peers(chats)
        if not peers:
            raise ValueError(self._nothing_resolved(skipped))
        remove_ids = set(peer_ids(peers, self_id))
        before = set(peer_ids(f.include_peers, self_id))
        remaining = subtract_peers(f.include_peers, remove_ids, self_id)
        if not has_any_source(
            len(remaining),
            {name: getattr(f, name, None) for name in INCLUSION_FLAGS},
        ):
            raise ValueError(would_empty_message(filter_title(f)))
        updated = patched_filter(
            f,
            include_peers=remaining,
            pinned_peers=subtract_peers(f.pinned_peers, remove_ids, self_id),
        )
        await self._client(UpdateDialogFilterRequest(id=f.id, filter=updated))
        return await self._folder_snapshot(f.id), sorted(before & remove_ids), skipped

    @staticmethod
    def _nothing_resolved(skipped: list[dict[str, str]]) -> str:
        reasons = "; ".join(s["reason"] for s in skipped) or "no chats given"
        return f"None of the given chats could be resolved: {reasons}"

    @staticmethod
    def _require_editable(f: Any) -> None:
        """Refuse writes to a folder joined from an invite link."""
        if filter_kind(f) == KIND_SHARED:
            raise ValueError(shared_folder_message(filter_title(f)))

    async def _dialog_filters(self) -> list[Any]:
        """The raw TL filter list.

        Layer 227 wraps it in ``messages.DialogFilters``; older layers returned
        the list itself, and a session written by one can still be read by this.
        """
        result = await self._client(GetDialogFiltersRequest())
        filters = getattr(result, "filters", result)
        return list(filters or [])

    async def _folder_names(self, filters: list[Any], self_id: int) -> dict[int, str | None]:
        """Display names for every peer mentioned by *filters*, keyed by marked ID."""
        names: dict[int, str | None] = {}
        for f in filters:
            for attr in ("include_peers", "pinned_peers", "exclude_peers"):
                for peer in getattr(f, attr, None) or []:
                    key = peer_key(peer, self_id)
                    if key is None or key in names:
                        continue
                    try:
                        entity = await self._client.get_entity(peer)
                        names[key] = telethon.utils.get_display_name(entity) or None
                    except Exception:
                        # A peer whose access hash the session never learned. The
                        # ID is still useful; the whole listing is not worth failing.
                        names[key] = None
        return names

    async def _find_filter(
        self,
        folder_id: int | None = None,
        title: str | None = None,
    ) -> tuple[Any, list[Any]]:
        """Locate one editable folder. Priority: folder_id > title.

        "All chats" is never a match: it is a view, not a folder, and there is
        nothing on it to edit.
        """
        filters = await self._dialog_filters()
        editable = [f for f in filters if filter_kind(f) != KIND_DEFAULT]
        if folder_id is not None:
            for f in editable:
                if getattr(f, "id", None) == folder_id:
                    return f, filters
            raise ValueError(f"Folder not found: id={folder_id}")
        if title is not None:
            wanted = title.strip().casefold()
            matches = [f for f in editable if filter_title(f).strip().casefold() == wanted]
            if not matches:
                raise ValueError(f"Folder not found: title={title!r}")
            if len(matches) > 1:
                ids = ", ".join(str(f.id) for f in matches)
                raise ValueError(
                    f"Several folders are named {title!r} (ids: {ids}); use folder_id"
                )
            return matches[0], filters
        raise ValueError("One of folder_id or title must be provided")

    async def _folder_snapshot(self, folder_id: int) -> Folder:
        """Re-read one folder after a write, so callers see what Telegram stored."""
        filters = await self._dialog_filters()
        self_id = (await self._client.get_me()).id
        for f in filters:
            if filter_kind(f) != KIND_DEFAULT and getattr(f, "id", None) == folder_id:
                return to_folder(f, await self._folder_names([f], self_id), self_id)
        raise ValueError(f"Folder not found: id={folder_id}")

    async def _resolve_peers(
        self, chats: Sequence[str]
    ) -> tuple[list[Any], list[dict[str, str]]]:
        """Turn chat references into InputPeers, collecting failures rather than raising.

        One bad name in a list of ten should move the other nine, and say which
        one it dropped.
        """
        peers: list[Any] = []
        skipped: list[dict[str, str]] = []
        for raw in chats:
            try:
                entity = await self._resolve_entity(**parse_chat_ref(raw))
                peers.append(await self._client.get_input_entity(entity))
            except Exception as e:
                skipped.append({"chat": raw, "reason": str(e)})
        return peers, skipped

    @_retry_read
    async def _resolve_entity(
        self,
        dialog_id: int | None = None,
        username: str | None = None,
        name: str | None = None,
    ) -> Any:
        # Priority: dialog_id > username > name
        if dialog_id is not None:
            try:
                return await self._client.get_entity(dialog_id)
            except TypeNotFoundError:
                raise  # a layer mismatch, not a missing dialog: let _retry_read see it
            except Exception:
                raise ValueError(f"Dialog not found: id={dialog_id}")
        if username is not None:
            handle = username.lstrip("@")
            try:
                return await self._client.get_entity(handle)
            except (ValueError, UsernameNotOccupiedError):
                raise ValueError(f"Dialog not found: username={username}")
        if name is not None:
            # The three selectors are advice, not something a caller can be
            # relied on to follow: a model handed "@alice" picks whichever
            # field looks plausible, and `name` looks plausible. Resolving it
            # here costs nothing and removes a failure that depended only on
            # which argument the same handle arrived in.
            wanted = name.strip()
            if wanted.startswith("@"):
                # A leading @ is unambiguous — no display name carries one.
                try:
                    return await self._client.get_entity(wanted.lstrip("@"))
                except (ValueError, UsernameNotOccupiedError):
                    pass  # not a live handle; still try the dialog list below

            # get_entity() does NOT accept display names — scan cached dialogs instead.
            handle = wanted.lstrip("@").casefold()
            by_username = None
            async for dialog in self._client.iter_dialogs():
                # Display name keeps priority: that is what `name` documents.
                if dialog.name == name:
                    return dialog.entity
                if by_username is None and handle:
                    dialog_handle = getattr(dialog, "username", None)
                    if isinstance(dialog_handle, str) and dialog_handle.casefold() == handle:
                        by_username = dialog.entity
            if by_username is not None:
                return by_username
            raise ValueError(f"Dialog not found: name={name}")
        raise ValueError("One of dialog_id, username, or name must be provided")
