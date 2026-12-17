import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.parse import urljoin

from twitter import Account as TwitterAccount
from twitter import Client as TwitterClient

from utils.http import HttpClient, parse_next_action_text

REWARDS_BASE_URL = "https://rewards.canopynetwork.org"
NEXT_ROUTER_STATE_TREE = (
    "%5B%22%22%2C%7B%22children%22%3A%5B%22__PAGE__%22%2C%7B%7D%2Cnull%2Cnull%5D%7D%2Cnull%2Cnull%2Ctrue%5D"
)
DEFAULT_TWITTER_CONNECT_ACTION_IDS = (
    "60ec7689b9ff6166ab86b3fd9e49e847876ddde181",
    "6068d6f7d334fca5539ba05acdad91dd308e3c0267",
    "6035126c01d0c0e492c6e9790dae70e63477f01c29",
)
OAUTH_AUTHORIZE_URL_RE = re.compile(r"https?://x\.com/i/oauth2/authorize\?[^\s\"'<>]+")
SCRIPT_SRC_RE = re.compile(r"<script[^>]+src=[\"']([^\"']+\.js[^\"']*)[\"']", re.IGNORECASE)
SERVER_REFERENCE_ID_NAME_RE = re.compile(
    r'createServerReference\)?\("([0-9a-f]{40,50})",[^)]{0,320}?"([A-Za-z0-9_]+)"\)',
    re.IGNORECASE,
)
CHROME_IMPERSONATE_VERSIONS = (99, 100, 101, 104, 107, 110, 116, 119, 120, 123, 124, 131)


def _detect_chrome_major(user_agent: str) -> int | None:
    matched = re.search(r"Chrome/(\d+)", user_agent)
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


def _resolve_twitter_impersonate(user_agent: str) -> str | None:
    ua = str(user_agent or "")
    lower_ua = ua.lower()
    if not ua:
        return None

    if "android" in lower_ua and "chrome/" in lower_ua:
        major = _detect_chrome_major(ua)
        if major is None:
            return "chrome99_android"
        return "chrome131_android" if major >= 131 else "chrome99_android"

    if "edg/" in ua:
        edge_matched = re.search(r"Edg/(\d+)", ua)
        if edge_matched:
            return "edge101" if int(edge_matched.group(1)) >= 101 else "edge99"
        return "edge101"

    if "firefox/" in lower_ua:
        return "firefox133"

    if (
        "safari/" in lower_ua
        and "chrome/" not in lower_ua
        and "chromium/" not in lower_ua
        and "edg/" not in lower_ua
    ):
        if any(token in lower_ua for token in ("iphone", "ipad", "ios")):
            return "safari18_0_ios"
        return "safari18_0"

    major = _detect_chrome_major(ua)
    if major is not None:
        selected = CHROME_IMPERSONATE_VERSIONS[0]
        for candidate in CHROME_IMPERSONATE_VERSIONS:
            if candidate <= major:
                selected = candidate
        return f"chrome{selected}"
    return None


def _build_twitter_headers(user_agent: str, impersonate: str = "") -> dict[str, str]:
    normalized_ua = _normalize_user_agent_for_impersonate(user_agent, impersonate)
    if not normalized_ua:
        return {}

    lower_ua = normalized_ua.lower()
    platform = "Windows"
    if "android" in lower_ua:
        platform = "Android"
    elif any(token in lower_ua for token in ("iphone", "ipad", "ios")):
        platform = "iOS"
    elif "mac os x" in lower_ua or "macintosh" in lower_ua:
        platform = "macOS"
    elif "linux" in lower_ua:
        platform = "Linux"

    is_mobile = "android" in lower_ua or "mobile" in lower_ua or "iphone" in lower_ua or "ipad" in lower_ua
    headers: dict[str, str] = {
        "user-agent": normalized_ua,
        "accept-language": "en-US,en;q=0.9",
        "sec-fetch-site": "same-site",
    }

    parsed_profile = _parse_impersonate_profile(impersonate)
    chrome_major = _detect_chrome_major(normalized_ua)
    if parsed_profile and parsed_profile[0] in {"chrome", "edge"}:
        chrome_major = parsed_profile[1]
    if chrome_major is not None:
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
        headers["sec-ch-ua-mobile"] = "?1" if is_mobile else "?0"
        headers["sec-ch-ua-platform"] = f"\"{platform}\""

    return headers


class TwitterError(Exception):
    pass


def _is_blocked_or_suspended_error(error_text: str) -> bool:
    text = error_text.lower()
    blocked_markers = (
        "suspended",
        "account suspended",
        "temporarily locked",
        "account locked",
        "challenge required",
        "access denied",
        "authorization failed",
        "could not authenticate you",
        "this account is unavailable",
        "appeal",
    )
    return any(marker in text for marker in blocked_markers)


