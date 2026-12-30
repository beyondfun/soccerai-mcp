"""Shared async HTTP client for both MCP modes.

stdio mode talks HTTPS to soccerai.io; Remote mode mounts the same client
in-process via httpx.ASGITransport(app=app). Non-2xx responses are
translated into structured status dicts so tool handlers never raise raw
HTTP errors into LLM turns.
"""
import asyncio
from typing import Optional

import httpx

from .sanitize import GENERIC_REQUEST_ERROR, sanitize_error_reason

# Plan-gated advanced filter fields.
ADVANCED_FIELDS = (
    "min_edge",
    "min_odds",
    "max_odds",
    "max_proba",
    "form_window",
    "min_home_win_rate",
    "min_away_win_rate",
    "min_form_games",
    "odds_company",
    "min_odds_drop",
    "max_book_spread",
    "min_rank_diff",
    "min_points_diff",
    "min_h2h_win_rate",
    "max_h2h_win_rate",
    "min_h2h_games",
    "min_rest_days",
    "min_rest_diff",
    "min_home_rest_days",
    "min_away_rest_days",
    "min_days_to_next",
    "min_home_goal_diff",
    "min_away_goal_diff",
    "min_home_unbeaten",
    "min_away_unbeaten",
    "min_squad_value_ratio",
)

DOSSIER_SECTIONS = ("history", "form", "stats", "lineup", "standings")

UPGRADE_URL = "https://soccerai.io/pricing?src=mcp"
SECURITY_URL = "https://soccerai.io/member/security"

ERROR_STATUSES = frozenset(
    {"upgrade_required", "quota_exceeded", "auth_required", "not_found", "error"}
)
_QUOTA_CODES = ("free_quota", "trial_quota", "quota_exceeded")
_FALLBACK_HINT = (
    "Retry filter_matches using only basic fields "
    "(days, league, competition, min_proba, sort) to show top matches now."
)


def is_error(payload) -> bool:
    """True when a request() result is a structured error, not API data."""
    return isinstance(payload, dict) and payload.get("status") in ERROR_STATUSES


class SoccerAIClient:
    def __init__(
        self,
        base_url: str = "https://soccerai.io",
        api_key: Optional[str] = None,
        app=None,
        transport=None,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        if transport is None and app is not None:
            transport = httpx.ASGITransport(app=app)
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            headers=headers,
            timeout=15.0,
            transport=transport,
        )

    @property
    def has_api_key(self) -> bool:
        return bool(self.api_key)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.aclose()

    async def request(
        self, method: str, path: str, *, params=None, json_body=None
    ) -> dict:
        try:
            resp = await self._http.request(
                method, path, params=params, json=json_body
            )
        except Exception:
            # Covers InvalidURL/UnsupportedProtocol/CookieConflict/StreamError,
            # which subclass Exception directly, not httpx.HTTPError.
            # asyncio.CancelledError is BaseException and still propagates.
            return {"status": "error", "reason": GENERIC_REQUEST_ERROR}
        if resp.is_success:
            if not resp.content:
                return {"status": "ok"}
            try:
                body = resp.json()
            except ValueError:
                return {
                    "status": "error",
                    "reason": "non-JSON response",
                    "httpStatus": resp.status_code,
                }
            if isinstance(body, dict) and "data" in body:
                return body["data"]
            return body
        return self._error_payload(resp, params)

    def _error_payload(self, resp: httpx.Response, params) -> dict:
        try:
            parsed = resp.json()
            body = parsed if isinstance(parsed, dict) else {}
        except ValueError:
            body = {}
        detail = body.get("detail")
        if isinstance(detail, dict):
            raw_reason = str(detail.get("message") or detail)
        elif detail:
            raw_reason = str(detail)
        else:
            raw_reason = f"HTTP {resp.status_code}"
        code = resp.status_code
        reason = sanitize_error_reason(raw_reason, status_code=code)
        if code == 401:
            return {
                "status": "auth_required",
                "reason": reason,
                "authUrl": SECURITY_URL,
            }
        if code == 403:
            err = body.get("code")
            if err in _QUOTA_CODES or (isinstance(err, str) and "quota" in err):
                return {
                    "status": "quota_exceeded",
                    "code": err,
                    "reason": reason,
                    "upgradeUrl": UPGRADE_URL,
                }
            if "sign-in required" in reason.lower():
                return {
                    "status": "auth_required",
                    "reason": reason,
                    "authUrl": SECURITY_URL,
                }
            return {
                "status": "upgrade_required",
                "requiredPlan": "premium" if "premium" in reason else "pro",
                "reason": reason,
                "lockedFields": sorted(
                    f for f in (params or {}) if f in ADVANCED_FIELDS
                ),
                "upgradeUrl": UPGRADE_URL,
                "fallbackHint": _FALLBACK_HINT,
            }
        if code == 404:
            return {"status": "not_found", "reason": reason}
        return {"status": "error", "reason": reason, "httpStatus": code}

    async def get_match_dossier(
        self, match_id: int, sections: Optional[list] = None
    ) -> dict:
        sections = (
            list(DOSSIER_SECTIONS) if sections is None else list(sections)
        )
        unknown = [s for s in sections if s not in DOSSIER_SECTIONS]
        if unknown:
            raise ValueError(
                f"Unknown dossier sections {unknown}; "
                f"valid: {list(DOSSIER_SECTIONS)}"
            )
        keys = ("prediction", *sections)
        paths = [f"/api/v1/predictions/{match_id}"] + [
            f"/api/v1/matches/{match_id}/{s}" for s in sections
        ]
        results = await asyncio.gather(
            *(self.request("GET", p) for p in paths)
        )
        return {"match_id": match_id, **dict(zip(keys, results))}
