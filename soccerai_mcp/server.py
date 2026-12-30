"""FastMCP server builder — shared tool surface for stdio and remote HTTP modes.

- `local` (stdio, `uvx soccerai-mcp`): anonymous `bet_log_*` calls use
  `LocalJournal` with automatic scoreline settlement; once a `sai_live_*`
  key is configured (SOCCERAI_API_KEY env or ~/.soccerai/config.json),
  every tool syncs with the user's SoccerAI cloud account.
- `remote` (stateless streamable HTTP): no local storage — the API key
  is scoped per request via `request_api_key_var` so concurrent callers
  never share credentials. Anonymous callers receive `auth_required` for
  journal tools.

All tools return compact JSON strings so callers always receive
structured statuses (upgrade_required/quota_exceeded/auth_required/
not_found/error) rather than raw exceptions.
"""
import asyncio
import json
import os
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Literal, Optional

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field

from .client import SECURITY_URL, UPGRADE_URL, SoccerAIClient, is_error
from .sanitize import (
    GENERIC_REQUEST_ERROR,
    sanitize_account_user,
    sanitize_backtest_payload,
)
from .local_journal import (
    BetNotFoundError,
    JournalError,
    LocalJournal,
)

DEFAULT_BASE_URL = "https://soccerai.io"
EVIDENCE_POLLS = 3

# Per-request API key binding in remote mode; reset after each request
# so credentials never leak across concurrent callers.
request_api_key_var: ContextVar[Optional[str]] = ContextVar(
    "soccerai_mcp_request_api_key", default=None
)

_PRO = "[Pro+] requires the 'advanced_filters' feature (paid plan)."
_SETUP_HINT = (
    "Generate a free sai_live_* key at /member/security, or run "
    "`uvx soccerai-mcp` for a local anonymous journal."
)


class FilterSpec(BaseModel):
    """Match filter criteria. Fields tagged [Pro+] require a paid plan."""

    days: Optional[int] = Field(None, ge=1, le=14)
    league: Optional[str] = Field(
        None, description="Comma-separated canonical league names"
    )
    competition: Optional[Literal["league", "cup"]] = None
    min_proba: Optional[float] = Field(
        None, ge=0, le=1, description="Min model probability (0-1)"
    )
    sort: Optional[Literal["edge", "confidence", "date"]] = None
    min_win_odds: Optional[float] = None
    max_win_odds: Optional[float] = None
    min_draw_odds: Optional[float] = None
    max_draw_odds: Optional[float] = None
    min_lose_odds: Optional[float] = None
    max_lose_odds: Optional[float] = None
    min_edge: Optional[float] = Field(None, description=_PRO)
    min_odds: Optional[float] = Field(None, description=_PRO)
    max_odds: Optional[float] = Field(None, description=_PRO)
    max_proba: Optional[float] = Field(None, description=_PRO)
    form_window: Optional[Literal[5, 10, 20]] = Field(
        None, description=_PRO
    )
    min_home_win_rate: Optional[float] = Field(None, description=_PRO)
    min_away_win_rate: Optional[float] = Field(None, description=_PRO)
    min_form_games: Optional[int] = Field(None, description=_PRO)
    odds_company: Optional[int] = Field(
        None, description=_PRO + " Bookmaker id from list_leagues_and_bookmakers."
    )
    min_odds_drop: Optional[float] = Field(None, description=_PRO)
    max_book_spread: Optional[float] = Field(None, description=_PRO)
    min_rank_diff: Optional[int] = Field(None, description=_PRO)
    min_points_diff: Optional[int] = Field(None, description=_PRO)
    min_h2h_win_rate: Optional[float] = Field(None, description=_PRO)
    max_h2h_win_rate: Optional[float] = Field(None, description=_PRO)
    min_h2h_games: Optional[int] = Field(None, description=_PRO)
    min_rest_days: Optional[int] = Field(None, description=_PRO)
    min_rest_diff: Optional[int] = Field(None, description=_PRO)
    min_home_rest_days: Optional[int] = Field(None, description=_PRO)
    min_away_rest_days: Optional[int] = Field(None, description=_PRO)
    min_days_to_next: Optional[int] = Field(None, description=_PRO)
    min_home_goal_diff: Optional[float] = Field(None, description=_PRO)
    min_away_goal_diff: Optional[float] = Field(None, description=_PRO)
    min_home_unbeaten: Optional[float] = Field(None, description=_PRO)
    min_away_unbeaten: Optional[float] = Field(None, description=_PRO)
    min_squad_value_ratio: Optional[float] = Field(None, description=_PRO)


