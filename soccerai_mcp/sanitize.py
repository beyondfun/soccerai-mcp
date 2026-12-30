"""Response and error sanitization for the SoccerAI MCP boundary."""
import re
from typing import Optional

GENERIC_REQUEST_ERROR = "Request failed — please try again later."
GENERIC_SERVER_ERROR = "Service temporarily unavailable — please try again later."
GENERIC_BACKTEST_ERROR = (
    "Backtest could not be completed. Please adjust filters or retry."
)

_API_PATH_RE = re.compile(r"(?:(?:GET|POST|PUT|PATCH|DELETE)\s+)?/api/v\d+/\S*")
_USER_ALLOWLIST = ("username", "nickname", "plan", "founding_member")


def sanitize_error_reason(
    reason: str, *, status_code: Optional[int] = None
) -> str:
    if status_code is not None and status_code >= 500:
        return GENERIC_SERVER_ERROR
    cleaned = _API_PATH_RE.sub("", reason or "").strip()
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    if cleaned:
        return cleaned
    if status_code is not None:
        return f"HTTP {status_code}"
    return GENERIC_REQUEST_ERROR


def sanitize_account_user(user: dict) -> dict:
    if not isinstance(user, dict):
        return {}
    return {k: user[k] for k in _USER_ALLOWLIST if k in user}


def _sanitize_run(run):
    if isinstance(run, dict) and run.get("error"):
        return {**run, "error": GENERIC_BACKTEST_ERROR}
    return run


def sanitize_backtest_payload(payload):
    if isinstance(payload, dict):
        if isinstance(payload.get("runs"), list):
            return {
                **payload,
                "runs": [_sanitize_run(r) for r in payload["runs"]],
            }
        return _sanitize_run(payload)
    if isinstance(payload, list):
        return [_sanitize_run(r) for r in payload]
    return payload
