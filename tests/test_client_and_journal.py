import httpx
import pytest
from pathlib import Path
from soccerai_mcp.client import SoccerAIClient
from soccerai_mcp.local_journal import LocalJournal


def _mock_app(handler):
    return httpx.MockTransport(handler)


@pytest.mark.anyio
async def test_client_maps_403_plan_required_to_structured_upgrade():
    def handler(req: httpx.Request):
        return httpx.Response(
            403,
            json={"detail": "Feature 'advanced_filters' requires plan 'pro' or higher"},
        )

    client = SoccerAIClient(transport=_mock_app(handler))
    res = await client.request(
        "GET", "/api/v1/filters/matches", params={"days": 7, "min_edge": 0.05}
    )
    assert res["status"] == "upgrade_required"
    assert res["requiredPlan"] == "pro"
    assert "min_edge" in res["lockedFields"]
    assert res["upgradeUrl"] == "https://soccerai.io/pricing?src=mcp"


@pytest.mark.anyio
async def test_client_maps_non_httperror_exceptions_to_error():
    def handler(req: httpx.Request):
        raise RuntimeError("transport exploded")

    client = SoccerAIClient(transport=_mock_app(handler))
    res = await client.request("GET", "/api/v1/predictions/1")
    assert res["status"] == "error"
    assert "transport exploded" not in res["reason"]


@pytest.mark.anyio
async def test_settle_open_local_bets_tolerates_404_and_unfinished(tmp_path: Path):
    journal = LocalJournal(tmp_path / "bets.db")
    b_win = journal.create_bet(match_id=101, match_label="Arsenal vs Chelsea", outcome="win", odds=2.10, stake=10.0)
    b_404 = journal.create_bet(match_id=404, match_label="Deleted FC", outcome="draw", odds=3.20, stake=5.0)
    b_open = journal.create_bet(match_id=102, match_label="Liverpool vs Spurs", outcome="not_lose", odds=1.50, stake=20.0)

    def handler(req: httpx.Request):
        if req.url.path.endswith("/101"):
            return httpx.Response(200, json={"data": {"status": "finished", "actual_result": {"home_score": 2, "away_score": 0}}})
        if req.url.path.endswith("/404"):
            return httpx.Response(404, json={"detail": "not found"})
        return httpx.Response(200, json={"data": {"status": "pending", "actual_result": None}})

    client = SoccerAIClient(transport=_mock_app(handler))
    out = await journal.list_and_settle(client)
    by_id = {b["id"]: b for b in out["bets"]}
    assert by_id[b_win["id"]]["result"] == "won"
    assert by_id[b_win["id"]]["pnl"] == 11.0
    assert by_id[b_404["id"]]["result"] == "pending"
    assert by_id[b_open["id"]]["result"] == "pending"
    assert out["stats"]["settled"] == 1
    assert out["stats"]["hitRate"] == 1.0


def test_local_journal_mirrors_cloud_bet_bounds(tmp_path: Path):
    """Bounds mirror the cloud journal's create limits so a local row can
    never be permanently un-importable (POST /journal/bets would 422)."""
    journal = LocalJournal(tmp_path / "bets.db")

    for bad_odds in (1.0, 0.5, 10000.0):
        with pytest.raises(ValueError):
            journal.create_bet(
                match_id=None, match_label="Pick", outcome="win",
                odds=bad_odds, stake=10.0,
            )
    with pytest.raises(ValueError):
        journal.create_bet(
            match_id=None, match_label="Pick", outcome="win",
            odds=2.0, stake=100000000.0,
        )
    with pytest.raises(ValueError):
        journal.create_bet(
            match_id=None, match_label="x" * 201, outcome="win",
            odds=2.0, stake=10.0,
        )
    with pytest.raises(ValueError):
        journal.create_bet(
            match_id=None, match_label="Pick", outcome="win",
            odds=2.0, stake=10.0, note="n" * 501,
        )

    bet = journal.create_bet(
        match_id=None, match_label="Arsenal vs Chelsea", outcome="win",
        odds=2.10, stake=10.0, note="edge",
    )
    assert bet["id"] is not None
    assert bet["result"] == "pending"

    with pytest.raises(ValueError):
        journal.update_bet(bet["id"], odds=1.0)
    with pytest.raises(ValueError):
        journal.update_bet(bet["id"], note="n" * 501)
    updated = journal.update_bet(bet["id"], odds=9999.99)
    assert updated["odds"] == 9999.99


@pytest.mark.anyio
async def test_import_local_partial_quota_stop_is_idempotent(tmp_path: Path):
    journal = LocalJournal(tmp_path / "bets.db")
    for i in range(3):
        journal.create_bet(match_id=None, match_label=f"Pick {i}", outcome="win", odds=2.0, stake=10.0)

    calls = []

    def handler(req: httpx.Request):
        calls.append(req)
        if len(calls) == 1:
            return httpx.Response(201, json={"data": {"id": 9001}})
        return httpx.Response(403, json={"detail": "Free plan limit reached", "code": "free_quota"})

    client = SoccerAIClient(api_key="sai_live_freeuser123456", transport=_mock_app(handler))
    first = await journal.import_to_cloud(client)
    assert first["status"] == "quota_exceeded"
    assert first["imported"] == 1
    assert first["remainingLocal"] == 2

    # Retry after hitting quota does NOT re-send the already-imported 1st bet
    calls.clear()
    second = await journal.import_to_cloud(client)
    assert len(calls) == 1
    assert second["imported"] == 0
    assert second["remainingLocal"] == 2
