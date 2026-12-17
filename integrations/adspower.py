"""Клиент AdsPower Local API (порт 50325 по умолчанию)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import aiohttp
from loguru import logger


class AdsPowerError(Exception):
    pass


@dataclass(slots=True)
class ProxyConfig:
    host: str
    port: int
    username: str = ""
    password: str = ""
    proxy_type: str = "http"  # http | socks5

    @classmethod
    def from_url(cls, proxy_url: str) -> ProxyConfig:
        parsed = urlparse(str(proxy_url or "").strip())
        if not parsed.hostname or not parsed.port:
            raise AdsPowerError(f"Invalid proxy URL: {proxy_url}")
        return cls(
            host=parsed.hostname,
            port=int(parsed.port),
            username=parsed.username or "",
            password=parsed.password or "",
            proxy_type=(parsed.scheme or "http").lower(),
        )

    def to_adspower_payload(self) -> dict[str, Any]:
        return {
            "proxy_soft": "other",
            "proxy_type": self.proxy_type,
            "proxy_host": self.host,
            "proxy_port": str(self.port),
            "proxy_user": self.username,
            "proxy_password": self.password,
        }


@dataclass(slots=True)
class BrowserStartResult:
    user_id: str
    ws_puppeteer: str
    ws_playwright: str
    debug_port: str
    webdriver: str
    raw: dict[str, Any]


class AdsPowerClient:
    """Обёртка над Local API AdsPower."""

    def __init__(
        self,
        api_base: str = "http://local.adspower.net:50325",
        api_key: str = "",
        timeout_sec: float = 60.0,
    ) -> None:
        self._api_base = str(api_base).strip().rstrip("/")
        self._api_key = str(api_key or "").strip()
        self._timeout_sec = timeout_sec

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self._api_base}{path}"
        timeout = aiohttp.ClientTimeout(total=self._timeout_sec)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.request(
                method,
                url,
                params=params,
                json=json_payload,
                headers=self._headers(),
            ) as response:
                text = await response.text()
                try:
                    payload = json.loads(text) if text else {}
                except json.JSONDecodeError as exc:
                    raise AdsPowerError(f"AdsPower returned non-JSON: {text[:300]}") from exc

        code = payload.get("code")
        if code not in (0, "0", None):
            message = str(payload.get("msg") or payload.get("message") or payload)
            raise AdsPowerError(f"AdsPower API error ({code}): {message}")
        return payload

    async def list_groups(self, page: int = 1, page_size: int = 100) -> list[dict[str, Any]]:
        payload = await self._request(
            "GET",
            "/api/v1/group/list",
            params={"page": page, "page_size": page_size},
        )
        data = payload.get("data") or {}
        items = data.get("list") or []
        return [item for item in items if isinstance(item, dict)]

    async def create_profile(self, payload: dict[str, Any]) -> str:
        response = await self._request("POST", "/api/v1/user/create", json_payload=payload)
        data = response.get("data") or {}
        profile_id = str(data.get("id") or data.get("user_id") or "").strip()
        if not profile_id:
            raise AdsPowerError(f"Profile id missing in create response: {response}")
        return profile_id

    async def list_profiles(self, page: int = 1, page_size: int = 100) -> list[dict[str, Any]]:
        payload = await self._request(
            "GET",
            "/api/v1/user/list",
            params={"page": page, "page_size": page_size},
        )
        data = payload.get("data") or {}
        items = data.get("list") or []
        return [item for item in items if isinstance(item, dict)]

    async def update_profile_proxy(self, user_id: str, proxy: ProxyConfig) -> None:
        await self._request(
            "POST",
            "/api/v1/user/update",
            json_payload={
                "user_id": user_id,
                "user_proxy_config": proxy.to_adspower_payload(),
            },
        )
        logger.debug("AdsPower proxy updated for profile {}", user_id)

    async def start_browser(
        self,
        user_id: str,
        *,
        open_tabs: int = 1,
        headless: int = 0,
        ip_tab: int = 0,
    ) -> BrowserStartResult:
        payload = await self._request(
            "GET",
            "/api/v1/browser/start",
            params={
                "user_id": user_id,
                "open_tabs": open_tabs,
                "headless": headless,
                "ip_tab": ip_tab,
            },
        )
        data = payload.get("data") or {}
        ws = data.get("ws") or {}
        puppeteer_ws = str(ws.get("puppeteer") or "").strip()
        playwright_ws = str(ws.get("playwright") or puppeteer_ws).strip()
        if not puppeteer_ws and not playwright_ws:
            raise AdsPowerError(f"Browser WS endpoint missing for profile {user_id}")
        return BrowserStartResult(
            user_id=user_id,
            ws_puppeteer=puppeteer_ws,
            ws_playwright=playwright_ws,
            debug_port=str(data.get("debug_port") or ""),
            webdriver=str(data.get("webdriver") or ""),
            raw=data,
        )

    async def stop_browser(self, user_id: str) -> None:
        try:
            await self._request("GET", "/api/v1/browser/stop", params={"user_id": user_id})
        except AdsPowerError as exc:
            logger.warning("Failed to stop AdsPower profile {}: {}", user_id, exc)

    async def active_browsers(self) -> list[dict[str, Any]]:
        payload = await self._request("GET", "/api/v1/browser/active")
        data = payload.get("data") or {}
        items = data.get("list") or []
        return [item for item in items if isinstance(item, dict)]
