import json
import re
import uuid
from dataclasses import dataclass
from typing import Any, Optional

from curl_cffi import CurlHttpVersion
from curl_cffi import requests as curl_requests


class HttpRequestError(Exception):
    pass


@dataclass
class HttpResponseData:
    status: int
    text: str
    json_data: Optional[Any]
    headers: dict[str, str]


def _detect_chrome_major(user_agent: str) -> int | None:
    matched = re.search(r"(?:Chrome|Edg|CriOS)/(\d+)", str(user_agent or ""))
    if not matched:
        return None
    return int(matched.group(1))


def _parse_impersonate_profile(impersonate: str) -> tuple[str, int] | None:
    normalized = str(impersonate or "").strip().lower()
    matched = re.match(r"^(chrome|edge)(\d+)(?:_android)?$", normalized)
    if not matched:
        return None
    return str(matched.group(1)), int(matched.group(2))


def _normalize_user_agent_for_impersonate(user_agent: str, impersonate: str) -> str:
    normalized_ua = str(user_agent or "").strip()
    profile = _parse_impersonate_profile(impersonate)
    if not normalized_ua or profile is None:
        return normalized_ua

    family, major = profile
    if family == "edge":
        normalized_ua = re.sub(r"(Edg/)\d+", rf"\g<1>{major}", normalized_ua)
        normalized_ua = re.sub(r"(Chrome/)\d+", rf"\g<1>{major}", normalized_ua)
        return normalized_ua

    normalized_ua = re.sub(r"(Chrome/)\d+", rf"\g<1>{major}", normalized_ua)
    normalized_ua = re.sub(r"(CriOS/)\d+", rf"\g<1>{major}", normalized_ua)
    return normalized_ua


def _resolve_ua_platform(user_agent: str) -> str:
    ua = str(user_agent or "").lower()
    if "android" in ua:
        return "Android"
    if "iphone" in ua or "ipad" in ua or "ios" in ua:
        return "iOS"
    if "mac os x" in ua or "macintosh" in ua:
        return "macOS"
    if "linux" in ua:
        return "Linux"
    return "Windows"


def _is_mobile_ua(user_agent: str) -> bool:
    ua = str(user_agent or "").lower()
    return "android" in ua or "mobile" in ua or "iphone" in ua or "ipad" in ua


def _build_fingerprint_headers(user_agent: str, impersonate: str = "") -> dict[str, str]:
    normalized_ua = _normalize_user_agent_for_impersonate(user_agent, impersonate)
    if not normalized_ua:
        return {}

    headers: dict[str, str] = {
        "user-agent": normalized_ua,
        "accept-language": "en-US,en;q=0.9",
    }
    lower_ua = normalized_ua.lower()
    parsed_profile = _parse_impersonate_profile(impersonate)
    chrome_major = _detect_chrome_major(normalized_ua)
    if parsed_profile and parsed_profile[0] in {"chrome", "edge"}:
        chrome_major = parsed_profile[1]
    if chrome_major is None:
        return headers

    is_edge = bool(parsed_profile and parsed_profile[0] == "edge") or "edg/" in lower_ua
    if is_edge:
        headers["sec-ch-ua"] = (
            f"\"Microsoft Edge\";v=\"{chrome_major}\", "
            f"\"Chromium\";v=\"{chrome_major}\", "
            "\"Not.A/Brand\";v=\"24\""
        )
    else:
        headers["sec-ch-ua"] = (
            f"\"Google Chrome\";v=\"{chrome_major}\", "
            f"\"Chromium\";v=\"{chrome_major}\", "
            "\"Not.A/Brand\";v=\"24\""
        )
    headers["sec-ch-ua-mobile"] = "?1" if _is_mobile_ua(normalized_ua) else "?0"
    headers["sec-ch-ua-platform"] = f"\"{_resolve_ua_platform(normalized_ua)}\""
    return headers


