"""Bitunix Futures WebSocket client.

Public : wss://fapi.bitunix.com/public/
Private: wss://fapi.bitunix.com/private/   (login required)

Protocol details verified against the official guide:
* ``login`` uses seconds for ``timestamp`` and the shorter signature
  ``SHA256(SHA256(nonce + timestamp + api_key) + secret_key)``.
* keepalive is an application-level ``{"op":"ping","ping":<seconds>}`` and the
  server answers ``{"op":"pong", ...}``.
* subscriptions are ``{"op":"subscribe","args":[{"ch":...,"symbol":...}]}``.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import random
import string
import time
from typing import Any, Awaitable, Callable

import websockets
from websockets.exceptions import ConnectionClosed

from config import Config

log = logging.getLogger(__name__)

MessageHandler = Callable[[dict[str, Any]], Any | Awaitable[Any]]
ReconnectHandler = Callable[[], Any | Awaitable[Any]]


def ws_sign(api_key: str, secret_key: str) -> dict[str, Any]:
    nonce = "".join(random.choices(string.ascii_letters + string.digits, k=32))
    timestamp = str(int(time.time()))
    digest = hashlib.sha256((nonce + timestamp + api_key).encode()).hexdigest()
    sign = hashlib.sha256((digest + secret_key).encode()).hexdigest()
    return {
        "apiKey": api_key,
        "timestamp": int(timestamp),
        "nonce": nonce,
        "sign": sign,
    }


class BitunixWebSocket:
    def __init__(
        self,
        url: str,
        cfg: Config,
        *,
        private: bool,
        on_message: MessageHandler,
        on_reconnect: ReconnectHandler | None = None,
        name: str = "ws",
    ):
        self.url = url
        self.cfg = cfg
        self.private = private
        self.on_message = on_message
        self.on_reconnect = on_reconnect
        self.name = name

        self._ws: Any = None
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._send_lock = asyncio.Lock()
        self._subscriptions: dict[str, dict[str, Any]] = {}
        self._login_ok = asyncio.Event()
        self._last_pong = time.monotonic()
        self._had_connection = False

    # -- lifecycle ---------------------------------------------------------
    async def start(self) -> None:
        if self._task is None:
            self._stop.clear()
            self._task = asyncio.create_task(self._run(), name=f"bitunix-{self.name}")

    async def stop(self) -> None:
        self._stop.set()
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    # -- subscriptions -----------------------------------------------------
    @staticmethod
    def _key(item: dict[str, Any]) -> str:
        return f"{item.get('ch')}:{item.get('symbol', '')}"

    async def subscribe(self, items: list[dict[str, Any]]) -> None:
        new_items = []
        for item in items:
            key = self._key(item)
            if key not in self._subscriptions:
                self._subscriptions[key] = item
                new_items.append(item)
        if (
            new_items
            and self._ws is not None
            and (not self.private or self._login_ok.is_set())
        ):
            await self._send({"op": "subscribe", "args": new_items})

    async def unsubscribe(self, items: list[dict[str, Any]]) -> None:
        removed = []
        for item in items:
            if self._subscriptions.pop(self._key(item), None) is not None:
                removed.append(item)
        if removed and self._ws is not None:
            await self._send({"op": "unsubscribe", "args": removed})

    async def subscribe_private(self) -> None:
        await self.subscribe(
            [{"ch": ch} for ch in ("balance", "position", "order", "tpsl")]
        )

    async def set_public_symbol(self, symbol: str) -> None:
        """Track the active symbol with depth + 5m/15m klines."""
        desired = [
            {"ch": "depth_book5", "symbol": symbol},
            {"ch": "market_kline_5min", "symbol": symbol},
            {"ch": "market_kline_15min", "symbol": symbol},
        ]
        desired_keys = {self._key(item) for item in desired}
        old = [
            item
            for key, item in self._subscriptions.items()
            if key.split(":", 1)[0]
            in {"depth_book5", "market_kline_5min", "market_kline_15min"}
            and key not in desired_keys
        ]
        if old:
            await self.unsubscribe(old)
        await self.subscribe(desired)

    # -- wire --------------------------------------------------------------
    async def _send(self, payload: dict[str, Any]) -> None:
        ws = self._ws
        if ws is None:
            return
        async with self._send_lock:
            await ws.send(json.dumps(payload, separators=(",", ":")))

    async def _resubscribe(self) -> None:
        if self._subscriptions:
            await self._send(
                {"op": "subscribe", "args": list(self._subscriptions.values())}
            )

    async def _send_login(self) -> None:
        if not self.cfg.has_credentials:
            log.warning("%s: private socket requested without credentials", self.name)
            return
        self._login_ok.clear()
        await self._send(
            {"op": "login", "args": [ws_sign(self.cfg.api_key, self.cfg.secret_key)]}
        )

    async def _ping_loop(self) -> None:
        interval = max(1, self.cfg.ws_ping_interval_seconds)
        while True:
            await asyncio.sleep(interval)
            if time.monotonic() - self._last_pong > interval * 3:
                log.warning("%s: pong timeout, forcing reconnect", self.name)
                if self._ws is not None:
                    await self._ws.close()
                return
            await self._send({"op": "ping", "ping": int(time.time())})

    async def _dispatch(self, message: dict[str, Any]) -> None:
        try:
            result = self.on_message(message)
            if inspect.isawaitable(result):
                await result
        except Exception:
            log.exception("%s: message handler failed", self.name)

    async def _recv_loop(self, ws: Any) -> None:
        async for raw in ws:
            try:
                message = json.loads(raw)
            except ValueError:
                log.debug("%s: non-JSON frame %r", self.name, raw[:200])
                continue
            if not isinstance(message, dict):
                continue
            op = message.get("op")
            if op == "pong" or (op == "ping" and "pong" in message):
                self._last_pong = time.monotonic()
                continue
            if op == "connect":
                if self.private:
                    await self._send_login()
                else:
                    await self._resubscribe()
                    await self._after_connection()
                continue
            if op == "login":
                code = message.get("code", 0)
                if code in (0, None):
                    self._login_ok.set()
                    await self._resubscribe()
                    await self._after_connection()
                else:
                    log.error("%s: login failed: %s", self.name, message)
                continue
            if op in {"subscribe", "unsubscribe"}:
                log.debug("%s: %s ack %s", self.name, op, message.get("args", message))
                continue
            if message.get("ch"):
                await self._dispatch(message)

    async def _after_connection(self) -> None:
        self._last_pong = time.monotonic()
        if self._had_connection and self.on_reconnect is not None:
            try:
                result = self.on_reconnect()
                if inspect.isawaitable(result):
                    await result
            except Exception:
                log.exception("%s: reconnect handler failed", self.name)
        self._had_connection = True
        log.info("%s: connected and subscribed", self.name)

    async def _run(self) -> None:
        attempt = 0
        while not self._stop.is_set():
            ws = None
            ping_task: asyncio.Task[None] | None = None
            connected_at: float | None = None
            try:
                ws = await websockets.connect(
                    self.url,
                    ping_interval=None,
                    close_timeout=5,
                    max_size=2**23,
                )
                connected_at = time.monotonic()
                self._ws = ws
                ping_task = asyncio.create_task(self._ping_loop())
                await self._recv_loop(ws)
            except asyncio.CancelledError:
                raise
            except (ConnectionClosed, OSError, asyncio.TimeoutError) as exc:
                log.warning("%s: connection lost: %s", self.name, exc)
            except Exception as exc:
                log.warning("%s: websocket error: %s", self.name, exc)
            finally:
                self._ws = None
                if ping_task is not None:
                    ping_task.cancel()
                    try:
                        await ping_task
                    except (asyncio.CancelledError, Exception):
                        pass
                if ws is not None:
                    try:
                        await ws.close()
                    except Exception:
                        pass
                if connected_at is not None and time.monotonic() - connected_at > 60:
                    attempt = 0

            if self._stop.is_set():
                break
            delay = min(
                self.cfg.ws_max_backoff_seconds,
                (2 ** attempt) + random.random(),
            )
            attempt += 1
            log.info("%s: reconnecting in %.1fs", self.name, delay)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
