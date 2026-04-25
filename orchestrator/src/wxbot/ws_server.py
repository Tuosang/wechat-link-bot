"""WebSocket server that accepts the companion APK connection.

Implements the wire protocol defined in ``docs/PROTOCOL.md``:

- Server side of ``ws://<host>:<port>/``
- Single active client (latest connection wins; older connection is closed).
- First inbound frame on a connection MUST be a ``hello`` event.  We validate
  ``auth_token`` and reply with a synthetic ``hello.ack`` response.
- After authentication, inbound events are dispatched to an async callback.
- Outbound requests (``ping``, ``open_chat``, ``get_clipboard``) are sent via
  :py:meth:`WsServer.send_request` which returns the matched response.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import structlog
import websockets
from websockets.asyncio.server import ServerConnection, serve

from . import __version__

log = structlog.get_logger(__name__)

EventCallback = Callable[[dict[str, Any]], Awaitable[None]]

# Default round-trip timeout for outbound requests, in seconds.
DEFAULT_REQUEST_TIMEOUT = 10.0


def _now_ms() -> int:
    return int(time.time() * 1000)


def _new_id() -> str:
    return str(uuid.uuid4())


class WsServer:
    """WebSocket server that owns the single active APK connection."""

    def __init__(self, host: str, port: int, auth_token: str) -> None:
        self._host = host
        self._port = port
        self._auth_token = auth_token

        self._client: ServerConnection | None = None
        self._client_lock = asyncio.Lock()
        self._started_at_ms = _now_ms()

        self._event_handler: EventCallback | None = None

        # id -> Future[response_data]; populated by send_request, resolved when
        # the client returns a matching response frame.
        self._pending: dict[str, asyncio.Future[dict[str, Any] | None]] = {}

        self._server: Any = None
        self._serve_task: asyncio.Task[None] | None = None

    # ---------------------------------------------------------------- lifecycle

    def set_event_handler(self, handler: EventCallback) -> None:
        """Register the async callback invoked for every authenticated event."""
        self._event_handler = handler

    async def start(self) -> None:
        """Start serving. Returns once the listening socket is bound."""
        self._server = await serve(self._on_connection, self._host, self._port)
        log.info("ws_server.started", host=self._host, port=self._port)

    async def serve_forever(self) -> None:
        """Block until the server is closed."""
        if self._server is None:
            raise RuntimeError("WsServer.start() must be called before serve_forever()")
        await self._server.wait_closed()

    async def stop(self) -> None:
        """Stop accepting new connections and close the active one."""
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        async with self._client_lock:
            if self._client is not None:
                await self._client.close()
                self._client = None
        # Cancel any in-flight requests.
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(ConnectionError("server stopping"))
        self._pending.clear()

    # --------------------------------------------------------------- connection

    async def _on_connection(self, ws: ServerConnection) -> None:
        peer = getattr(ws, "remote_address", None)
        log.info("ws.connect", peer=str(peer))

        # Step 1: expect hello as the first inbound frame.
        try:
            authed = await self._authenticate(ws)
        except Exception as exc:
            log.warning("ws.hello_failed", error=str(exc), peer=str(peer))
            await self._safe_close(ws)
            return
        if not authed:
            await self._safe_close(ws)
            return

        # Step 2: install as the current client (kicking the previous one).
        async with self._client_lock:
            old = self._client
            self._client = ws
        if old is not None and old is not ws:
            log.info("ws.replacing_old_client")
            await self._safe_close(old)

        # Step 3: read messages until the connection drops.
        try:
            async for raw in ws:
                await self._on_message(ws, raw)
        except websockets.exceptions.ConnectionClosed:
            pass
        except Exception as exc:
            log.exception("ws.read_loop_error", error=str(exc))
        finally:
            async with self._client_lock:
                if self._client is ws:
                    self._client = None
            log.info("ws.disconnect", peer=str(peer))

    async def _authenticate(self, ws: ServerConnection) -> bool:
        """Read the first frame, validate it as ``hello``, send ack, return ok."""
        # We deliberately do NOT use a timeout here: the APK sends hello
        # immediately on connect.  If it hangs, the TCP keepalive / OS will
        # eventually drop us.
        raw = await ws.recv()
        msg = self._parse(raw)
        if msg is None:
            return False

        if msg.get("type") != "event" or msg.get("kind") != "hello":
            log.warning("ws.first_frame_not_hello", got=msg.get("kind"))
            return False

        data = msg.get("data") or {}
        token = data.get("auth_token")
        hello_id = msg.get("id") or _new_id()

        if token != self._auth_token:
            log.warning("ws.auth_failed", peer_token_present=bool(token))
            await self._send(
                ws,
                {
                    "id": hello_id,
                    "type": "response",
                    "ok": False,
                    "ts_ms": _now_ms(),
                    "error": {"code": "auth_failed", "message": "auth_token mismatch"},
                },
            )
            return False

        # ack
        await self._send(
            ws,
            {
                "id": hello_id,
                "type": "response",
                "ok": True,
                "ts_ms": _now_ms(),
                "data": {"server_version": __version__},
            },
        )
        log.info(
            "ws.authenticated",
            apk_version=data.get("apk_version"),
            device_model=data.get("device_model"),
            android_version=data.get("android_version"),
        )
        return True

    async def _on_message(self, ws: ServerConnection, raw: str | bytes) -> None:
        msg = self._parse(raw)
        if msg is None:
            return

        mtype = msg.get("type")
        if mtype == "event":
            await self._dispatch_event(msg)
        elif mtype == "response":
            self._resolve_response(msg)
        elif mtype == "request":
            # The protocol does not currently define APK→Mac requests; log and
            # return a graceful error so the client knows we saw it.
            cmd = msg.get("cmd")
            log.warning("ws.unexpected_request_from_client", cmd=cmd)
            await self._send(
                ws,
                {
                    "id": msg.get("id") or _new_id(),
                    "type": "response",
                    "ok": False,
                    "ts_ms": _now_ms(),
                    "error": {
                        "code": "internal",
                        "message": f"server does not implement request '{cmd}'",
                    },
                },
            )
        else:
            log.warning("ws.unknown_message_type", type=mtype)

    async def _dispatch_event(self, msg: dict[str, Any]) -> None:
        kind = msg.get("kind")
        if kind == "hello":
            # Re-hello mid-session: ack again but nothing else.
            log.info("ws.rehello")
            return
        if self._event_handler is None:
            log.debug("ws.event_no_handler", kind=kind)
            return
        try:
            await self._event_handler(msg)
        except Exception:
            log.exception("ws.event_handler_error", kind=kind)

    def _resolve_response(self, msg: dict[str, Any]) -> None:
        rid = msg.get("id")
        if not rid:
            log.warning("ws.response_missing_id")
            return
        fut = self._pending.pop(rid, None)
        if fut is None:
            log.debug("ws.response_unmatched", id=rid)
            return
        if fut.done():
            return
        if msg.get("ok"):
            fut.set_result(msg.get("data"))
        else:
            err = msg.get("error") or {}
            fut.set_exception(
                RpcError(
                    code=str(err.get("code", "unknown")),
                    message=str(err.get("message", "")),
                )
            )

    # ----------------------------------------------------------------- outbound

    async def send_request(
        self,
        cmd: str,
        args: dict[str, Any] | None = None,
        *,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
    ) -> dict[str, Any] | None:
        """Send a request to the active APK and await its response.

        Raises :class:`NotConnectedError` if no client is connected,
        :class:`asyncio.TimeoutError` on timeout, and :class:`RpcError` if
        the client returns ``ok=false``.
        """
        async with self._client_lock:
            ws = self._client
        if ws is None:
            raise NotConnectedError("no APK client connected")

        rid = _new_id()
        envelope = {
            "id": rid,
            "type": "request",
            "cmd": cmd,
            "ts_ms": _now_ms(),
            "args": args or {},
        }
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any] | None] = loop.create_future()
        self._pending[rid] = fut
        try:
            await self._send(ws, envelope)
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            self._pending.pop(rid, None)
            raise
        except websockets.exceptions.ConnectionClosed as exc:
            self._pending.pop(rid, None)
            raise NotConnectedError("connection closed mid-request") from exc

    @property
    def uptime_ms(self) -> int:
        return _now_ms() - self._started_at_ms

    @property
    def is_connected(self) -> bool:
        return self._client is not None

    # -------------------------------------------------------------------- utils

    @staticmethod
    def _parse(raw: str | bytes) -> dict[str, Any] | None:
        if isinstance(raw, bytes):
            try:
                raw = raw.decode("utf-8")
            except UnicodeDecodeError:
                log.warning("ws.frame_not_utf8")
                return None
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError as exc:
            log.warning("ws.bad_json", error=str(exc))
            return None
        if not isinstance(obj, dict):
            log.warning("ws.frame_not_object", type=type(obj).__name__)
            return None
        return obj

    @staticmethod
    async def _send(ws: ServerConnection, envelope: dict[str, Any]) -> None:
        await ws.send(json.dumps(envelope, ensure_ascii=False))

    @staticmethod
    async def _safe_close(ws: ServerConnection) -> None:
        try:
            await ws.close()
        except Exception:
            pass


class RpcError(Exception):
    """The APK returned an ``ok=false`` response for a request."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class NotConnectedError(Exception):
    """No APK client is currently connected."""
