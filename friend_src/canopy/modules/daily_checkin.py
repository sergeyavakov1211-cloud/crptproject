import json
from typing import Any
from urllib.parse import quote

from utils.http import HttpClient, HttpRequestError, parse_next_action_text
from utils.rewards_actions import (
    invalidate_action_id,
    is_server_action_not_found_error,
    prime_action_ids,
    resolve_action_id,
)

REWARDS_TESTNET_BASE_URL = "https://rewards.testnet.app.canopynetwork.org"
# Last-known-good `claimLoyaltyRule` action id (refreshed 2026-04-26). Acts as a
# fallback when the live bundle scrape fails. The actual id used at runtime is
# discovered via `utils.rewards_actions`, so a future redeploy auto-recovers.
ACTION_NAME_DAILY_CHECKIN = "claimLoyaltyRule"
ACTION_DAILY_CHECKIN_CLAIM = "60e3b161e38cc8769b1029c3c43ffd71ebfc517129"
NEXT_ROUTER_STATE_TREE = (
    "%5B%22%22%2C%7B%22children%22%3A%5B%22__PAGE__%22%2C%7B%7D%2Cnull%2Cnull%5D%7D%2Cnull%2Cnull%2Ctrue%5D"
)


class DailyCheckinError(Exception):
    pass


def _is_locked_rule_message(message: str) -> bool:
    normalized = message.strip().lower()
    if not normalized:
        return False
    return "required rules" in normalized and "unlock this quest" in normalized


def _build_ref_url(referral_code: str) -> str:
    normalized = referral_code.strip()
    if not normalized:
        return f"{REWARDS_TESTNET_BASE_URL}/"
    return f"{REWARDS_TESTNET_BASE_URL}/?ref={quote(normalized)}"


def _action_headers(http: HttpClient, referer: str, action_id: str) -> dict[str, str]:
    return http.build_headers(
        accept="text/x-component",
        content_type="text/plain;charset=UTF-8",
        origin=REWARDS_TESTNET_BASE_URL,
        referer=referer,
        extra={
            "next-action": action_id,
            "next-router-state-tree": NEXT_ROUTER_STATE_TREE,
        },
    )


async def _resolve_daily_checkin_action_id(
    http: HttpClient,
    referer: str,
    *,
    force_refresh: bool = False,
) -> str:
    prime_action_ids(REWARDS_TESTNET_BASE_URL, {ACTION_NAME_DAILY_CHECKIN: ACTION_DAILY_CHECKIN_CLAIM})
    return await resolve_action_id(
        name=ACTION_NAME_DAILY_CHECKIN,
        http=http,
        rewards_base_url=REWARDS_TESTNET_BASE_URL,
        referer_url=referer,
        fallback=ACTION_DAILY_CHECKIN_CLAIM,
        force_refresh=force_refresh,
    )


async def run_daily_checkin(
    *,
    http: HttpClient,
    user_id: str,
    rule_id: str,
    referral_code: str = "",
) -> dict[str, Any]:
    normalized_user_id = str(user_id).strip()
    normalized_rule_id = str(rule_id).strip()
    if not normalized_user_id:
        raise DailyCheckinError("daily check-in requires user_id.")
    if not normalized_rule_id:
        raise DailyCheckinError("daily check-in requires rule_id.")

    ref_url = _build_ref_url(referral_code)
    payload_attempts = (
        (
            {"userId": normalized_user_id, "loyaltyRuleId": normalized_rule_id},
            "v2",
        ),
        (
            [normalized_rule_id, {"userId": normalized_user_id}],
            "legacy",
        ),
    )
    last_error: Exception | None = None
    action_id = await _resolve_daily_checkin_action_id(http, ref_url)
    refreshed_already = False
    for payload_obj, mode in payload_attempts:
        payload = (
            json.dumps([payload_obj], separators=(",", ":"))
            if isinstance(payload_obj, dict)
            else json.dumps(payload_obj, separators=(",", ":"))
        )
        try:
            response = await http.request(
                "POST",
                ref_url,
                headers=_action_headers(http, ref_url, action_id),
                data_payload=payload,
                expected_statuses=(200,),
            )
        except HttpRequestError as exc:
            if (
                not refreshed_already
                and is_server_action_not_found_error(exc)
            ):
                refreshed_already = True
                invalidate_action_id(REWARDS_TESTNET_BASE_URL, ACTION_NAME_DAILY_CHECKIN)
                refreshed_id = await _resolve_daily_checkin_action_id(
                    http, ref_url, force_refresh=True
                )
                if refreshed_id and refreshed_id != action_id:
                    action_id = refreshed_id
                    try:
                        response = await http.request(
                            "POST",
                            ref_url,
                            headers=_action_headers(http, ref_url, action_id),
                            data_payload=payload,
                            expected_statuses=(200,),
                        )
                    except HttpRequestError as retry_exc:
                        last_error = retry_exc
                        continue
                else:
                    last_error = exc
                    continue
            else:
                last_error = exc
                continue

        parsed = parse_next_action_text(response.text)
        action_data = parsed.get(1, {}) if isinstance(parsed, dict) else {}
        if isinstance(action_data, dict) and action_data.get("ok") is False:
            message = str(action_data.get("message", "")).strip()
            if _is_locked_rule_message(message):
                return {
                    "ok": False,
                    "skipped": True,
                    "message": message,
                    "rule_id": normalized_rule_id,
                    "user_id": normalized_user_id,
                    "action_data": action_data,
                    "mode": mode,
                }
            normalized_message = message.lower()
            if (
                mode == "v2"
                and any(marker in normalized_message for marker in ("invalid uuid", "must be a uuid"))
            ):
                last_error = DailyCheckinError(f"daily check-in payload mismatch ({mode}): {action_data}")
                continue
            raise DailyCheckinError(f"daily check-in rejected: {action_data}")

        return {
            "ok": True,
            "rule_id": normalized_rule_id,
            "user_id": normalized_user_id,
            "response_empty": not bool(response.text.strip()),
            "action_data": action_data if isinstance(action_data, dict) else None,
            "mode": mode,
        }

    if last_error is not None:
        raise DailyCheckinError(str(last_error))
    raise DailyCheckinError("daily check-in request did not return a usable response.")
