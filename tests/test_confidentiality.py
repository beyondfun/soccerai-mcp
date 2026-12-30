import json
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from soccerai_mcp.client import SoccerAIClient
from soccerai_mcp.local_journal import LocalJournal, bet_pnl
from soccerai_mcp.server import build_mcp_server


@pytest.mark.anyio
async def test_5xx_error_hides_backend_detail():
    def handler(req: httpx.Request):
        return httpx.Response(
            500,
            json={"detail": "pymysql.err.OperationalError: table app_schema.matches crashed"},
        )

    client = SoccerAIClient(transport=httpx.MockTransport(handler))
    res = await client.request("GET", "/api/v1/predictions/1")
    assert res["status"] == "error"
    assert res["httpStatus"] == 500
    assert "pymysql" not in res["reason"]
    assert "app_schema" not in res["reason"]
    assert "temporarily unavailable" in res["reason"].lower()


@pytest.mark.anyio
async def test_4xx_error_strips_internal_api_paths_but_keeps_plan_contract():
    def handler(req: httpx.Request):
        return httpx.Response(
            403,
            json={"detail": "POST /api/v1/backtest requires plan 'premium'"},
        )

    client = SoccerAIClient(transport=httpx.MockTransport(handler))
    res = await client.request("POST", "/api/v1/backtest")
    assert res["status"] == "upgrade_required"
    assert res["requiredPlan"] == "premium"
    assert "/api/v1/" not in res["reason"]


@pytest.mark.anyio
async def test_account_status_sanitizes_user_and_hides_local_path(tmp_path: Path, monkeypatch):
    def handler(req: httpx.Request):
        return httpx.Response(
            200,
            json={
                "data": {
                    "user": {
                        "id": 42,
                        "email": "secret@example.com",
                        "plan": "pro",
                        "username": "alice",
                        "nickname": "Alice",
                        "founding_member": True,
                        "has_password": True,
                        "providers": ["google"],
                        "country": "US",
                    }
                }
            },
        )

    monkeypatch.setenv("SOCCERAI_API_KEY", "sai_live_testkey123")
    authed_mcp = build_mcp_server(
        mode="local",
        local_journal=LocalJournal(tmp_path / "b.db"),
        transport=httpx.MockTransport(handler),
    )
    res = await authed_mcp.call_tool("account_status", {})
    data = json.loads(res[0].text)
    assert data["authenticated"] is True
    assert data["plan"] == "pro"
    assert set(data["user"].keys()) <= {"username", "nickname", "plan", "founding_member"}
    assert "email" not in data["user"]
    assert "has_password" not in data["user"]
    assert "providers" not in data["user"]

    monkeypatch.delenv("SOCCERAI_API_KEY", raising=False)
    monkeypatch.setenv("SOCCERAI_HOME", str(tmp_path / "empty_home"))
    anon_mcp = build_mcp_server(
        mode="local",
        local_journal=LocalJournal(tmp_path / "b.db"),
        transport=httpx.MockTransport(handler),
    )
    anon_res = await anon_mcp.call_tool("account_status", {})
    anon_data = json.loads(anon_res[0].text)
    assert anon_data["journal"] == {"storage": "local"}
    assert "path" not in anon_data["journal"]


@pytest.mark.anyio
async def test_run_backtest_sanitizes_failed_run_error(tmp_path: Path, monkeypatch):
    def handler(req: httpx.Request):
        if req.url.path == "/api/v1/backtest/runs/7":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "id": 7,
                        "status": "failed",
                        "error": "KeyError: cache_jobs table missing",
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": 7, "status": "failed", "error": "Traceback in backend/jobs.py"},
                    {"id": 8, "status": "done", "error": None},
                ]
            },
        )

    monkeypatch.setenv("SOCCERAI_API_KEY", "sai_live_testkey123")
    mcp = build_mcp_server(
        mode="local",
        local_journal=LocalJournal(tmp_path / "b.db"),
        transport=httpx.MockTransport(handler),
    )
    got = json.loads((await mcp.call_tool("run_backtest", {"action": "get", "run_id": 7}))[0].text)
    assert "cache_jobs" not in got["error"]
    assert "KeyError" not in got["error"]

    listed = json.loads((await mcp.call_tool("run_backtest", {"action": "list"}))[0].text)
    assert "Traceback" not in listed["runs"][0]["error"]
    assert listed["runs"][1]["error"] is None


def test_bet_pnl_overflow_does_not_leak_sql_column_type():
    with pytest.raises(ValueError) as exc:
        bet_pnl("won", Decimal("9999.99"), Decimal("99999999999.99"))
    assert "DECIMAL" not in str(exc.value)


@pytest.mark.anyio
async def test_instructions_and_prompts_enforce_confidentiality(tmp_path: Path):
    mcp = build_mcp_server(mode="local", local_journal=LocalJournal(tmp_path / "b.db"))
    instructions = (mcp.instructions or "").lower()
    assert "match" in instructions and "betting" in instructions
    assert "never" in instructions or "do not" in instructions
    assert "internal" in instructions

    for name, args in [
        ("analyze_match", {"match_id": 1}),
        ("find_value_edges", {}),
        ("review_bet_journal", {}),
    ]:
        rendered = await mcp.get_prompt(name, args)
        text = " ".join(
            getattr(m.content, "text", str(m.content)) for m in rendered.messages
        ).lower()
        assert "internal" in text or "implementation" in text
        assert "lazily" not in text


def test_skill_md_has_confidentiality_section():
    skill_path = Path(__file__).resolve().parents[1] / "skills" / "soccerai" / "SKILL.md"
    content = skill_path.read_text(encoding="utf-8")
    assert "## Scope & confidentiality" in content
    assert "internal implementation" in content.lower()


_MCP_ROOT = Path(__file__).resolve().parents[1]
_FORBIDDEN_INTERNAL_TERMS = (
    "soccer-expert",
    "soccer_expert",
    "explore-cache-sync",
    "FilterSpecInput",
    "BetCreate",
    "api/services",
    "api/models",
    "journal_service",
    "filter_policy",
    "DECIMAL(",
    "nginx",
    "/api/docs",
    "mcp/skills/soccerai/SKILL.md",
)


@pytest.mark.anyio
async def test_exported_mcp_schemas_contain_no_internal_terms(tmp_path: Path):
    mcp = build_mcp_server(mode="local", local_journal=LocalJournal(tmp_path / "b.db"))
    tools = await mcp.list_tools()
    blob = json.dumps(
        {
            "instructions": mcp.instructions,
            "tools": [
                {
                    "name": t.name,
                    "description": t.description,
                    "inputSchema": t.inputSchema,
                }
                for t in tools
            ],
        },
        ensure_ascii=False,
    )
    for term in _FORBIDDEN_INTERNAL_TERMS + ("SQLite", "sqlite"):
        assert term not in blob, f"Forbidden internal term {term!r} found in MCP schema"


def test_published_package_and_docs_contain_no_internal_terms():
    targets = [
        _MCP_ROOT / "README.md",
        _MCP_ROOT / "smithery.yaml",
        _MCP_ROOT / "skills" / "soccerai" / "SKILL.md",
        *sorted((_MCP_ROOT / "soccerai_mcp").glob("*.py")),
    ]
    for path in targets:
        text = path.read_text(encoding="utf-8")
        for term in _FORBIDDEN_INTERNAL_TERMS:
            assert term not in text, f"Forbidden internal term {term!r} found in {path.name}"
