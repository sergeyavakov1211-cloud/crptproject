"""Автоматизация портала claim через Playwright + CDP AdsPower."""

from __future__ import annotations

import asyncio
import random
import re
from dataclasses import dataclass
from typing import Any

from loguru import logger
from playwright.async_api import Browser, BrowserContext, Page, Playwright, async_playwright

from integrations.captcha import TwoCaptchaSolver
from modules.claim import ClaimError, run_claim
from modules.login import run_login
from config import load_settings
from utils.http import HttpClient

_settings = load_settings()
CLAIM_PORTAL_URL = "https://testnet.app.canopynetwork.org/claim"
REWARDS_BASE_URL = _settings.rewards_base_url

CONNECT_WALLET_SELECTORS = [
    "button:has-text('Connect Wallet')",
    "button:has-text('Connect wallet')",
    "button:has-text('Connect')",
    "[data-testid='connect-wallet']",
]
SUBMIT_POINTS_SELECTORS = [
    "button:has-text('Submit Points')",
    "button:has-text('Submit points')",
    "button:has-text('Submit')",
    "[data-testid='submit-points']",
]
METAMASK_SELECTORS = [
    "button:has-text('MetaMask')",
    "div:has-text('MetaMask')",
    "[data-testid='metamask']",
]
CONFIRM_WALLET_SELECTORS = [
    "button:has-text('Next')",
    "button:has-text('Connect')",
    "button:has-text('Sign')",
    "button:has-text('Confirm')",
    "button:has-text('Approve')",
]


@dataclass(slots=True)
class BrowserClaimConfig:
    claim_url: str = CLAIM_PORTAL_URL
    rewards_base_url: str = REWARDS_BASE_URL
    referral_code: str = "undefined"
    claim_rule_id: str = ""
    action_delay_min_sec: float = 1.2
    action_delay_max_sec: float = 3.8
    page_load_timeout_ms: int = 90_000
    wallet_popup_timeout_ms: int = 45_000
    prefer_http_submit: bool = True
    curl_impersonate: str = "chrome131"
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )


@dataclass(slots=True)
class BrowserClaimResult:
    status: str  # Submitted | Error | Skipped
    message: str
    user_id: str = ""
    wallet_address: str = ""
    details: dict[str, Any] | None = None


async def human_delay(config: BrowserClaimConfig) -> float:
    delay = random.uniform(config.action_delay_min_sec, config.action_delay_max_sec)
    await asyncio.sleep(delay)
    return delay


async def _click_first_visible(page: Page, selectors: list[str], *, timeout_ms: int = 8_000) -> bool:
    for selector in selectors:
        locator = page.locator(selector).first
        try:
            if await locator.count() > 0 and await locator.is_visible():
                await locator.click(timeout=timeout_ms)
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


async def _detect_captcha_sitekey(page: Page) -> tuple[str, str] | None:
    """Возвращает (тип, sitekey): turnstile | recaptcha_v2 | hcaptcha."""
    html = await page.content()
    turnstile_match = re.search(r'data-sitekey=["\']([^"\']+)["\']', html, re.IGNORECASE)
    if turnstile_match and ("turnstile" in html.lower() or "cf-turnstile" in html.lower()):
        return "turnstile", turnstile_match.group(1)
    recaptcha_match = re.search(r'g-recaptcha[^>]+data-sitekey=["\']([^"\']+)["\']', html, re.IGNORECASE)
    if recaptcha_match:
        return "recaptcha_v2", recaptcha_match.group(1)
    hcaptcha_match = re.search(r'data-sitekey=["\']([^"\']+)["\']', html, re.IGNORECASE)
    if hcaptcha_match and "hcaptcha" in html.lower():
        return "hcaptcha", hcaptcha_match.group(1)
    return None


async def _inject_captcha_token(page: Page, captcha_type: str, token: str) -> None:
    if captcha_type == "turnstile":
        await page.evaluate(
            """(token) => {
                const input = document.querySelector('[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"]');
                if (input) input.value = token;
                if (window.turnstile && typeof window.turnstile.setResponse === 'function') {
                    window.turnstile.setResponse(token);
                }
            }""",
            token,
        )
        return
    if captcha_type == "recaptcha_v2":
        await page.evaluate(
            """(token) => {
                const textarea = document.querySelector('#g-recaptcha-response, textarea[name="g-recaptcha-response"]');
                if (textarea) textarea.value = token;
            }""",
            token,
        )
        return
    if captcha_type == "hcaptcha":
        await page.evaluate(
            """(token) => {
                const textarea = document.querySelector('[name="h-captcha-response"], textarea[name="h-captcha-response"]');
                if (textarea) textarea.value = token;
            }""",
            token,
        )


