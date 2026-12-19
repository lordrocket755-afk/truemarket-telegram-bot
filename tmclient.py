"""Async HTTP client for the True Markets Trading API (https://api.truemarkets.co)."""
from __future__ import annotations

import asyncio
import json
import time
from decimal import Decimal
from typing import Any

import httpx

from tmauth import USER_AGENT, TrueMarketsAuth

BASE_URL = "https://api.truemarkets.co"

ARENA_SYMBOLS = ["NVDAC", "TSLAC", "AAPLC", "MSFTC", "AMZNC", "GOOGLC", "METAC", "PLTRC", "MSTRC", "MUC",
                 "SNDKC", "SPCXC", "ANTC", "AMDC", "HOODC", "SPY", "QQQ", "MSTR", "TSLA", "NVDA"]
LOW_LIQ_SYMBOLS = {"AAPLC", "MSFTC", "AMZNC", "SNDKC", "ANTC", "AMDC", "HOODC", "SPY", "QQQ", "MSTR", "TSLA", "NVDA"}


class TMError(Exception):
    def __init__(self, message: str, status: int | None = None, code: str | None = None, body: Any = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.body = body


class TrueMarketsClient:
    def __init__(self, auth: TrueMarketsAuth | None = None, base_url: str = BASE_URL):
        self.base_url = base_url.rstrip("/")
        self.auth = auth
        self.http = httpx.AsyncClient(timeout=20, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        if auth is not None and auth._client is None:
            auth._client = self.http
            auth._owns_client = False
        self._catalog: list[dict] | None = None
        self._catalog_at = 0.0
        self._price_cache: dict[str, tuple[float, dict]] = {}
        self._lock = asyncio.Lock()

    async def close(self) -> None:
        await self.http.aclose()

    @property
    def has_key(self) -> bool:
        return self.auth is not None

    # ---------- low level ----------
    async def _request(self, method: str, path: str, *, auth: bool = False, params: dict | None = None,
                       json_body: dict | None = None, retries: int = 2) -> Any:
        url = self.base_url + path
        headers: dict[str, str] = {}
        attempt = 0
        refreshed = False
        while True:
            attempt += 1
            if auth:
                if self.auth is None:
                    raise TMError("No True Markets API key configured")
                headers["Authorization"] = "Bearer " + await self.auth.access_token()
            try:
                resp = await self.http.request(method, url, params=params, json=json_body, headers=headers)
            except httpx.HTTPError as exc:
                if attempt <= retries:
                    await asyncio.sleep(0.5 * attempt)
                    continue
                raise TMError(f"network error calling {path}: {type(exc).__name__}") from exc
            if resp.status_code == 401 and auth and not refreshed:
                refreshed = True
                headers["Authorization"] = "Bearer " + await self.auth.access_token(force_refresh=True)
                continue
            if resp.status_code == 429 and attempt <= retries + 1:
                wait = float(resp.headers.get("X-RateLimit-Reset", "2") or 2)
                await asyncio.sleep(min(max(wait, 1), 30))
                continue
            if resp.status_code >= 500 and attempt <= retries:
                await asyncio.sleep(0.5 * attempt)
                continue
            if resp.status_code >= 400:
                body = None
                try:
                    body = resp.json()
                except Exception:  # noqa: BLE001
                    body = resp.text[:300]
                msg = body.get("message") if isinstance(body, dict) else str(body)
                code = body.get("code") or body.get("type") if isinstance(body, dict) else None
                raise TMError(f"{method} {path} failed: HTTP {resp.status_code} {msg or ''}".strip(),
                              resp.status_code, code, body)
            if not resp.content:
                return {}
            try:
                return resp.json()
            except json.JSONDecodeError:
                return {}

    # ---------- public market data ----------
    async def assets(self, max_age: float = 60) -> list[dict]:
        async with self._lock:
            if self._catalog is None or time.time() - self._catalog_at > max_age:
                data = await self._request("GET", "/v1/gateway/assets", params={"asset_class": "stock"})
                self._catalog = data.get("data", []) if isinstance(data, dict) else []
                self._catalog_at = time.time()
            return self._catalog

    async def arena_assets(self, max_age: float = 60) -> dict[str, dict]:
        """symbol -> CeFi catalog entry for the 20 Arena books."""
        out: dict[str, dict] = {}
        for a in await self.assets(max_age):
            sym = str(a.get("symbol", "")).upper()
            if a.get("venue") == "cefi" and sym in ARENA_SYMBOLS:
                out[sym] = a
        return out

    async def price(self, symbol: str, max_age: float = 5) -> dict:
        """Live price info: {'last': Decimal, 'change_24h_pct': Decimal|None}."""
        symbol = symbol.upper()
        cached = self._price_cache.get(symbol)
        if cached and time.time() - cached[0] < max_age:
            return cached[1]
        data = await self._request("GET", "/v1/defi/market/prices", params={"symbol": symbol})
        candles = {c.get("interval"): c for c in data.get("candles", [])}
        last = None
        for iv in ("30s", "1h", "4h", "24h"):
            if iv in candles and candles[iv].get("closePrice"):
                last = Decimal(str(candles[iv]["closePrice"]))
                break
        if last is None or last <= 0:
            raise TMError(f"no live price for {symbol}")
        change = None
        day = candles.get("24h")
        if day and day.get("openPrice"):
            op = Decimal(str(day["openPrice"]))
            if op > 0:
                change = (last - op) / op * 100
        info = {"last": last, "change_24h_pct": change}
        self._price_cache[symbol] = (time.time(), info)
        return info

    async def availability(self) -> dict:
        return await self._request("GET", "/v1/gateway/assets/availability")

    # ---------- authenticated trading ----------
    async def balances(self) -> list[dict]:
        data = await self._request("GET", "/v1/gateway/balances", auth=True)
        return data.get("data", []) if isinstance(data, dict) else []

    async def positions(self) -> Any:
        return await self._request("GET", "/v1/gateway/positions", auth=True)

    async def create_order(self, body: dict) -> dict:
        return await self._request("POST", "/v1/gateway/orders", auth=True, json_body=body)

    async def execute_order(self, order_id: str, signatures: list[str]) -> dict:
        return await self._request("POST", f"/v1/gateway/orders/{order_id}/execute", auth=True,
                                   json_body={"signatures": signatures, "auth_type": "api_key"})

    async def get_order(self, order_id: str) -> dict:
        return await self._request("GET", f"/v1/gateway/orders/{order_id}", auth=True)

    async def list_orders(self, status: str | None = None, venue: str = "cefi", limit: int = 50) -> list[dict]:
        params: dict[str, Any] = {"venue": venue, "limit": limit}
        if status:
            params["status"] = status
        data = await self._request("GET", "/v1/gateway/orders", auth=True, params=params)
        return data.get("data", []) if isinstance(data, dict) else []

    async def cancel_order(self, order_id: str) -> dict:
        return await self._request("POST", f"/v1/gateway/orders/{order_id}/cancel", auth=True, json_body={})

    async def cancel_execute(self, order_id: str, signatures: list[str]) -> dict:
        return await self._request("POST", f"/v1/gateway/orders/{order_id}/cancel/execute", auth=True,
                                   json_body={"signatures": signatures, "auth_type": "api_key"})

    async def cancel_all(self, venue: str = "cefi") -> dict:
        return await self._request("POST", "/v1/gateway/orders/all/cancel", auth=True, json_body={"venue": venue})

    def sign_payloads(self, payloads: list[dict]) -> list[str]:
        if self.auth is None:
            raise TMError("No True Markets API key configured")
        return [self.auth.stamp(p["payload"]) for p in payloads]

