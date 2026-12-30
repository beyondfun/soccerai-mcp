import json
import httpx
import pytest
from pathlib import Path
from soccerai_mcp.local_journal import LocalJournal
from soccerai_mcp.server import build_mcp_server


@pytest.mark.anyio
async def test_server_exposes_expected_11_tools_and_3_prompts(tmp_path: Path):
    mcp = build_mcp_server(mode="local", local_journal=LocalJournal(tmp_path / "b.db"))
    tools = await mcp.list_tools()
    names = {t.name for t in tools}
    assert names == {
        "list_leagues_and_bookmakers",
        "filter_matches",
        "get_match_dossier",
        "verify_strategy_30d",
        "manage_saved_filters",
        "get_signals",
        "run_backtest",
        "bet_log_record",
        "bet_log_list",
        "bet_log_manage",
        "account_status",
    }
    prompts = await mcp.list_prompts()
    assert {p.name for p in prompts} == {
        "analyze_match",
        "find_value_edges",
        "review_bet_journal",
    }


@pytest.mark.anyio
async def test_get_match_dossier_handles_null_lineup_and_404(tmp_path: Path):
    def handler(req: httpx.Request):
        p = req.url.path
        if p == "/api/v1/predictions/999":
            return httpx.Response(404, json={"detail": "Match with id 999 not found"})
        if p == "/api/v1/predictions/55":
            return httpx.Response(200, json={"data": {"id": 55, "home_team": "Arsenal", "away_team": "Chelsea", "probabilities": {"win": 0.55, "draw": 0.25, "lose": 0.20}}})
        if p.endswith("/lineup"):
            return httpx.Response(200, json={"data": None})
        if p.endswith("/standings"):
            return httpx.Response(200, json={"data": {"rows": []}})
        return httpx.Response(200, json={"data": {"summary": {"total": 3}, "matches": []}})

    mcp = build_mcp_server(
        mode="local",
        local_journal=LocalJournal(tmp_path / "b.db"),
        transport=httpx.MockTransport(handler),
    )
    res_ok = await mcp.call_tool("get_match_dossier", {"match_id": 55})
    payload_ok = json.loads(res_ok[0].text)
    assert payload_ok["prediction"]["home_team"] == "Arsenal"
    assert payload_ok["lineup"] is None
    assert payload_ok["standings"] == {"rows": []}

    res_404 = await mcp.call_tool("get_match_dossier", {"match_id": 999})
    payload_404 = json.loads(res_404[0].text)
    assert payload_404["status"] == "not_found"


@pytest.mark.anyio
async def test_local_vs_remote_anonymous_journal_routing(tmp_path: Path):
    def handler(req: httpx.Request):
        if req.url.path == "/api/v1/predictions/77":
            return httpx.Response(200, json={"data": {"home_team": "Inter", "away_team": "Milan", "status": "pending"}})
        return httpx.Response(401, json={"detail": "Missing bearer token"})

    transport = httpx.MockTransport(handler)
    # Anonymous local mode writes to SQLite and auto-fills match_label from prediction
    local_mcp = build_mcp_server(
        mode="local", local_journal=LocalJournal(tmp_path / "b.db"), transport=transport
    )
    rec = await local_mcp.call_tool(
        "bet_log_record", {"match_id": 77, "outcome": "win", "odds": 1.95, "stake": 25.0}
    )
    saved = json.loads(rec[0].text)
    assert saved["storage"] == "local"
    assert saved["bet"]["match_label"] == "Inter vs Milan"

    # Anonymous remote mode has no local disk -> returns auth_required setup guide
    remote_mcp = build_mcp_server(mode="remote", transport=transport)
    rem = await remote_mcp.call_tool(
        "bet_log_record", {"match_id": 77, "outcome": "win", "odds": 1.95, "stake": 25.0}
    )
    rem_payload = json.loads(rem[0].text)
    assert rem_payload["status"] == "auth_required"
    assert "/member/security" in rem_payload["setupUrl"]
