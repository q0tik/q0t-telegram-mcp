"""Keep every MTProto session on the TL layer the installed Telethon understands.

Telegram serializes its answers in the layer the *session* asked for with
``invokeWithLayer(initConnection(...))``. A session that never asked gets the
server's own newest layer — one no released Telethon may know yet.

Telethon asks exactly once, in ``TelegramClient.connect()``. Its background
auto-reconnect (``MTProtoSender._reconnect``) then calls ``self._state.reset()``,
which starts a **new** MTProto session, and never asks again. From that moment
every answer comes in the server's layer and fails to parse with
``TypeNotFoundError``: the ``User`` constructor of a layer newer than the one
installed (``0x31774388`` against Telethon 1.46's ``0xb1b8cc83``), a newer
``Dialog``, and so on. Bumping Telethon only moves the gap — Telegram rolls a
new layer out before any library ships it — which is why 0.11.x upgrades kept
"fixing" this and it kept coming back.

:class:`LayerPinnedClient` closes the gap the way ``connect()`` would: it sends
``invokeWithLayer(LAYER, initConnection(help.getConfig))`` on the new session
right after Telethon reconnects, and again on any sender whose answer failed to
parse. ``LAYER`` is Telethon's own, so a Telethon upgrade carries the fix along
unchanged.
"""

from __future__ import annotations

import copy
import logging
from typing import Any

from telethon import TelegramClient
from telethon.errors import TypeNotFoundError
from telethon.tl import functions
from telethon.tl.alltlobjects import LAYER

log = logging.getLogger(__name__)


class LayerPinnedClient(TelegramClient):
    """A :class:`TelegramClient` that re-declares its layer on every new session.

    Two private Telethon hooks are overridden, both pinned by tests against the
    installed Telethon so an upgrade that renames them fails loudly:

    - ``_handle_auto_reconnect``: the coroutine ``MTProtoSender`` schedules once
      a background reconnect has succeeded.
    - ``_call``: the single funnel every ``client(request)`` goes through,
      including requests on borrowed senders of other DCs.
    """

    def _layer_request(self) -> Any:
        """``invokeWithLayer(LAYER, initConnection(help.getConfig))`` for this client.

        A shallow copy of Telethon's own ``_init_request`` so the device/app
        fields stay exactly what ``connect()`` sent — and so the shared object,
        whose ``query`` Telethon reassigns and serializes lazily, is not touched.
        """
        init = copy.copy(self._init_request)
        init.query = functions.help.GetConfigRequest()
        req: Any = init
        if getattr(self, "_no_updates", False):
            req = functions.InvokeWithoutUpdatesRequest(req)
        return functions.InvokeWithLayerRequest(LAYER, req)

    async def pin_layer(self, sender: Any = None) -> None:
        """Declare ``LAYER`` on *sender*'s current session (the main one by default).

        Sent straight to the sender, not through ``self(...)``: that path is
        ``_call``, which calls back here on a parse failure.
        """
        await (sender or self._sender).send(self._layer_request())

    async def _handle_auto_reconnect(self) -> None:
        try:
            await self.pin_layer()
            log.info("Re-declared TL layer %d after reconnect", LAYER)
        except Exception as e:  # never let the hook kill the reconnect task
            log.warning("Could not re-declare TL layer %d after reconnect: %s: %s", LAYER, type(e).__name__, e)
        await super()._handle_auto_reconnect()

    async def _call(self, sender: Any, request: Any, ordered: bool = False, flood_sleep_threshold: Any = None) -> Any:
        try:
            return await super()._call(sender, request, ordered, flood_sleep_threshold)
        except TypeNotFoundError as e:
            # A constructor we cannot read means this session is on a layer we
            # did not ask for. Re-declare ours so the next request parses, and
            # still fail this one: the request did run on Telegram's side, so
            # repeating it here could send a message twice. Read-only callers
            # retry on their own (TelegramClientWrapper._retry_read).
            log.warning("Unknown TL constructor %08x; re-declaring layer %d", e.invalid_constructor_id, LAYER)
            try:
                await self.pin_layer(sender)
            except Exception as pin_error:
                log.warning("Could not re-declare TL layer %d: %s", LAYER, pin_error)
            raise