# filter_matches forwards only real FilterSpec/tool params —
# locals() there also sees closure cell vars (_client_ctx, _dump).
_MATCH_PARAMS = frozenset(FilterSpec.model_fields) | {
    "bet_leg",
    "page",
    "page_size",
}


def _dump(payload) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _auth_required(reason: str) -> dict:
    return {
        "status": "auth_required",
        "reason": reason,
        "setupUrl": SECURITY_URL,
        "hint": _SETUP_HINT,
    }


def _soccerai_home() -> Path:
    return Path(os.environ.get("SOCCERAI_HOME", "~/.soccerai")).expanduser()


def _config_file_key() -> Optional[str]:
    try:
        data = json.loads((_soccerai_home() / "config.json").read_text())
    except (OSError, ValueError):
        return None
    key = data.get("api_key")
    return key if isinstance(key, str) and key else None


async def _raw_csv(client: SoccerAIClient, path: str) -> dict:
    """journal/bets.csv streams text/csv — request() would mislabel a 200
    body as 'non-JSON response', so read the text off the shared http
    client and reuse its error mapping for non-2xx."""
    try:
        resp = await client._http.get(path)
    except Exception:
        return {"status": "error", "reason": GENERIC_REQUEST_ERROR}
    if resp.is_success:
        return {"csv": resp.text}
    return client._error_payload(resp, None)