async def solve_page_captcha_if_needed(
    page: Page,
    *,
    captcha_solver: TwoCaptchaSolver | None,
    config: BrowserClaimConfig,
) -> bool:
    if captcha_solver is None:
        return False
    detected = await _detect_captcha_sitekey(page)
    if not detected:
        return False
    captcha_type, site_key = detected
    page_url = page.url or config.claim_url
    logger.info("Captcha detected ({}) on {}", captcha_type, page_url)
    if captcha_type == "turnstile":
        token = await captcha_solver.solve_turnstile(site_key=site_key, page_url=page_url)
    elif captcha_type == "recaptcha_v2":
        token = await captcha_solver.solve_recaptcha_v2(site_key=site_key, page_url=page_url)
    else:
        token = await captcha_solver.solve_hcaptcha(site_key=site_key, page_url=page_url)
    await _inject_captcha_token(page, captcha_type, token)
    await human_delay(config)
    return True


async def _handle_wallet_extension_popups(context: BrowserContext, config: BrowserClaimConfig) -> None:
    deadline = asyncio.get_event_loop().time() + (config.wallet_popup_timeout_ms / 1000.0)
    while asyncio.get_event_loop().time() < deadline:
        for page in context.pages:
            url = (page.url or "").lower()
            if "chrome-extension://" not in url and "moz-extension://" not in url:
                continue
            try:
                clicked = await _click_first_visible(page, CONFIRM_WALLET_SELECTORS, timeout_ms=2_500)
                if clicked:
                    logger.debug("Wallet popup action confirmed on {}", page.url)
                    await human_delay(config)
            except Exception:  # noqa: BLE001
                continue
        await asyncio.sleep(0.8)


async def _connect_wallet_ui(page: Page, context: BrowserContext, config: BrowserClaimConfig) -> bool:
    if not await _click_first_visible(page, CONNECT_WALLET_SELECTORS):
        # Возможно, кошелёк уже подключён.
        return True
    await human_delay(config)
    await _click_first_visible(page, METAMASK_SELECTORS)
    await human_delay(config)
    await _handle_wallet_extension_popups(context, config)
    return True


async def _click_submit_points_ui(page: Page, config: BrowserClaimConfig) -> bool:
    await human_delay(config)
    return await _click_first_visible(page, SUBMIT_POINTS_SELECTORS, timeout_ms=12_000)


async def _http_login_and_claim(
    *,
    private_key: str,
    proxy_url: str,
    config: BrowserClaimConfig,
    cookies: list[dict[str, Any]] | None = None,
) -> BrowserClaimResult:
    referer = f"{config.rewards_base_url.rstrip('/')}/"
    async with HttpClient(
        user_agent=config.user_agent,
        proxy_url=proxy_url or None,
        impersonate=config.curl_impersonate,
    ) as http:
        if cookies:
            http.set_cookies_from_playwright(cookies)

        login_data = await run_login(
            http=http,
            private_key=private_key,
            referral_code=config.referral_code,
            user_agent_referer=referer,
            rewards_base_url=config.rewards_base_url,
        )
        user_id = str(login_data.get("user_id") or "").strip()
        wallet_address = str(login_data.get("wallet_address") or "").strip().lower()
        if not user_id:
            return BrowserClaimResult(status="Error", message="login succeeded but user_id is empty")

        if not config.claim_rule_id:
            return BrowserClaimResult(
                status="Submitted",
                message="wallet connected via HTTP (no claim_rule_id configured)",
                user_id=user_id,
                wallet_address=wallet_address,
            )

        try:
            claim_result = await run_claim(
                http=http,
                user_id=user_id,
                rule_id=config.claim_rule_id,
                referer_url=referer,
                rewards_base_url=config.rewards_base_url,
                wallet_address=wallet_address,
                verify_completion=True,
            )
        except ClaimError as exc:
            message = str(exc)
            if "already checked in" in message.lower() or "already claimed" in message.lower():
                return BrowserClaimResult(
                    status="Skipped",
                    message=message,
                    user_id=user_id,
                    wallet_address=wallet_address,
                )
            raise

        if claim_result.get("ok") is True:
            return BrowserClaimResult(
                status="Submitted",
                message=str(claim_result.get("message") or "claim accepted"),
                user_id=user_id,
                wallet_address=wallet_address,
                details=claim_result,
            )
        if claim_result.get("skipped"):
            return BrowserClaimResult(
                status="Skipped",
                message=str(claim_result.get("message") or "claim skipped"),
                user_id=user_id,
                wallet_address=wallet_address,
                details=claim_result,
            )
        rejection_message = str(claim_result.get("message") or "")
        if "already checked in" in rejection_message.lower():
            return BrowserClaimResult(
                status="Skipped",
                message=rejection_message,
                user_id=user_id,
                wallet_address=wallet_address,
                details=claim_result,
            )
        return BrowserClaimResult(
            status="Error",
            message=str(claim_result.get("message") or "claim failed"),
            user_id=user_id,
            wallet_address=wallet_address,
            details=claim_result,
        )