def _required_query_value(query: dict[str, list[str]], key: str, source_name: str = "OAuth2 URL") -> str:
    values = query.get(key) or []
    value = values[0].strip() if values else ""
    if not value:
        raise TwitterError(f"Missing OAuth2 query parameter in {source_name}: {key}")
    return value


def _mask_value(value: str, keep: int = 12) -> str:
    if len(value) <= keep:
        return value
    return f"{value[:keep]}..."


def extract_twitter_oauth2_from_url(authorize_url: str, source_name: str = "OAuth2 URL") -> dict[str, str]:
    query = parse_qs(urlparse(authorize_url).query)
    return {
        "client_id": _required_query_value(query, "client_id", source_name),
        "code_challenge": _required_query_value(query, "code_challenge", source_name),
        "state": _required_query_value(query, "state", source_name),
        "redirect_uri": _required_query_value(query, "redirect_uri", source_name),
        "code_challenge_method": _required_query_value(query, "code_challenge_method", source_name),
        "scope": _required_query_value(query, "scope", source_name),
        "response_type": _required_query_value(query, "response_type", source_name),
    }


def _extract_oauth_url_from_text(payload_text: str) -> str:
    normalized_text = (payload_text or "").replace("\\/", "/")
    matched = OAUTH_AUTHORIZE_URL_RE.search(normalized_text)
    return matched.group(0) if matched else ""


def _extract_oauth_url_from_obj(value: Any) -> str:
    if isinstance(value, str):
        return _extract_oauth_url_from_text(value)
    if isinstance(value, dict):
        for nested_value in value.values():
            found = _extract_oauth_url_from_obj(nested_value)
            if found:
                return found
    if isinstance(value, list):
        for nested_value in value:
            found = _extract_oauth_url_from_obj(nested_value)
            if found:
                return found
    return ""


async def discover_connect_social_action_ids_from_bundle(
    *,
    http: HttpClient,
    rewards_base_url: str,
    referer_url: str,
) -> list[str]:
    normalized_base_url = str(rewards_base_url).strip().rstrip("/") or REWARDS_BASE_URL
    normalized_referer = str(referer_url).strip() or f"{normalized_base_url}/"

    try:
        html_response = await http.request(
            "GET",
            f"{normalized_base_url}/",
            headers=http.build_headers(
                accept="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                referer=normalized_referer,
            ),
            expected_statuses=(200,),
        )
    except Exception:  # noqa: BLE001
        return []

    html_text = str(html_response.text or "")
    script_candidates = SCRIPT_SRC_RE.findall(html_text)
    script_urls: list[str] = []
    for script_src in script_candidates:
        script_url = urljoin(f"{normalized_base_url}/", script_src)
        if "/_next/static/chunks/" not in script_url:
            continue
        script_urls.append(script_url)

    action_ids: list[str] = []
    for script_url in script_urls[:60]:
        try:
            js_response = await http.request(
                "GET",
                script_url,
                headers=http.build_headers(
                    accept="*/*",
                    referer=f"{normalized_base_url}/",
                ),
                expected_statuses=(200,),
            )
        except Exception:  # noqa: BLE001
            continue

        js_text = str(js_response.text or "")
        if "connectUserSocialAuth" not in js_text:
            continue
        for matched_action_id, matched_name in SERVER_REFERENCE_ID_NAME_RE.findall(js_text):
            if str(matched_name).strip().lower() != "connectusersocialauth":
                continue
            action_id = str(matched_action_id).strip().lower()
            if action_id and action_id not in action_ids:
                action_ids.append(action_id)

    return action_ids