class HttpClient:
    def __init__(
        self,
        user_agent: str,
        timeout_sec: int = 60,
        proxy_url: Optional[str] = None,
        impersonate: str = "chrome124",
        verify_tls: bool = True,
        proxy_direct_fallback_on_connect_error: bool = True,
    ) -> None:
        normalized_impersonate = str(impersonate or "").strip().lower() or "chrome124"
        normalized_user_agent = _normalize_user_agent_for_impersonate(user_agent, normalized_impersonate)
        self._user_agent = normalized_user_agent
        self._timeout_sec = timeout_sec
        self._proxy_url = (proxy_url or "").strip() or None
        self._impersonate = normalized_impersonate
        self._verify_tls = verify_tls
        self._proxy_direct_fallback_on_connect_error = bool(proxy_direct_fallback_on_connect_error)
        self._proxy_bypass_active = False
        self._base_headers = _build_fingerprint_headers(normalized_user_agent, normalized_impersonate)
        self._session: Optional[curl_requests.AsyncSession] = None
        self._cookie_header: str = ""

    async def __aenter__(self) -> "HttpClient":
        self._session = curl_requests.AsyncSession()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._session:
            await self._session.close()

    @property
    def session(self) -> curl_requests.AsyncSession:
        if self._session is None:
            raise RuntimeError("HttpClient session is not initialized.")
        return self._session

    def set_cookie_header(self, cookie_header: str) -> None:
        self._cookie_header = str(cookie_header or "").strip()

    def set_cookies_from_playwright(self, cookies: list[dict[str, Any]]) -> None:
        pairs: list[str] = []
        for cookie in cookies:
            name = str(cookie.get("name") or "").strip()
            value = str(cookie.get("value") or "").strip()
            if name and value:
                pairs.append(f"{name}={value}")
        self.set_cookie_header("; ".join(pairs))

    def build_headers(
        self,
        *,
        accept: str,
        content_type: Optional[str] = None,
        origin: Optional[str] = None,
        referer: Optional[str] = None,
        with_request_id: bool = False,
        extra: Optional[dict[str, str]] = None,
    ) -> dict[str, str]:
        headers: dict[str, str] = dict(self._base_headers)
        if self._cookie_header:
            headers["cookie"] = self._cookie_header
        headers["accept"] = accept
        if "user-agent" not in headers:
            headers["user-agent"] = self._user_agent
        if content_type:
            headers["content-type"] = content_type
        if origin:
            headers["origin"] = origin
        if referer:
            headers["referer"] = referer
        if with_request_id:
            headers["x-request-id"] = str(uuid.uuid4())
        if extra:
            headers.update(extra)
        return headers

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[dict[str, str]] = None,
        json_payload: Optional[Any] = None,
        data_payload: Optional[Any] = None,
        expected_statuses: tuple[int, ...] = (200,),
    ) -> HttpResponseData:
        effective_headers = dict(self._base_headers)
        if headers:
            effective_headers.update(headers)
        if "user-agent" not in effective_headers:
            effective_headers["user-agent"] = self._user_agent
        request_kwargs_base = {
            "method": method,
            "url": url,
            "headers": effective_headers,
            "json": json_payload,
            "data": data_payload,
            "timeout": self._timeout_sec,
            "impersonate": self._impersonate,
            "verify": self._verify_tls,
        }

        async def _send_request(proxies: Optional[dict[str, str]]) -> Any:
            request_kwargs = dict(request_kwargs_base)
            request_kwargs["proxies"] = proxies
            try:
                return await self.session.request(**request_kwargs)
            except Exception as exc:  # noqa: BLE001
                if "curl: (16)" in str(exc):
                    return await self.session.request(
                        **request_kwargs,
                        http_version=CurlHttpVersion.V1_1,
                    )
                raise

        proxy = self._proxy_url
        use_proxy = bool(proxy) and not self._proxy_bypass_active
        proxies = {"http": proxy, "https": proxy} if use_proxy else None

        try:
            response = await _send_request(proxies)
        except Exception as exc:  # noqa: BLE001
            if (
                use_proxy
                and self._proxy_direct_fallback_on_connect_error
            ):
                self._proxy_bypass_active = True
                try:
                    response = await _send_request(None)
                except Exception as direct_exc:  # noqa: BLE001
                    raise HttpRequestError(
                        f"{method} {url} -> transport error via proxy: {exc}; "
                        f"direct fallback failed: {direct_exc}"
                    ) from direct_exc
            else:
                raise HttpRequestError(f"{method} {url} -> transport error: {exc}") from exc

        text = response.text
        status = response.status_code
        if status not in expected_statuses:
            raise HttpRequestError(
                f"{method} {url} -> status {status}, body={text[:400]}"
            )

        parsed_json = None
        if text:
            try:
                parsed_json = json.loads(text)
            except json.JSONDecodeError:
                parsed_json = None

        return HttpResponseData(
            status=status,
            text=text,
            json_data=parsed_json,
            headers={k.lower(): v for k, v in response.headers.items()},
        )


def parse_next_action_text(payload_text: str) -> dict[int, Any]:
    data: dict[int, Any] = {}
    for raw_line in payload_text.splitlines():
        line = raw_line.strip()
        if not line or ":" not in line:
            continue
        idx_raw, json_raw = line.split(":", 1)
        if not idx_raw.isdigit():
            continue
        try:
            data[int(idx_raw)] = json.loads(json_raw)
        except json.JSONDecodeError:
            continue
    return data