async def run_http_claim_only(
    *,
    private_key: str,
    proxy_url: str,
    config: BrowserClaimConfig,
    profile_name: str = "",
) -> BrowserClaimResult:
    return await _http_login_and_claim(
        private_key=private_key,
        proxy_url=proxy_url,
        config=config,
    )


class BrowserClaimRunner:
    def __init__(
        self,
        *,
        config: BrowserClaimConfig,
        captcha_solver: TwoCaptchaSolver | None = None,
    ) -> None:
        self._config = config
        self._captcha_solver = captcha_solver
        self._playwright: Playwright | None = None

    async def __aenter__(self) -> BrowserClaimRunner:
        self._playwright = await async_playwright().start()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._playwright is not None:
            await self._playwright.stop()
            self._playwright = None

    async def run_profile(
        self,
        *,
        ws_endpoint: str,
        private_key: str,
        proxy_url: str = "",
        profile_name: str = "",
    ) -> BrowserClaimResult:
        if self._playwright is None:
            raise RuntimeError("BrowserClaimRunner is not initialized")

        browser: Browser | None = None
        context: BrowserContext | None = None
        try:
            browser = await self._playwright.chromium.connect_over_cdp(ws_endpoint)
            if browser.contexts:
                context = browser.contexts[0]
            else:
                context = await browser.new_context()
            page = context.pages[0] if context.pages else await context.new_page()

            logger.info("[{}] Opening claim portal {}", profile_name or "profile", self._config.claim_url)
            await page.goto(self._config.claim_url, wait_until="domcontentloaded", timeout=self._config.page_load_timeout_ms)
            await human_delay(self._config)
            await solve_page_captcha_if_needed(page, captcha_solver=self._captcha_solver, config=self._config)

            await _connect_wallet_ui(page, context, self._config)
            await _handle_wallet_extension_popups(context, self._config)

            cookies = await context.cookies()
            if self._config.prefer_http_submit and private_key:
                http_result = await _http_login_and_claim(
                    private_key=private_key,
                    proxy_url=proxy_url,
                    config=self._config,
                    cookies=cookies,
                )
                if http_result.status == "Submitted":
                    return http_result

            clicked = await _click_submit_points_ui(page, self._config)
            if not clicked:
                if private_key:
                    return await _http_login_and_claim(
                        private_key=private_key,
                        proxy_url=proxy_url,
                        config=self._config,
                        cookies=cookies,
                    )
                return BrowserClaimResult(status="Error", message="Submit Points button not found")

            await human_delay(self._config)
            await _handle_wallet_extension_popups(context, self._config)

            # Повторная попытка HTTP-клейма после UI-действия.
            if private_key:
                return await _http_login_and_claim(
                    private_key=private_key,
                    proxy_url=proxy_url,
                    config=self._config,
                    cookies=await context.cookies(),
                )
            return BrowserClaimResult(status="Submitted", message="Submit Points clicked in browser UI")
        except Exception as exc:  # noqa: BLE001
            logger.exception("[{}] Browser claim failed: {}", profile_name or "profile", exc)
            if private_key:
                try:
                    return await _http_login_and_claim(
                        private_key=private_key,
                        proxy_url=proxy_url,
                        config=self._config,
                    )
                except Exception as http_exc:  # noqa: BLE001
                    return BrowserClaimResult(
                        status="Error",
                        message=f"browser error: {exc}; http fallback error: {http_exc}",
                    )
            return BrowserClaimResult(status="Error", message=str(exc))
        finally:
            # Не закрываем browser — AdsPower сам управляет жизненным циклом профиля.
            if context is not None:
                try:
                    await context.close()
                except Exception:  # noqa: BLE001
                    pass
