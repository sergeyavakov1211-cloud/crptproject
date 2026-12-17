import json
import re
import asyncio
from typing import Any

from utils.http import HttpClient, HttpRequestError, parse_next_action_text
from utils.rewards_actions import (
    invalidate_action_id,
    is_server_action_not_found_error,
    prime_action_ids,
    resolve_action_id,
)

REWARDS_BASE_URL = "https://rewards.canopynetwork.org"

# Action names exposed by the rewards Next.js bundle. The hashes are rotated on
# every redeploy, so they are resolved at runtime via `utils.rewards_actions`.
# The constants below are last-known-good fallbacks (refreshed 2026-04-26) used
# only when the live bundle scrape fails.
ACTION_NAME_CLAIM_RULE = "claimLoyaltyRule"
ACTION_NAME_CREATE_REFERRAL_CODE = "createReferralCode"
ACTION_NAME_HOME_USER_DATA = "getHomeUserData"

ACTION_CLAIM_RULE_V2 = "60e3b161e38cc8769b1029c3c43ffd71ebfc517129"
ACTION_CLAIM_RULE_LEGACY = "60e3b161e38cc8769b1029c3c43ffd71ebfc517129"
ACTION_CREATE_REFERRAL_CODE = "409ab3a8cac8df18bec8d09b23932e8ec94fe7ef2f"
ACTION_FETCH_PROCESSING = "40623c27b34e6320819c8521114c99912517393153"
ACTION_FETCH_REWARDS_PROFILE = "40623c27b34e6320819c8521114c99912517393153"

_ACTION_NAME_FALLBACKS: dict[str, str] = {
    ACTION_NAME_CLAIM_RULE: ACTION_CLAIM_RULE_V2,
    ACTION_NAME_CREATE_REFERRAL_CODE: ACTION_CREATE_REFERRAL_CODE,
    ACTION_NAME_HOME_USER_DATA: ACTION_FETCH_PROCESSING,
}


def _seed_known_action_ids(rewards_base_url: str) -> None:
    prime_action_ids(rewards_base_url, _ACTION_NAME_FALLBACKS)


async def _resolve_action_id(
    *,
    http: HttpClient,
    rewards_base_url: str,
    referer_url: str,
    name: str,
    force_refresh: bool = False,
) -> str:
    _seed_known_action_ids(rewards_base_url)
    fallback = _ACTION_NAME_FALLBACKS.get(name, "")
    return await resolve_action_id(
        name=name,
        http=http,
        rewards_base_url=rewards_base_url,
        referer_url=referer_url,
        fallback=fallback,
        force_refresh=force_refresh,
    )


async def _post_rewards_action(
    *,
    http: HttpClient,
    rewards_base_url: str,
    referer_url: str,
    action_name: str,
    payload: str,
):
    """POST a server action and transparently re-discover the id on a stale 404.

    Returns the `HttpResponseData`. Raises the original `HttpRequestError` if
    discovery does not yield a fresh id (or the retry also fails).
    """
    action_id = await _resolve_action_id(
        http=http,
        rewards_base_url=rewards_base_url,
        referer_url=referer_url,
        name=action_name,
    )
    try:
        return await http.request(
            "POST",
            f"{rewards_base_url}/",
            headers=_action_headers(http, action_id, referer_url, rewards_base_url),
            data_payload=payload,
        )
    except HttpRequestError as exc:
        if not is_server_action_not_found_error(exc):
            raise
        invalidate_action_id(rewards_base_url)
        refreshed_id = await _resolve_action_id(
            http=http,
            rewards_base_url=rewards_base_url,
            referer_url=referer_url,
            name=action_name,
            force_refresh=True,
        )
        if not refreshed_id or refreshed_id == action_id:
            raise
        return await http.request(
            "POST",
            f"{rewards_base_url}/",
            headers=_action_headers(http, refreshed_id, referer_url, rewards_base_url),
            data_payload=payload,
        )