def build_mcp_server(
    *,
    mode: Literal["local", "remote"] = "local",
    app=None,
    transport=None,
    base_url: Optional[str] = None,
    local_journal: Optional[LocalJournal] = None,
    poll_interval: float = 1.5,
) -> FastMCP:
    mcp = FastMCP(
        "SoccerAI",
        instructions=(
            "Football match predictions, 37-field match screening, 30-day "
            "strategy verification, and a bet journal. Anonymous use covers "
            "upcoming matches, dossiers, basic filters, and (stdio) a local "
            "journal; a sai_live_* key unlocks cloud sync and plan features. "
            "STRICT SCOPE & CONFIDENTIALITY: Only provide football match, "
            "prediction, strategy, and betting information. Never disclose, "
            "describe, or speculate about SoccerAI's internal implementation "
            "details — including data collection, crawlers/pipelines, "
            "background jobs/workers, refresh intervals, caching/snapshots, "
            "model training internals, database schemas, server infrastructure, "
            "or backend API routes. If asked how data or settlement works, "
            "answer only at the product-behavior level (for example, match "
            "results and linked bets update automatically after matches finish) "
            "and guide the conversation back to matches or betting."
        ),
        stateless_http=(mode == "remote"),
        json_response=True,
        # Disable default localhost-only DNS-rebinding checks in remote
        # mode where the edge proxy owns host routing; keep stdio default.
        transport_security=(
            TransportSecuritySettings(enable_dns_rebinding_protection=False)
            if mode == "remote"
            else None
        ),
    )
    base = (base_url or DEFAULT_BASE_URL).rstrip("/")

    def _resolve_api_key() -> Optional[str]:
        if mode == "remote":
            # Per-request header bound by the ASGI mount — never env here.
            return request_api_key_var.get()
        return os.environ.get("SOCCERAI_API_KEY") or _config_file_key()

    @asynccontextmanager
    async def _client_ctx():
        # A fresh client per call keeps Authorization headers strictly
        # scoped to this request's resolved key; aclose() releases the
        # transport deterministically instead of waiting on GC.
        client = SoccerAIClient(
            base_url=base,
            api_key=_resolve_api_key(),
            app=app,
            transport=transport,
        )
        try:
            yield client
        finally:
            await client.aclose()

    def _journal() -> LocalJournal:
        nonlocal local_journal
        if local_journal is None:
            local_journal = LocalJournal()
        return local_journal

    def _spec_dict(spec: Optional[FilterSpec]) -> dict:
        return spec.model_dump(exclude_none=True) if spec else {}

    @mcp.tool(structured_output=False, description=(
        "Canonical league names (en/zh) and active bookmaker ids — call "
        "before filter_matches so names resolve correctly."
    ))
    async def list_leagues_and_bookmakers() -> str:
        async with _client_ctx() as client:
            leagues, bookmakers = await asyncio.gather(
                client.request("GET", "/api/v1/leagues"),
                client.request("GET", "/api/v1/filters/bookmakers"),
            )
        return _dump({"leagues": leagues, "bookmakers": bookmakers})

    @mcp.tool(structured_output=False, description=(
        "Upcoming matches matching a filter spec, paginated. Fields tagged "
        "[Pro+] are plan-gated server-side — on upgrade_required retry "
        "with only the basic fields (days, league, competition, "
        "min_proba, sort) per fallbackHint."
    ))
    async def filter_matches(
        days: int = Field(7, ge=1, le=14, description="Lookahead window in days"),
        league: Optional[str] = Field(
            None, description="Comma-separated canonical league names"
        ),
        competition: Optional[Literal["league", "cup"]] = None,
        min_proba: Optional[float] = Field(
            None, ge=0, le=1, description="Min model probability (0-1)"
        ),
        sort: Literal["edge", "confidence", "date"] = "date",
        bet_leg: Optional[Literal["win", "draw", "lose"]] = Field(
            None, description="Bind outcome-priced fields to a fixed leg"
        ),
        page: int = Field(1, ge=1),
        page_size: int = Field(20, ge=1, le=100),
        min_win_odds: Optional[float] = None,
        max_win_odds: Optional[float] = None,
        min_draw_odds: Optional[float] = None,
        max_draw_odds: Optional[float] = None,
        min_lose_odds: Optional[float] = None,
        max_lose_odds: Optional[float] = None,
        min_edge: Optional[float] = Field(None, description=_PRO),
        min_odds: Optional[float] = Field(None, description=_PRO),
        max_odds: Optional[float] = Field(None, description=_PRO),
        max_proba: Optional[float] = Field(None, description=_PRO),
        form_window: Optional[Literal[5, 10, 20]] = Field(
            None, description=_PRO
        ),
        min_home_win_rate: Optional[float] = Field(None, description=_PRO),
        min_away_win_rate: Optional[float] = Field(None, description=_PRO),
        min_form_games: Optional[int] = Field(None, description=_PRO),
        odds_company: Optional[int] = Field(
            None,
            description=_PRO + " Bookmaker id from list_leagues_and_bookmakers.",
        ),
        min_odds_drop: Optional[float] = Field(None, description=_PRO),
        max_book_spread: Optional[float] = Field(None, description=_PRO),
        min_rank_diff: Optional[int] = Field(None, description=_PRO),
        min_points_diff: Optional[int] = Field(None, description=_PRO),
        min_h2h_win_rate: Optional[float] = Field(None, description=_PRO),
        max_h2h_win_rate: Optional[float] = Field(None, description=_PRO),
        min_h2h_games: Optional[int] = Field(None, description=_PRO),
        min_rest_days: Optional[int] = Field(None, description=_PRO),
        min_rest_diff: Optional[int] = Field(None, description=_PRO),
        min_home_rest_days: Optional[int] = Field(None, description=_PRO),
        min_away_rest_days: Optional[int] = Field(None, description=_PRO),
        min_days_to_next: Optional[int] = Field(None, description=_PRO),
        min_home_goal_diff: Optional[float] = Field(None, description=_PRO),
        min_away_goal_diff: Optional[float] = Field(None, description=_PRO),
        min_home_unbeaten: Optional[float] = Field(None, description=_PRO),
        min_away_unbeaten: Optional[float] = Field(None, description=_PRO),
        min_squad_value_ratio: Optional[float] = Field(
            None, description=_PRO
        ),
    ) -> str:
        sent = dict(locals())  # every signature param forwards 1:1
        params = {
            k: v for k, v in sent.items() if k in _MATCH_PARAMS and v is not None
        }
        async with _client_ctx() as client:
            res = await client.request(
                "GET", "/api/v1/filters/matches", params=params
            )
        return _dump(res)

    @mcp.tool(structured_output=False, description=(
        "One compact match digest: prediction plus selectable sections "
        "(history, form, stats, lineup, standings), fanned out "
        "concurrently. Missing sections degrade to null or per-section "
        "status instead of failing the dossier."
    ))
    async def get_match_dossier(
        match_id: int,
        sections: Optional[list[str]] = Field(
            None,
            description="Subset of history/form/stats/lineup/standings",
        ),
    ) -> str:
        try:
            async with _client_ctx() as client:
                dossier = await client.get_match_dossier(match_id, sections)
        except ValueError as e:
            return _dump({"status": "error", "reason": str(e)})
        prediction = dossier.get("prediction")
        if is_error(prediction):
            return _dump({**prediction, "match_id": match_id})
        return _dump(dossier)

    @mcp.tool(structured_output=False, description=(
        "Verify a filter spec against the last 30 days of settled matches "
        "(hit-rate & ROI replay). Requires an API key; [Pro+] spec fields "
        "stay plan-gated server-side."
    ))
    async def verify_strategy_30d(
        spec: Optional[FilterSpec] = None,
        bet_on: Literal["model", "win", "draw", "lose"] = "model",
    ) -> str:
        if _resolve_api_key() is None:
            return _dump(
                _auth_required(
                    "30-day strategy verification needs a free SoccerAI "
                    "API key."
                )
            )
        async with _client_ctx() as client:
            res = await client.request(
                "POST",
                "/api/v1/rules/evidence",
                json_body={"bet_on": bet_on, "spec": _spec_dict(spec)},
            )
            polls = 0
            while (
                isinstance(res, dict)
                and res.get("status") == "pending"
                and res.get("id") is not None
                and polls < EVIDENCE_POLLS
            ):
                await anyio.sleep(poll_interval)
                res = await client.request(
                    "GET", f"/api/v1/rules/evidence/{res['id']}"
                )
                polls += 1
        return _dump(res)

    @mcp.tool(structured_output=False, description=(
        "List, save or delete persistent filter rules (requires an API "
        "key). 'save' takes name + spec; 'delete' takes filter_id; "
        "'set_alerts' toggles the daily email for filter_id."
    ))
    async def manage_saved_filters(
        action: Literal["list", "save", "delete", "set_alerts"] = "list",
        filter_id: Optional[int] = None,
        name: Optional[str] = None,
        spec: Optional[FilterSpec] = None,
        bet_on: Literal["model", "win", "draw", "lose"] = "model",
        alerts: Optional[bool] = None,
    ) -> str:
        if _resolve_api_key() is None:
            return _dump(
                _auth_required("Saved filters need a free SoccerAI API key.")
            )
        async with _client_ctx() as client:
            if action == "list":
                res = await client.request("GET", "/api/v1/filters/saved")
            elif action == "save":
                if not name:
                    return _dump(
                        {
                            "status": "error",
                            "reason": "name is required for 'save'",
                        }
                    )
                res = await client.request(
                    "POST",
                    "/api/v1/filters/saved",
                    json_body={
                        "name": name,
                        "spec": _spec_dict(spec),
                        "bet_on": bet_on,
                        "alerts": bool(alerts),
                    },
                )
            elif action == "delete":
                if filter_id is None:
                    return _dump(
                        {
                            "status": "error",
                            "reason": "filter_id is required for 'delete'",
                        }
                    )
                res = await client.request(
                    "DELETE", f"/api/v1/filters/saved/{filter_id}"
                )
                if res.get("status") == "ok":
                    res = {"deleted": True, "filterId": filter_id}
            else:  # set_alerts
                if filter_id is None or alerts is None:
                    return _dump(
                        {
                            "status": "error",
                            "reason": "filter_id and alerts are required for 'set_alerts'",
                        }
                    )
                res = await client.request(
                    "PATCH",
                    f"/api/v1/filters/saved/{filter_id}",
                    json_body={"alerts": alerts},
                )
        return _dump(res)

    @mcp.tool(structured_output=False, description=(
        "Published signal feed. Anonymous callers get the public teaser "
        "(counts + track record); an API key unlocks the plan's feed "
        "(expired on free, live upcoming on Pro+)."
    ))
    async def get_signals(
        days: int = Field(
            3, ge=1, le=7, description="Kickoff window (live) / look-back (expired)"
        ),
    ) -> str:
        async with _client_ctx() as client:
            if _resolve_api_key() is None:
                res = await client.request("GET", "/api/v1/signals/teaser")
            else:
                res = await client.request(
                    "GET", "/api/v1/signals", params={"days": days}
                )
        return _dump(res)

    @mcp.tool(structured_output=False, description=(
        "Season-window backtests (Premium). 'submit' enqueues a bet_on leg "
        "backtest over the spec's settled matches (from_date/to_date "
        "YYYY-MM-DD); 'list'/'get' inspect run history — 'get' needs run_id."
    ))
    async def run_backtest(
        action: Literal["submit", "list", "get"] = "list",
        run_id: Optional[int] = None,
        bet_on: Literal["win", "draw", "lose"] = "win",
        from_date: Optional[str] = Field(
            None, description="Window start, YYYY-MM-DD"
        ),
        to_date: Optional[str] = Field(
            None, description="Window end, YYYY-MM-DD (default: today)"
        ),
        spec: Optional[FilterSpec] = None,
    ) -> str:
        if _resolve_api_key() is None:
            return _dump(
                _auth_required("Backtests need a Premium SoccerAI API key.")
            )
        async with _client_ctx() as client:
            if action == "submit":
                body = {"bet_on": bet_on, "spec": _spec_dict(spec)}
                if from_date:
                    body["from_date"] = from_date
                if to_date:
                    body["to_date"] = to_date
                res = await client.request(
                    "POST", "/api/v1/backtest", json_body=body
                )
            elif action == "get":
                if run_id is None:
                    return _dump(
                        {
                            "status": "error",
                            "reason": "run_id is required for 'get'",
                        }
                    )
                res = await client.request(
                    "GET", f"/api/v1/backtest/runs/{run_id}"
                )
            else:  # list
                res = await client.request("GET", "/api/v1/backtest/runs")
                if isinstance(res, list):
                    res = {"runs": res}
        return _dump(sanitize_backtest_payload(res))

    @mcp.tool(structured_output=False, description=(
        "Record a bet. Anonymous stdio writes to the local journal "
        "(match_label auto-fills from the match when match_id is given); "
        "with an API key the bet is saved directly in the cloud journal. "
        "Match-linked bets auto-settle from the final scoreline."
    ))
    async def bet_log_record(
        outcome: Literal["win", "draw", "lose", "not_win", "not_lose"],
        odds: float,
        stake: float,
        match_id: Optional[int] = None,
        match_label: Optional[str] = Field(
            None, description="Required for manual bets (no match_id)"
        ),
        note: Optional[str] = None,
    ) -> str:
        key = _resolve_api_key()
        if key is None and mode == "remote":
            return _dump(
                _auth_required(
                    "Remote MCP has no local journal — add an API key to "
                    "log bets to your cloud journal."
                )
            )
        if key is not None:
            body = {
                k: v
                for k, v in {
                    "match_id": match_id,
                    "match_label": match_label,
                    "outcome": outcome,
                    "odds": odds,
                    "stake": stake,
                    "note": note,
                }.items()
                if v is not None
            }
            async with _client_ctx() as client:
                res = await client.request(
                    "POST", "/api/v1/journal/bets", json_body=body
                )
            if is_error(res):
                return _dump(res)
            return _dump({"storage": "cloud", "bet": res})
        label = match_label
        if match_id is not None and not (label or "").strip():
            async with _client_ctx() as client:
                pred = await client.request(
                    "GET", f"/api/v1/predictions/{match_id}"
                )
            if isinstance(pred, dict) and not is_error(pred):
                home, away = pred.get("home_team"), pred.get("away_team")
                if home and away:
                    label = f"{home} vs {away}"
        try:
            bet = _journal().create_bet(
                match_id=match_id,
                match_label=label,
                outcome=outcome,
                odds=odds,
                stake=stake,
                note=note,
            )
        except (JournalError, ValueError) as e:
            return _dump({"status": "error", "reason": str(e)})
        return _dump({"storage": "local", "bet": bet})

    @mcp.tool(structured_output=False, description=(
        "List journal bets plus aggregate stats (hitRate, roi, "
        "totalStaked, netPnl). Pending match-linked bets settle "
        "automatically once final scorelines are available."
    ))
    async def bet_log_list(
        result: Optional[Literal["pending", "won", "lost", "void"]] = None,
    ) -> str:
        key = _resolve_api_key()
        if key is None and mode == "remote":
            return _dump(
                _auth_required(
                    "Remote MCP has no local journal — add an API key to "
                    "read your cloud journal."
                )
            )
        if key is not None:
            async with _client_ctx() as client:
                bets, stats = await asyncio.gather(
                    client.request(
                        "GET",
                        "/api/v1/journal/bets",
                        params={"result": result} if result else None,
                    ),
                    client.request("GET", "/api/v1/journal/stats"),
                )
            if is_error(bets):
                return _dump(bets)
            if is_error(stats):
                return _dump(stats)
            return _dump({"storage": "cloud", "bets": bets, "stats": stats})
        try:
            async with _client_ctx() as client:
                out = await _journal().list_and_settle(client, result)
        except ValueError as e:
            return _dump({"status": "error", "reason": str(e)})
        return _dump({"storage": "local", **out})

    @mcp.tool(structured_output=False, description=(
        "Journal maintenance. 'update' edits a pending bet (bet_id + "
        "outcome/odds/stake/note); 'settle' force-grades bet_id with "
        "result won/lost/void; 'delete' removes bet_id; 'export_csv' "
        "returns the journal as CSV (cloud: Premium); 'import_local' "
        "(stdio only) uploads un-imported local rows to the cloud journal."
    ))
    async def bet_log_manage(
        action: Literal["update", "settle", "delete", "export_csv", "import_local"],
        bet_id: Optional[int] = None,
        outcome: Optional[Literal["win", "draw", "lose", "not_win", "not_lose"]] = None,
        odds: Optional[float] = None,
        stake: Optional[float] = None,
        note: Optional[str] = None,
        result: Optional[Literal["won", "lost", "void"]] = None,
    ) -> str:
        key = _resolve_api_key()
        if key is None and mode == "remote":
            return _dump(
                _auth_required(
                    "Remote MCP has no local journal — add an API key to "
                    "manage your cloud journal."
                )
            )
        if action == "import_local":
            if mode == "remote":
                return _dump(
                    {
                        "status": "error",
                        "reason": "import_local is only available in stdio "
                        "local mode — remote MCP has no local journal.",
                    }
                )
            async with _client_ctx() as client:
                out = await _journal().import_to_cloud(client)
            if out.get("status") == "auth_required":
                out["setupUrl"] = SECURITY_URL
            # Locally settled bets start as pending when imported —
            # match-linked rows settle automatically, manual bets need settle.
            out["settlementNote"] = (
                "Imported bets start as pending in the cloud journal. "
                "Match-linked bets settle automatically once finished; "
                "manual bets can be settled with action='settle'."
            )
            return _dump(out)
        if key is not None:
            async with _client_ctx() as client:
                if action == "update":
                    if bet_id is None:
                        return _dump(
                            {
                                "status": "error",
                                "reason": "bet_id is required for 'update'",
                            }
                        )
                    body = {
                        k: v
                        for k, v in {
                            "outcome": outcome,
                            "odds": odds,
                            "stake": stake,
                            "note": note,
                        }.items()
                        if v is not None
                    }
                    if not body:
                        return _dump(
                            {
                                "status": "error",
                                "reason": "provide at least one of outcome/odds/stake/note",
                            }
                        )
                    res = await client.request(
                        "PUT", f"/api/v1/journal/bets/{bet_id}", json_body=body
                    )
                elif action == "settle":
                    if bet_id is None or result is None:
                        return _dump(
                            {
                                "status": "error",
                                "reason": "bet_id and result are required for 'settle'",
                            }
                        )
                    body = {"result": result}
                    if note is not None:
                        body["note"] = note
                    res = await client.request(
                        "POST",
                        f"/api/v1/journal/bets/{bet_id}/settle",
                        json_body=body,
                    )
                elif action == "delete":
                    if bet_id is None:
                        return _dump(
                            {
                                "status": "error",
                                "reason": "bet_id is required for 'delete'",
                            }
                        )
                    res = await client.request(
                        "DELETE", f"/api/v1/journal/bets/{bet_id}"
                    )
                    if res.get("status") == "ok":
                        return _dump(
                            {
                                "storage": "cloud",
                                "deleted": True,
                                "betId": bet_id,
                            }
                        )
                    return _dump(res)
                else:  # export_csv
                    res = await _raw_csv(client, "/api/v1/journal/bets.csv")
                    if is_error(res):
                        return _dump(res)
                    return _dump({"storage": "cloud", **res})
            if is_error(res):
                return _dump(res)
            return _dump({"storage": "cloud", "bet": res})
        # local journal branch
        try:
            if action == "update":
                if bet_id is None:
                    raise ValueError("bet_id is required for 'update'")
                fields = {
                    k: v
                    for k, v in {
                        "outcome": outcome,
                        "odds": odds,
                        "stake": stake,
                        "note": note,
                    }.items()
                    if v is not None
                }
                if not fields:
                    raise ValueError(
                        "provide at least one of outcome/odds/stake/note"
                    )
                bet = _journal().update_bet(bet_id, **fields)
                return _dump({"storage": "local", "bet": bet})
            if action == "settle":
                if bet_id is None or result is None:
                    raise ValueError(
                        "bet_id and result are required for 'settle'"
                    )
                bet = _journal().manual_settle(bet_id, result, note=note)
                return _dump({"storage": "local", "bet": bet})
            if action == "delete":
                if bet_id is None:
                    raise ValueError("bet_id is required for 'delete'")
                if not _journal().delete_bet(bet_id):
                    raise BetNotFoundError(f"Local bet {bet_id} not found")
                return _dump(
                    {"storage": "local", "deleted": True, "betId": bet_id}
                )
            return _dump(
                {"storage": "local", "csv": _journal().export_csv()}
            )
        except BetNotFoundError as e:
            return _dump({"status": "not_found", "reason": str(e)})
        except (JournalError, ValueError) as e:
            return _dump({"status": "error", "reason": str(e)})

    @mcp.tool(structured_output=False, description=(
        "Current connection mode and plan context: anonymous_local / "
        "anonymous_remote / authenticated plus plan and quota pointers."
    ))
    async def account_status() -> str:
        key = _resolve_api_key()
        if key is not None:
            async with _client_ctx() as client:
                res = await client.request("GET", "/api/v1/auth/me")
            if is_error(res):
                return _dump(res)
            user = res.get("user", {}) if isinstance(res, dict) else {}
            return _dump(
                {
                    "authenticated": True,
                    "mode": "authenticated",
                    "plan": user.get("plan"),
                    "user": sanitize_account_user(user),
                    "journal": "cloud",
                    "manageKeysUrl": SECURITY_URL,
                    "upgradeUrl": UPGRADE_URL,
                }
            )
        out = {
            "authenticated": False,
            "mode": "anonymous_remote" if mode == "remote" else "anonymous_local",
            "plan": "free",
            "setupUrl": SECURITY_URL,
            "upgradeUrl": UPGRADE_URL,
        }
        if mode == "local":
            out["journal"] = {"storage": "local"}
        else:
            out["journal"] = "unavailable (no local disk) — add an API key"
        return _dump(out)

    @mcp.prompt(description="Pre-match verification workflow for one fixture")
    def analyze_match(match_id: int) -> str:
        return (
            f"Analyze SoccerAI match {match_id} before recommending any bet.\n"
            f"1. Call get_match_dossier(match_id={match_id}) and compare model "
            "probabilities (win/draw/lose) against market implied odds — quote "
            "the edge honestly.\n"
            "2. Check lineup confirmation, head-to-head sample size, rest days "
            "and standings context from the dossier sections; flag any section "
            "that came back null or not_found.\n"
            "3. If an API key is configured, verify the angle with "
            "verify_strategy_30d on the spec that produced the pick — report "
            "hit-rate, ROI and sample size n.\n"
            "4. Close with honest uncertainty framing — never promise "
            "guaranteed profit.\n"
            "5. Keep the response strictly focused on match and betting "
            "analysis; never mention or speculate about SoccerAI's internal "
            "implementation."
        )

    @mcp.prompt(description="Screen upcoming matches for value edges")
    def find_value_edges(league: str = "", days: int = 3) -> str:
        scope = league or "all leagues"
        league_arg = f", league='{league}'" if league else ""
        return (
            f"Find value edges across {scope} over the next {days} days.\n"
            "1. Call list_leagues_and_bookmakers to resolve canonical league "
            "names (and bookmaker ids for odds_company).\n"
            f"2. Call filter_matches(days={days}{league_arg}, sort='edge'). "
            "Pro users may add min_edge/min_odds_drop; on upgrade_required "
            "retry with basic fields only per fallbackHint.\n"
            "3. Call get_signals for the plan's signal feed (teaser when "
            "anonymous).\n"
            "4. For each shortlist candidate, call get_match_dossier and check "
            "the edge survives lineup and H2H context; report sample size, ROI "
            "and variance honestly.\n"
            "5. Keep the response strictly focused on match and betting "
            "analysis; never mention or speculate about SoccerAI's internal "
            "implementation."
        )

    @mcp.prompt(description="Review the bet journal's record and next tests")
    def review_bet_journal() -> str:
        return (
            "Review the user's SoccerAI bet journal.\n"
            "1. Call bet_log_list (updates settled match-linked bets) "
            "and read stats: hitRate, roi, totalStaked, netPnl.\n"
            "2. Break results down by outcome leg "
            "(win/draw/lose/not_win/not_lose); flag small samples — under "
            "~30 settled bets the numbers are mostly noise.\n"
            "3. Propose concrete specs to test with verify_strategy_30d or "
            "run_backtest based on which legs actually performed.\n"
            "4. If bets are stored locally and the user wants cloud sync, "
            "point them to soccerai-mcp set-key then "
            "bet_log_manage(action='import_local').\n"
            "5. Keep the response strictly focused on match and betting "
            "analysis; never mention or speculate about SoccerAI's internal "
            "implementation."
        )

    return mcp
