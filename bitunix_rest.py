"""Async REST client for the Bitunix Futures API.

Every path, parameter name and enum used here is taken from the official
Bitunix Futures API reference. The signing algorithm is the documented
double-SHA256 scheme:

    digest = SHA256(nonce + timestamp + api_key + query_params + body)
    sign   = SHA256(digest + secret_key)

`query_params` is the sorted query string concatenated as ``keyvalue`` with no
separators and no URL encoding, and ``body`` is the compact JSON body.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from typing import Any, Mapping
from urllib.parse import urlencode

import httpx

from config import Config


# --------------------------------------------------------------------------
# Verified endpoint paths (REST)
# --------------------------------------------------------------------------
TRADING_PAIRS = "/api/v1/futures/market/trading_pairs"
TICKERS = "/api/v1/futures/market/tickers"
DEPTH = "/api/v1/futures/market/depth"
KLINE = "/api/v1/futures/market/kline"

ACCOUNT = "/api/v1/futures/account"
CHANGE_LEVERAGE = "/api/v1/futures/account/change_leverage"
CHANGE_MARGIN_MODE = "/api/v1/futures/account/change_margin_mode"
GET_LEVERAGE_MARGIN_MODE = "/api/v1/futures/account/get_leverage_margin_mode"

PENDING_POSITIONS = "/api/v1/futures/position/get_pending_positions"
POSITION_TIERS = "/api/v1/futures/position/get_position_tiers"

PLACE_ORDER = "/api/v1/futures/trade/place_order"
PENDING_ORDERS = "/api/v1/futures/trade/get_pending_orders"
FLASH_CLOSE_POSITION = "/api/v1/futures/trade/flash_close_position"

TPSL_POSITION_PLACE = "/api/v1/futures/tpsl/position/place_order"
TPSL_PENDING = "/api/v1/futures/tpsl/get_pending_orders"


class BitunixError(RuntimeError):
    """Base error for this client."""


class BitunixAuthError(BitunixError):
    """Credentials are missing or rejected locally."""


class BitunixAPIError(BitunixError):
    """The exchange answered with a non-zero envelope ``code``."""

    def __init__(self, code: int, msg: str, path: str):
        super().__init__(f"Bitunix API error {code} on {path}: {msg}")
        self.code = code
        self.msg = msg
        self.path = path


# --------------------------------------------------------------------------
# Signing helpers (kept public so they can be unit-tested)
# --------------------------------------------------------------------------
def make_nonce() -> str:
    return uuid.uuid4().hex  # 32 chars, well under the 64-char limit


def make_timestamp() -> str:
    return str(int(time.time() * 1000))


def sort_params(params: Mapping[str, Any] | None) -> str:
    """Sorted ``keyvalue`` concatenation, no separators, no URL encoding."""
    if not params:
        return ""
    return "".join(f"{key}{value}" for key, value in sorted(params.items()))


def generate_signature(
    api_key: str,
    secret_key: str,
    nonce: str,
    timestamp: str,
    query_params: str = "",
    body: str = "",
) -> str:
    digest = hashlib.sha256(
        (nonce + timestamp + api_key + query_params + body).encode()
    ).hexdigest()
    return hashlib.sha256((digest + secret_key).encode()).hexdigest()


def auth_headers(
    api_key: str,
    secret_key: str,
    query_params: str = "",
    body: str = "",
) -> dict[str, str]:
    nonce = make_nonce()
    timestamp = make_timestamp()
    return {
        "api-key": api_key,
        "sign": generate_signature(api_key, secret_key, nonce, timestamp, query_params, body),
        "nonce": nonce,
        "timestamp": timestamp,
    }


def mask(value: str, keep: int = 4) -> str:
    if not value:
        return ""
    if len(value) <= keep * 2:
        return value[:keep] + "..."
    return value[:keep] + "..." + value[-keep:]


def envelope_data(payload: Any, path: str) -> Any:
    if not isinstance(payload, dict):
        raise BitunixAPIError(-1, f"unexpected response: {payload!r}", path)
    try:
        code = int(payload.get("code", -1))
    except (TypeError, ValueError):
        code = -1
    if code != 0:
        raise BitunixAPIError(code, str(payload.get("msg", "")), path)
    return payload.get("data")


class BitunixREST:
    """Small, dependency-light async client for the endpoints used by the bot."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.base_url = cfg.rest_base_url
        self._client: httpx.AsyncClient | None = None
        self._semaphore = asyncio.Semaphore(4)

    # -- lifecycle ---------------------------------------------------------
    async def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self.cfg.http_timeout_seconds,
                headers={"Accept": "application/json"},
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # -- core request ------------------------------------------------------
    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
        private: bool = False,
    ) -> Any:
        method = method.upper()
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        query = sort_params(clean_params)
        body_str = "" if body is None else json.dumps(body, separators=(",", ":"))

        headers: dict[str, str] = {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if private:
            if not self.cfg.has_credentials:
                raise BitunixAuthError(
                    f"{path} is private but BITUNIX_API_KEY / BITUNIX_SECRET_KEY are not set"
                )
            headers.update(
                auth_headers(
                    self.cfg.api_key, self.cfg.secret_key, query_params=query, body=body_str
                )
            )

        url = self.base_url + path
        if clean_params:
            url += "?" + urlencode(sorted(clean_params.items()))

        client = await self._http()
        async with self._semaphore:
            try:
                response = await client.request(
                    method,
                    url,
                    content=body_str.encode() if body is not None else None,
                    headers=headers,
                )
            except httpx.HTTPError as exc:
                raise BitunixError(f"network error on {path}: {exc}") from exc

        try:
            payload = response.json()
        except ValueError as exc:
            raise BitunixError(
                f"non-JSON response from {path} ({response.status_code}): {response.text[:300]}"
            ) from exc
        return envelope_data(payload, path)

    def signed_preview(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build exactly what would be sent, without sending it.

        The signature is truncated in the preview; the body is byte-for-byte
        what the live request would carry.
        """
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        query = sort_params(clean_params)
        body_str = "" if body is None else json.dumps(body, separators=(",", ":"))
        headers = (
            auth_headers(
                self.cfg.api_key, self.cfg.secret_key, query_params=query, body=body_str
            )
            if self.cfg.has_credentials
            else {}
        )
        shown_headers = dict(headers)
        if "api-key" in shown_headers:
            shown_headers["api-key"] = mask(shown_headers["api-key"])
        if "sign" in shown_headers:
            shown_headers["sign"] = shown_headers["sign"][:12] + "..."
        return {
            "method": method.upper(),
            "path": path,
            "query": query,
            "url_query": urlencode(sorted(clean_params.items())) if clean_params else "",
            "body": body_str,
            "headers": shown_headers,
        }

    # -- market data -------------------------------------------------------
    async def get_trading_pairs(self, symbols: list[str] | None = None) -> Any:
        params = {"symbols": ",".join(symbols)} if symbols else None
        return await self.request("GET", TRADING_PAIRS, params=params)

    async def get_tickers(self, symbols: list[str] | None = None) -> Any:
        params = {"symbols": ",".join(symbols)} if symbols else None
        return await self.request("GET", TICKERS, params=params)

    async def get_depth(self, symbol: str, limit: str = "5") -> Any:
        return await self.request("GET", DEPTH, params={"symbol": symbol, "limit": limit})

    async def get_klines(
        self,
        symbol: str,
        interval: str,
        limit: int = 100,
        end_time: int | None = None,
        kline_type: str = "LAST_PRICE",
    ) -> Any:
        params: dict[str, Any] = {
            "symbol": symbol,
            "interval": interval,
            "limit": limit,
            "type": kline_type,
        }
        if end_time is not None:
            params["endTime"] = end_time
        return await self.request("GET", KLINE, params=params)

    # -- account -----------------------------------------------------------
    async def get_single_account(self) -> Any:
        return await self.request(
            "GET", ACCOUNT, params={"marginCoin": self.cfg.margin_coin}, private=True
        )

    async def change_leverage(self, symbol: str, leverage: int) -> Any:
        return await self.request(
            "POST",
            CHANGE_LEVERAGE,
            body={
                "marginCoin": self.cfg.margin_coin,
                "symbol": symbol,
                "leverage": int(leverage),
            },
            private=True,
        )

    async def change_margin_mode(self, symbol: str, margin_mode: str) -> Any:
        return await self.request(
            "POST",
            CHANGE_MARGIN_MODE,
            body={
                "marginMode": margin_mode,
                "symbol": symbol,
                "marginCoin": self.cfg.margin_coin,
            },
            private=True,
        )

    async def get_leverage_margin_mode(self, symbol: str) -> Any:
        return await self.request(
            "GET",
            GET_LEVERAGE_MARGIN_MODE,
            params={"symbol": symbol, "marginCoin": self.cfg.margin_coin},
            private=True,
        )

    # -- positions ---------------------------------------------------------
    async def get_pending_positions(self, symbol: str | None = None) -> Any:
        params = {"symbol": symbol} if symbol else None
        return await self.request("GET", PENDING_POSITIONS, params=params, private=True)

    async def get_position_tiers(self, symbol: str) -> Any:
        return await self.request(
            "GET", POSITION_TIERS, params={"symbol": symbol}, private=True
        )

    # -- orders ------------------------------------------------------------
    async def place_order(self, order: Mapping[str, Any]) -> Any:
        return await self.request("POST", PLACE_ORDER, body=order, private=True)

    async def get_pending_orders(self, symbol: str | None = None) -> Any:
        params = {"symbol": symbol} if symbol else None
        return await self.request("GET", PENDING_ORDERS, params=params, private=True)

    async def flash_close_position(self, position_id: str) -> Any:
        return await self.request(
            "POST",
            FLASH_CLOSE_POSITION,
            body={"positionId": position_id},
            private=True,
        )

    # -- TP/SL -------------------------------------------------------------
    async def place_position_tpsl(
        self,
        symbol: str,
        position_id: str,
        *,
        tp_price: str | None = None,
        tp_stop_type: str = "MARK_PRICE",
        sl_price: str | None = None,
        sl_stop_type: str = "MARK_PRICE",
    ) -> Any:
        body: dict[str, Any] = {"symbol": symbol, "positionId": position_id}
        if tp_price is not None:
            body.update({"tpPrice": tp_price, "tpStopType": tp_stop_type})
        if sl_price is not None:
            body.update({"slPrice": sl_price, "slStopType": sl_stop_type})
        return await self.request("POST", TPSL_POSITION_PLACE, body=body, private=True)

    async def get_pending_tpsl(self, symbol: str | None = None) -> Any:
        params = {"symbol": symbol} if symbol else None
        return await self.request("GET", TPSL_PENDING, params=params, private=True)