NEXT_ROUTER_STATE_TREE = (
    "%5B%22%22%2C%7B%22children%22%3A%5B%22__PAGE__%22%2C%7B%7D%2Cnull%2Cnull%5D%7D%2Cnull%2Cnull%2Ctrue%5D"
)
POINTS_HTML_RE = re.compile(
    r"<span[^>]*class=[\"'][^\"']*text-emerald-400[^\"']*font-mono[^\"']*[\"'][^>]*>\s*([0-9][0-9\s,._]*)\s*</span>",
    re.IGNORECASE,
)
POINTS_JSON_RE = re.compile(
    r"[\"'](?:points|pointBalance|loyaltyPoints|totalPoints)[\"']\s*:\s*[\"']?([0-9][0-9\s,._]*)[\"']?",
    re.IGNORECASE,
)


class ClaimError(Exception):
    pass


COMPLETED_RULE_STATUSES = {"completed", "claimed", "success", "done"}
NON_RETRYABLE_CLAIM_REJECTION_MARKERS = (
    "please complete other required rules to unlock this quest",
    "this quest is view-only on this site",
    "already completed",
    "already claimed",
)


def _action_headers(http: HttpClient, action_id: str, referer: str, rewards_base_url: str) -> dict[str, str]:
    normalized_base_url = str(rewards_base_url).strip().rstrip("/")
    return http.build_headers(
        accept="text/x-component",
        content_type="text/plain;charset=UTF-8",
        origin=normalized_base_url,
        referer=referer,
        extra={
            "next-action": action_id,
            "next-router-state-tree": NEXT_ROUTER_STATE_TREE,
        },
    )


def _extract_claim_rejection_message(action_data: dict[str, Any]) -> str:
    if not isinstance(action_data, dict):
        return ""
    direct_message = str(action_data.get("message") or "").strip()
    if direct_message:
        return direct_message
    error_payload = action_data.get("error")
    if isinstance(error_payload, dict):
        nested = str(
            error_payload.get("message")
            or error_payload.get("error")
            or error_payload.get("code")
            or ""
        ).strip()
        if nested:
            return nested
    return str(error_payload or "").strip()


def _is_non_retryable_claim_rejection(message: str) -> bool:
    text = str(message or "").strip().lower()
    if not text:
        return False
    return any(marker in text for marker in NON_RETRYABLE_CLAIM_REJECTION_MARKERS)


def _is_truthy_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        normalized = value.strip().lower()
        return normalized in {"1", "true", "yes", "y", "ok", "connected", "active", "verified"}
    return False


