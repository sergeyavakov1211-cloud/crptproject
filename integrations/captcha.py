"""Решение капчи через 2Captcha (reCAPTCHA v2/v3, Cloudflare Turnstile, hCaptcha)."""

from __future__ import annotations

import asyncio
from typing import Any

import aiohttp
from loguru import logger


class CaptchaSolverError(Exception):
    pass


class TwoCaptchaSolver:
    API_IN = "https://2captcha.com/in.php"
    API_RES = "https://2captcha.com/res.php"

    def __init__(
        self,
        api_key: str,
        *,
        poll_interval_sec: float = 5.0,
        max_polls: int = 40,
        timeout_sec: float = 30.0,
    ) -> None:
        self._api_key = str(api_key or "").strip()
        if not self._api_key:
            raise CaptchaSolverError("2CAPTCHA_API_KEY is empty")
        self._poll_interval_sec = poll_interval_sec
        self._max_polls = max_polls
        self._timeout_sec = timeout_sec

    async def _submit(self, params: dict[str, Any]) -> str:
        payload = {"key": self._api_key, "json": 1, **params}
        timeout = aiohttp.ClientTimeout(total=self._timeout_sec)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(self.API_IN, params=payload) as response:
                data = await response.json(content_type=None)
        if int(data.get("status", 0)) != 1:
            raise CaptchaSolverError(f"2Captcha submit failed: {data}")
        task_id = str(data.get("request") or "").strip()
        if not task_id:
            raise CaptchaSolverError(f"2Captcha task id missing: {data}")
        return task_id

    async def _poll(self, task_id: str) -> str:
        timeout = aiohttp.ClientTimeout(total=self._timeout_sec)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for attempt in range(self._max_polls):
                async with session.get(
                    self.API_RES,
                    params={
                        "key": self._api_key,
                        "action": "get",
                        "id": task_id,
                        "json": 1,
                    },
                ) as response:
                    data = await response.json(content_type=None)
                if int(data.get("status", 0)) == 1:
                    token = str(data.get("request") or "").strip()
                    if token:
                        return token
                    raise CaptchaSolverError(f"2Captcha returned empty token: {data}")
                request_text = str(data.get("request") or "")
                if request_text != "CAPCHA_NOT_READY":
                    raise CaptchaSolverError(f"2Captcha poll failed: {data}")
                logger.debug("2Captcha task {} not ready (attempt {}/{})", task_id, attempt + 1, self._max_polls)
                await asyncio.sleep(self._poll_interval_sec)
        raise CaptchaSolverError(f"2Captcha timeout for task {task_id}")

    async def solve_turnstile(self, *, site_key: str, page_url: str) -> str:
        task_id = await self._submit(
            {
                "method": "turnstile",
                "sitekey": site_key,
                "pageurl": page_url,
            }
        )
        return await self._poll(task_id)

    async def solve_recaptcha_v2(self, *, site_key: str, page_url: str) -> str:
        task_id = await self._submit(
            {
                "method": "userrecaptcha",
                "googlekey": site_key,
                "pageurl": page_url,
            }
        )
        return await self._poll(task_id)

    async def solve_hcaptcha(self, *, site_key: str, page_url: str) -> str:
        task_id = await self._submit(
            {
                "method": "hcaptcha",
                "sitekey": site_key,
                "pageurl": page_url,
            }
        )
        return await self._poll(task_id)