async def fetch_rewards_twitter_oauth2_params(
    *,
    http: HttpClient,
    user_id: str,
    referer_url: str,
    rewards_base_url: str = REWARDS_BASE_URL,
    action_ids: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    normalized_user_id = str(user_id).strip()
    if not normalized_user_id:
        raise TwitterError("user_id is required to prepare rewards twitter oauth2 params")

    normalized_base_url = str(rewards_base_url).strip().rstrip("/") or REWARDS_BASE_URL
    normalized_referer = str(referer_url).strip() or f"{normalized_base_url}/"
    candidate_action_ids = [str(action_id).strip() for action_id in (action_ids or DEFAULT_TWITTER_CONNECT_ACTION_IDS)]
    candidate_action_ids = [action_id for action_id in candidate_action_ids if action_id]
    if not candidate_action_ids:
        raise TwitterError("No rewards twitter connect action ids configured")

    payload = json.dumps(
        [
            "twitter",
            {
                "userId": normalized_user_id,
                "responseType": "json",
                "redirect": normalized_referer,
            },
        ],
        separators=(",", ":"),
    )

    last_error: Exception | None = None

    async def _try_action_ids(action_ids: list[str]) -> dict[str, Any] | None:
        nonlocal last_error
        for action_id in action_ids:
            headers = http.build_headers(
                accept="text/x-component",
                content_type="text/plain;charset=UTF-8",
                origin=normalized_base_url,
                referer=normalized_referer,
                extra={
                    "next-action": action_id,
                    "next-router-state-tree": NEXT_ROUTER_STATE_TREE,
                },
            )
            try:
                response = await http.request(
                    "POST",
                    f"{normalized_base_url}/",
                    headers=headers,
                    data_payload=payload,
                    expected_statuses=(200,),
                )
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                continue

            oauth_authorize_url = _extract_oauth_url_from_text(response.text)
            if not oauth_authorize_url:
                parsed = parse_next_action_text(response.text)
                oauth_authorize_url = _extract_oauth_url_from_obj(parsed)
            if not oauth_authorize_url:
                oauth_authorize_url = _extract_oauth_url_from_obj(response.headers)
            if not oauth_authorize_url:
                continue

            oauth2_params = extract_twitter_oauth2_from_url(oauth_authorize_url, source_name="rewards oauth action")
            return {
                "ok": True,
                "action_id": action_id,
                "oauth_authorize_url_prefix": _mask_value(oauth_authorize_url, keep=64),
                "oauth2_params": oauth2_params,
            }
        return None

    prepared = await _try_action_ids(candidate_action_ids)
    if prepared is not None:
        return prepared

    discovered_action_ids = await discover_connect_social_action_ids_from_bundle(
        http=http,
        rewards_base_url=normalized_base_url,
        referer_url=normalized_referer,
    )
    discovered_action_ids = [
        action_id
        for action_id in discovered_action_ids
        if action_id and action_id not in candidate_action_ids
    ]
    if discovered_action_ids:
        prepared = await _try_action_ids(discovered_action_ids)
        if prepared is not None:
            prepared["action_discovered_from_bundle"] = True
            return prepared

    if last_error is not None:
        raise TwitterError(f"Failed to call rewards twitter connect action: {last_error}")
    raise TwitterError("Could not extract X OAuth2 authorize URL from rewards response")


def extract_twitter_oauth2_from_har(har_file: str | Path) -> tuple[dict[str, str], dict[str, Any]]:
    path = Path(har_file).expanduser()
    if not path.exists():
        raise TwitterError(f"HAR file was not found: {path}")

    try:
        har_data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise TwitterError(f"HAR file is not valid JSON: {path}") from exc

    entries = ((har_data.get("log") or {}).get("entries")) or []
    if not isinstance(entries, list) or not entries:
        raise TwitterError("HAR does not contain log.entries")

    oauth_authorize_url = ""
    app_meta: dict[str, Any] = {}

    for entry in entries:
        request = entry.get("request") or {}
        method = str(request.get("method", "")).upper()
        url = str(request.get("url", ""))
        if method == "GET" and (
            url.startswith("https://x.com/i/oauth2/authorize?")
            or url.startswith("https://x.com/i/api/2/oauth2/authorize?")
        ):
            oauth_authorize_url = url
            break

    if not oauth_authorize_url:
        raise TwitterError(
            "Could not find X OAuth2 authorize request in HAR "
            "(https://x.com/i/oauth2/authorize...)"
        )

    for entry in entries:
        request = entry.get("request") or {}
        method = str(request.get("method", "")).upper()
        url = str(request.get("url", ""))
        if method != "GET" or not url.startswith("https://x.com/i/api/2/oauth2/authorize?"):
            continue
        response_text = ((entry.get("response") or {}).get("content") or {}).get("text") or ""
        if not response_text:
            break
        try:
            response_json = json.loads(response_text)
        except json.JSONDecodeError:
            break
        scopes: list[str] = []
        for scope_item in response_json.get("scopes", []) or []:
            if isinstance(scope_item, dict) and scope_item.get("name"):
                scopes.append(str(scope_item["name"]))
        app_meta = {
            "app_name": response_json.get("app_name"),
            "app_uri": response_json.get("app_uri"),
            "scopes": scopes or None,
        }
        break

    oauth2_params = extract_twitter_oauth2_from_url(oauth_authorize_url, source_name="HAR")
    return oauth2_params, app_meta


async def run_twitter_oauth_bind(
    *,
    auth_token: str,
    ct0: str = "",
    har_file: str | Path | None = None,
    proxy_url: str | None = None,
    user_agent: str | None = None,
    impersonate: str | None = None,
    oauth2_params: dict[str, str] | None = None,
    require_oauth2: bool = False,
) -> dict[str, Any]:
    normalized_token = (auth_token or "").strip()
    normalized_ct0 = (ct0 or "").strip()
    normalized_user_agent = (user_agent or "").strip()
    normalized_impersonate = (impersonate or "").strip().lower()
    resolved_impersonate = normalized_impersonate or _resolve_twitter_impersonate(normalized_user_agent)
    normalized_user_agent = _normalize_user_agent_for_impersonate(normalized_user_agent, resolved_impersonate or "")
    resolved_headers = _build_twitter_headers(normalized_user_agent, resolved_impersonate or "")
    if not normalized_token:
        raise TwitterError("twitter_auth_token is empty")

    effective_oauth2_params: dict[str, str] | None = None
    app_meta: dict[str, Any] = {}
    mode = "token_only"

    if oauth2_params:
        effective_oauth2_params = dict(oauth2_params)
        mode = "oauth2_rewards"

    normalized_har = str(har_file or "").strip()
    if normalized_har and effective_oauth2_params is None:
        effective_oauth2_params, app_meta = extract_twitter_oauth2_from_har(normalized_har)
        mode = "oauth2_har"

    if require_oauth2 and effective_oauth2_params is None:
        raise TwitterError("OAuth2 params were not prepared, twitter can not be connected to rewards")

    account = TwitterAccount(
        auth_token=normalized_token,
        ct0=normalized_ct0 or None,
    )

    client_kwargs: dict[str, Any] = {
        "account": account,
        "wait_on_rate_limit": False,
        "auto_relogin": False,
        "update_account_info_on_startup": False,
    }
    if proxy_url:
        client_kwargs["proxy"] = proxy_url
    if resolved_impersonate:
        client_kwargs["impersonate"] = resolved_impersonate
    if resolved_headers:
        client_kwargs["headers"] = resolved_headers

    try:
        async with TwitterClient(**client_kwargs) as twitter_client:
            if resolved_headers:
                try:
                    twitter_client._session.headers.update(resolved_headers)
                except Exception:  # noqa: BLE001
                    pass
            auth_code = ""
            if effective_oauth2_params:
                auth_code = await twitter_client.oauth2(**effective_oauth2_params)
            account_data: dict[str, Any] = {}
            try:
                await twitter_client.update_account_info()
                account_data = {
                    "id": twitter_client.account.id,
                    "username": twitter_client.account.username,
                    "name": twitter_client.account.name,
                }
            except Exception:  # noqa: BLE001
                account_data = {}
    except Exception as exc:  # noqa: BLE001
        error_text = str(exc)
        if _is_blocked_or_suspended_error(error_text):
            return {
                "ok": False,
                "skipped": True,
                "message": f"twitter account is blocked/suspended: {error_text}",
                "mode": mode,
            }
        raise TwitterError(f"Twitter oauth bind failed: {error_text}") from exc

    return {
        "ok": True,
        "mode": mode,
        "auth_code": auth_code,
        "auth_code_prefix": _mask_value(auth_code) if auth_code else "",
        "oauth2": (
            {
                "client_id": effective_oauth2_params["client_id"],
                "redirect_uri": effective_oauth2_params["redirect_uri"],
                "state": effective_oauth2_params["state"],
                "scope": effective_oauth2_params["scope"],
                "response_type": effective_oauth2_params["response_type"],
                "code_challenge_method": effective_oauth2_params["code_challenge_method"],
            }
            if effective_oauth2_params
            else None
        ),
        "app": app_meta,
        "account": account_data,
    }


async def finalize_rewards_twitter_oauth_callback(
    *,
    http: HttpClient,
    redirect_uri: str,
    state: str,
    auth_code: str,
) -> dict[str, Any]:
    normalized_redirect_uri = str(redirect_uri).strip()
    normalized_state = str(state).strip()
    normalized_code = str(auth_code).strip()
    if not normalized_redirect_uri:
        raise TwitterError("redirect_uri is required for oauth callback finalization")
    if not normalized_state:
        raise TwitterError("state is required for oauth callback finalization")
    if not normalized_code:
        raise TwitterError("auth_code is required for oauth callback finalization")

    separator = "&" if "?" in normalized_redirect_uri else "?"
    callback_url = (
        f"{normalized_redirect_uri}{separator}"
        + urlencode(
            {
                "state": normalized_state,
                "code": normalized_code,
            }
        )
    )

    response = await http.request(
        "GET",
        callback_url,
        headers=http.build_headers(
            accept="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            referer="https://x.com/",
        ),
        expected_statuses=(200, 301, 302, 303, 307, 308),
    )
    return {
        "ok": True,
        "status": response.status,
        "callback_url_prefix": _mask_value(callback_url, keep=64),
    }