def _parse_int_value(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value != value:
            return None
        return int(value)
    try:
        return int(str(value))
    except (TypeError, ValueError):
        text = str(value or "").strip()
        if not text:
            return None
        normalized = text.replace(",", "").replace("_", "")
        try:
            return int(float(normalized))
        except (TypeError, ValueError):
            return None


def _extract_numeric_from_candidate(value: Any) -> int | None:
    parsed = _parse_int_value(value)
    if parsed is not None:
        return parsed
    if isinstance(value, dict):
        for key in ("amount", "value", "total", "balance", "count", "score"):
            nested = _parse_int_value(value.get(key))
            if nested is not None:
                return nested
    return None


def _extract_points_from_account(account: dict[str, Any]) -> int | None:
    preferred_keys = (
        "amount",
        "points",
        "point",
        "balance",
        "pointBalance",
        "point_balance",
        "loyaltyPoints",
        "loyalty_points",
        "currentPoints",
        "current_points",
        "totalPoints",
        "total_points",
        "rewardPoints",
        "reward_points",
        "xp",
        "score",
    )
    for key in preferred_keys:
        parsed = _extract_numeric_from_candidate(account.get(key))
        if parsed is not None:
            return parsed

    for container_key in (
        "pointsData",
        "points_data",
        "summary",
        "stats",
        "metrics",
        "totals",
        "balances",
        "loyalty",
    ):
        nested = account.get(container_key)
        if not isinstance(nested, dict):
            continue
        for key in preferred_keys:
            parsed = _extract_numeric_from_candidate(nested.get(key))
            if parsed is not None:
                return parsed

    stack: list[Any] = [account]
    visited = 0
    while stack and visited < 300:
        visited += 1
        current = stack.pop()
        if isinstance(current, dict):
            for raw_key, raw_value in current.items():
                key = str(raw_key).strip().lower()
                if "point" in key or key in {"xp", "score"}:
                    parsed = _extract_numeric_from_candidate(raw_value)
                    if parsed is not None:
                        return parsed
                if isinstance(raw_value, (dict, list)):
                    stack.append(raw_value)
        elif isinstance(current, list):
            for item in current:
                if isinstance(item, (dict, list)):
                    stack.append(item)

    return None


def _has_twitter_connection_in_socials(source: dict[str, Any]) -> bool:
    social_keys = (
        "socialAccounts",
        "social_accounts",
        "socials",
        "linkedAccounts",
        "connections",
    )
    for key in social_keys:
        social_items = source.get(key)
        if not isinstance(social_items, list):
            continue
        for item in social_items:
            if not isinstance(item, dict):
                continue
            provider = str(item.get("provider") or item.get("name") or item.get("type") or "").strip().lower()
            if provider not in {"twitter", "x"}:
                continue
            if _is_truthy_flag(item.get("connected")):
                return True
            if _is_truthy_flag(item.get("isConnected")):
                return True
            if _is_truthy_flag(item.get("active")):
                return True
            username = str(
                item.get("username")
                or item.get("screenName")
                or item.get("handle")
                or ""
            ).strip()
            if username:
                return True
    return False


def _extract_twitter_connected(account: dict[str, Any], user: dict[str, Any], meta: dict[str, Any]) -> bool:
    direct_flag_keys = (
        "twitterConnected",
        "isTwitterConnected",
        "xConnected",
        "isXConnected",
    )
    for source in (meta, user, account):
        for key in direct_flag_keys:
            if _is_truthy_flag(source.get(key)):
                return True
        if _has_twitter_connection_in_socials(source):
            return True
    return False


def _extract_primary_action_payload(parsed: dict[int, Any]) -> dict[str, Any]:
    if not isinstance(parsed, dict):
        return {}

    preferred = parsed.get(1)
    if isinstance(preferred, dict):
        return preferred

    for index in sorted(parsed):
        candidate = parsed.get(index)
        if isinstance(candidate, dict):
            return candidate
        if isinstance(candidate, list):
            first_dict = next((item for item in candidate if isinstance(item, dict)), None)
            if isinstance(first_dict, dict):
                return first_dict
    return {}


def _iter_nested_dicts(root: Any, max_nodes: int = 400):
    stack: list[Any] = [root]
    visited = 0
    while stack and visited < max_nodes:
        visited += 1
        current = stack.pop()
        if isinstance(current, dict):
            yield current
            for value in current.values():
                if isinstance(value, (dict, list)):
                    stack.append(value)
        elif isinstance(current, list):
            for value in current:
                if isinstance(value, (dict, list)):
                    stack.append(value)


def _first_dict_from_branch(value: Any) -> dict[str, Any]:
    current: Any = value
    for _ in range(20):
        if isinstance(current, list):
            first_dict = next((item for item in current if isinstance(item, dict)), None)
            if isinstance(first_dict, dict):
                current = first_dict
                continue
            return {}
        if not isinstance(current, dict):
            return {}
        data_value = current.get("data")
        if isinstance(data_value, (list, dict)):
            current = data_value
            continue
        return dict(current)
    if isinstance(current, dict):
        return dict(current)
    return {}


def _extract_first_value_by_keys(root: Any, wanted_keys: set[str], max_nodes: int = 500) -> Any:
    stack: list[Any] = [root]
    visited = 0
    while stack and visited < max_nodes:
        visited += 1
        current = stack.pop()
        if isinstance(current, dict):
            for raw_key, raw_value in current.items():
                key = str(raw_key).strip().lower()
                if key in wanted_keys and raw_value not in (None, "", [], {}):
                    return raw_value
                if isinstance(raw_value, (dict, list)):
                    stack.append(raw_value)
        elif isinstance(current, list):
            for item in current:
                if isinstance(item, (dict, list)):
                    stack.append(item)
    return None


def _extract_rule_id_from_processing_item(item: dict[str, Any]) -> str:
    direct_keys = ("loyaltyRuleId", "ruleId", "rule_id", "loyalty_rule_id")
    for key in direct_keys:
        value = str(item.get(key) or "").strip()
        if value:
            return value

    for key in ("loyaltyRule", "rule", "task", "quest"):
        nested = item.get(key)
        if isinstance(nested, dict):
            for nested_key in ("id", "loyaltyRuleId", "ruleId", "rule_id", "loyalty_rule_id"):
                value = str(nested.get(nested_key) or "").strip()
                if value:
                    return value

    fallback = _extract_first_value_by_keys(
        item,
        {
            "loyaltyruleid",
            "ruleid",
            "rule_id",
            "loyalty_rule_id",
        },
    )
    if fallback is not None:
        value = str(fallback).strip()
        if value:
            return value
    return ""


def _extract_status_from_processing_item(item: dict[str, Any]) -> str:
    for key in ("status", "completionStatus", "completion_status", "state", "result"):
        value = str(item.get(key) or "").strip()
        if value:
            return value.lower()

    bool_status = _extract_first_value_by_keys(item, {"iscompleted", "completed", "is_complete"})
    if isinstance(bool_status, bool):
        return "completed" if bool_status else "pending"
    if isinstance(bool_status, (int, float)):
        return "completed" if int(bool_status) != 0 else "pending"
    if isinstance(bool_status, str):
        normalized = bool_status.strip().lower()
        if normalized in {"1", "true", "yes", "done", "completed"}:
            return "completed"
        if normalized in {"0", "false", "no", "pending", "in_progress"}:
            return "pending"

    fallback = _extract_first_value_by_keys(
        item,
        {"status", "completionstatus", "state", "result"},
    )
    if fallback is not None:
        value = str(fallback).strip().lower()
        if value:
            return value
    return ""


def _extract_processing_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    def _as_dict_items(value: Any) -> list[dict[str, Any]]:
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
        if isinstance(value, dict):
            return [value]
        return []

    if not isinstance(payload, dict):
        return []

    direct_candidates: list[Any] = [
        payload.get("processingStatus"),
        payload.get("processing_status"),
        payload.get("processing"),
        payload.get("status"),
        payload,
    ]
    for candidate in direct_candidates:
        if not isinstance(candidate, dict):
            continue
        for key in ("data", "items", "processingItems", "processing_items", "rows", "list"):
            items = _as_dict_items(candidate.get(key))
            if items:
                return items

    for nested in _iter_nested_dicts(payload):
        for key in ("processingStatus", "processing_status", "processing"):
            branch = nested.get(key)
            if isinstance(branch, dict):
                for items_key in ("data", "items", "processingItems", "processing_items", "rows", "list"):
                    items = _as_dict_items(branch.get(items_key))
                    if items:
                        return items

        for key in ("data", "items", "processingItems", "processing_items"):
            items = _as_dict_items(nested.get(key))
            if items:
                return items

    return []


def _extract_points_from_text_payload(payload_text: str) -> int | None:
    text = str(payload_text or "")
    if not text:
        return None
    normalized_text = text.replace("\\/", "/")
    for pattern in (POINTS_HTML_RE, POINTS_JSON_RE):
        matched = pattern.search(normalized_text)
        if not matched:
            continue
        parsed = _parse_int_value(matched.group(1))
        if parsed is not None:
            return parsed
    return None


async def fetch_rewards_profile(
    *,
    http: HttpClient,
    user_id: str,
    referer_url: str,
    rewards_base_url: str = REWARDS_BASE_URL,
    wallet_address: str | None = None,
) -> dict[str, Any]:
    normalized_base_url = str(rewards_base_url).strip().rstrip("/") or REWARDS_BASE_URL
    normalized_wallet = str(wallet_address or "").strip().lower()
    payload_obj: dict[str, Any] = {
        "userId": str(user_id),
        "userGroupId": "$undefined",
        "walletAddress": normalized_wallet or "$undefined",
        "includeRank": True,
        "completionRuleIds": [],
        "skipCache": False,
    }
    payload = json.dumps([payload_obj], separators=(",", ":"))
    response = await _post_rewards_action(
        http=http,
        rewards_base_url=normalized_base_url,
        referer_url=referer_url,
        action_name=ACTION_NAME_HOME_USER_DATA,
        payload=payload,
    )
    parsed = parse_next_action_text(response.text)
    data = _extract_primary_action_payload(parsed)

    rows_raw = data.get("data") if isinstance(data, dict) else None
    rows = (
        [row for row in rows_raw if isinstance(row, dict)]
        if isinstance(rows_raw, list)
        else []
    )
    account = rows[0] if rows else {}
    if not account and isinstance(data.get("account"), dict):
        account = _first_dict_from_branch(data["account"])
    account_rank = _first_dict_from_branch(data.get("accountRank"))
    if not account and isinstance(data.get("profile"), dict):
        profile_payload = data.get("profile") or {}
        if isinstance(profile_payload.get("account"), dict):
            account = _first_dict_from_branch(profile_payload["account"])
        else:
            account = dict(profile_payload)
    if not account:
        for candidate in _iter_nested_dicts(data):
            if isinstance(candidate.get("user"), dict):
                account = candidate
                if _extract_points_from_account(candidate) is not None:
                    break

    user = account.get("user") if isinstance(account.get("user"), dict) else {}
    if not user and isinstance(data.get("user"), dict):
        user = _first_dict_from_branch(data.get("user"))
    user_metadata = user.get("userMetadata") if isinstance(user.get("userMetadata"), list) else []
    meta = user_metadata[0] if user_metadata and isinstance(user_metadata[0], dict) else {}
    if not meta and isinstance(data.get("meta"), dict):
        meta = dict(data.get("meta") or {})
    twitter_user = str(
        meta.get("twitterUser")
        or meta.get("xUser")
        or user.get("twitterUser")
        or user.get("xUser")
        or account.get("twitterUser")
        or account.get("xUser")
        or ""
    ).strip()
    twitter_connected = bool(twitter_user) or _extract_twitter_connected(account, user, meta)
    wallet_address = str(
        user.get("walletAddress")
        or account.get("walletAddress")
        or meta.get("walletAddress")
        or ""
    ).strip().lower()
    points = _extract_points_from_account(account)
    if points is None:
        for source in (account_rank, user, meta, data):
            if isinstance(source, dict):
                points = _extract_points_from_account(source)
                if points is not None:
                    break
    if points is None:
        points = _extract_points_from_text_payload(response.text)
    loyalty_currency_id = str(account.get("loyaltyCurrencyId") or "").strip()
    if not loyalty_currency_id:
        loyalty_currency_id = str(data.get("loyaltyCurrencyId") or "").strip()
    points_updated_at = str(
        account.get("updatedAt")
        or data.get("updatedAt")
        or meta.get("updatedAt")
        or ""
    ).strip()
    return {
        "raw": data,
        "account": account,
        "user": user,
        "meta": meta,
        "twitter_user": twitter_user,
        "twitter_connected": twitter_connected,
        "wallet_address": wallet_address,
        "points": points,
        "loyalty_currency_id": loyalty_currency_id,
        "points_updated_at": points_updated_at,
    }


async def fetch_referral_code(
    *,
    http: HttpClient,
    user_id: str,
    rule_id: str,
    referer_url: str,
    rewards_base_url: str = REWARDS_BASE_URL,
) -> str:
    normalized_base_url = str(rewards_base_url).strip().rstrip("/") or REWARDS_BASE_URL
    payload = json.dumps(
        [{"userId": str(user_id), "loyaltyRuleId": str(rule_id)}],
        separators=(",", ":"),
    )
    action_attempts = [ACTION_NAME_CREATE_REFERRAL_CODE, ACTION_NAME_CLAIM_RULE]
    last_error: Exception | None = None
    for action_name in action_attempts:
        try:
            response = await _post_rewards_action(
                http=http,
                rewards_base_url=normalized_base_url,
                referer_url=referer_url,
                action_name=action_name,
                payload=payload,
            )
        except HttpRequestError as exc:
            last_error = exc
            continue
        except LookupError as exc:
            last_error = ClaimError(str(exc))
            continue

        parsed = parse_next_action_text(response.text)
        action_data = _extract_primary_action_payload(parsed)
        if isinstance(action_data, dict):
            referral_code = str(
                action_data.get("referralCode")
                or action_data.get("referral_code")
                or ""
            ).strip()
            if referral_code:
                return referral_code
            if action_data.get("ok") is False:
                last_error = ClaimError(f"create referral rejected: {action_data}")
                continue
        if response.text.strip():
            last_error = ClaimError(
                f"referralCode was not returned by rewards action (name={action_name})"
            )
            continue
        last_error = ClaimError("referralCode was not returned by rewards action.")

    if last_error is not None:
        raise ClaimError(str(last_error))
    raise ClaimError("referralCode was not returned by rewards action.")


async def run_claim(
    *,
    http: HttpClient,
    user_id: str,
    rule_id: str,
    referer_url: str,
    rewards_base_url: str = REWARDS_BASE_URL,
    wallet_address: str | None = None,
    verify_completion: bool = False,
    verify_max_polls: int = 3,
    verify_poll_interval_sec: float = 1.2,
) -> dict[str, Any]:
    normalized_base_url = str(rewards_base_url).strip().rstrip("/") or REWARDS_BASE_URL
    attempts = [
        (
            ACTION_NAME_CLAIM_RULE,
            json.dumps([{"userId": user_id, "loyaltyRuleId": rule_id}], separators=(",", ":")),
            "v2",
        ),
        (
            ACTION_NAME_CLAIM_RULE,
            json.dumps([rule_id, {"userId": user_id}], separators=(",", ":")),
            "legacy",
        ),
    ]

    last_error: Exception | None = None
    for action_name, payload, mode in attempts:
        try:
            response = await _post_rewards_action(
                http=http,
                rewards_base_url=normalized_base_url,
                referer_url=referer_url,
                action_name=action_name,
                payload=payload,
            )
        except HttpRequestError as exc:
            last_error = exc
            continue
        except LookupError as exc:
            last_error = ClaimError(str(exc))
            continue

        parsed = parse_next_action_text(response.text)
        action_data = _extract_primary_action_payload(parsed)
        if isinstance(action_data, dict):
            if action_data.get("ok") is False:
                rejection_message = _extract_claim_rejection_message(action_data)
                if _is_non_retryable_claim_rejection(rejection_message):
                    return {
                        "ok": False,
                        "skipped": True,
                        "rule_id": rule_id,
                        "mode": mode,
                        "message": rejection_message or "claim rejected",
                        "rejection": action_data,
                    }
                last_error = ClaimError(f"Claim rejected: {action_data}")
                continue
            if action_data.get("ok") is True:
                result = {
                    "ok": True,
                    "rule_id": rule_id,
                    "message": action_data.get("message"),
                    "mode": mode,
                }
                if verify_completion:
                    return await _verify_claim_completion(
                        http=http,
                        result=result,
                        user_id=user_id,
                        wallet_address=wallet_address,
                        rule_id=rule_id,
                        referer_url=referer_url,
                        rewards_base_url=normalized_base_url,
                        max_polls=verify_max_polls,
                        poll_interval_sec=verify_poll_interval_sec,
                    )
                return result
        if not response.text.strip():
            result = {
                "ok": True,
                "rule_id": rule_id,
                "message": "accepted",
                "mode": mode,
            }
            if verify_completion:
                return await _verify_claim_completion(
                    http=http,
                    result=result,
                    user_id=user_id,
                    wallet_address=wallet_address,
                    rule_id=rule_id,
                    referer_url=referer_url,
                    rewards_base_url=normalized_base_url,
                    max_polls=verify_max_polls,
                    poll_interval_sec=verify_poll_interval_sec,
                )
            return result
        result = {
            "ok": True,
            "rule_id": rule_id,
            "message": "accepted",
            "mode": mode,
            "raw": response.text[:400],
        }
        if verify_completion:
            return await _verify_claim_completion(
                http=http,
                result=result,
                user_id=user_id,
                wallet_address=wallet_address,
                rule_id=rule_id,
                referer_url=referer_url,
                rewards_base_url=normalized_base_url,
                max_polls=verify_max_polls,
                poll_interval_sec=verify_poll_interval_sec,
            )
        return result

    if last_error is not None:
        raise ClaimError(str(last_error))
    raise ClaimError("Claim request did not return a usable response.")


async def _verify_claim_completion(
    *,
    http: HttpClient,
    result: dict[str, Any],
    user_id: str,
    wallet_address: str | None,
    rule_id: str,
    referer_url: str,
    rewards_base_url: str,
    max_polls: int,
    poll_interval_sec: float,
) -> dict[str, Any]:
    normalized_wallet = str(wallet_address or "").strip().lower()
    if not normalized_wallet:
        raise ClaimError("Claim completion verification requires wallet_address.")

    last_status_item: dict[str, Any] | None = None
    seen_any_status = False
    for attempt in range(max(max_polls, 1)):
        status_data = await fetch_claim_status(
            http=http,
            user_id=user_id,
            wallet_address=normalized_wallet,
            completion_rule_ids=[rule_id],
            include_rank=False,
            referer_url=referer_url,
            rewards_base_url=rewards_base_url,
        )
        processing_items = status_data.get("processing_items", [])
        if processing_items:
            seen_any_status = True
        status_item = next(
            (
                item
                for item in processing_items
                if str((item or {}).get("loyaltyRuleId", "")).strip() == str(rule_id).strip()
            ),
            None,
        )
        if isinstance(status_item, dict):
            last_status_item = status_item
            status_text = str(status_item.get("status", "")).strip().lower()
            if status_text in COMPLETED_RULE_STATUSES:
                result["status_item"] = status_item
                result["verified"] = True
                return result

        if attempt < max(max_polls, 1) - 1:
            await asyncio.sleep(max(poll_interval_sec, 0.0))

    if last_status_item is None:
        return {
            **result,
            "ok": False,
            "skipped": True,
            "message": (
                f"rule_id={rule_id} is not available in processing status "
                f"(wallet/group mismatch or locked prerequisite)"
            ),
            "status_item": None,
            "verified": False,
            "has_processing_items": seen_any_status,
        }

    return {
        **result,
        "ok": False,
        "skipped": True,
        "message": (
            f"rule_id={rule_id} is not completed yet "
            f"(status={last_status_item.get('status')})"
        ),
        "status_item": last_status_item,
        "verified": False,
        "has_processing_items": seen_any_status,
    }


async def fetch_claim_status(
    *,
    http: HttpClient,
    user_id: str,
    wallet_address: str,
    completion_rule_ids: list[str],
    include_rank: bool,
    referer_url: str,
    rewards_base_url: str = REWARDS_BASE_URL,
) -> dict[str, Any]:
    normalized_base_url = str(rewards_base_url).strip().rstrip("/") or REWARDS_BASE_URL
    payload_obj = [
        {
            "userId": user_id,
            "userGroupId": "$undefined",
            "walletAddress": wallet_address.lower(),
            "includeRank": include_rank,
            "completionRuleIds": completion_rule_ids,
            "skipCache": False,
        }
    ]
    payload = json.dumps(payload_obj, separators=(",", ":"))
    response = await _post_rewards_action(
        http=http,
        rewards_base_url=normalized_base_url,
        referer_url=referer_url,
        action_name=ACTION_NAME_HOME_USER_DATA,
        payload=payload,
    )
    parsed = parse_next_action_text(response.text)
    data = _extract_primary_action_payload(parsed)
    raw_items = _extract_processing_items(data)
    processing_items: list[dict[str, Any]] = []
    for raw_item in raw_items:
        if not isinstance(raw_item, dict):
            continue
        normalized_item = dict(raw_item)
        rule_id = _extract_rule_id_from_processing_item(raw_item)
        if rule_id and not str(normalized_item.get("loyaltyRuleId") or "").strip():
            normalized_item["loyaltyRuleId"] = rule_id
        status_text = _extract_status_from_processing_item(raw_item)
        if status_text and not str(normalized_item.get("status") or "").strip():
            normalized_item["status"] = status_text
        processing_items.append(normalized_item)
    return {
        "raw": data,
        "processing_items": processing_items or [],
    }
