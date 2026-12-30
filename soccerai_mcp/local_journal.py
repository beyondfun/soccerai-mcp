"""Local anonymous bet journal for stdio mode.

Grades win/draw/lose/not_win/not_lose outcomes (pnl = stake*(odds-1)/-stake/0),
computes aggregate stats (hitRate/roi over decided bets only), and settles
pending match-linked bets automatically when final scorelines are available.
"""
import asyncio
import csv
import io
import os
import sqlite3
import threading
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional

from .client import is_error

OUTCOMES = ("win", "draw", "lose", "not_win", "not_lose")
RESULTS = ("pending", "won", "lost", "void")
SETTLE_RESULTS = ("won", "lost", "void")
DECIDED_RESULTS = ("won", "lost")
_UPDATE_FIELDS = ("outcome", "odds", "stake", "note")
_CREATE_FIELDS = ("match_id", "match_label", "outcome", "odds", "stake", "note")
# Cap on distinct open match_ids fetched per list_and_settle call.
_SETTLE_FETCH_CAP = 25
_CENTS = Decimal("0.01")
_MAX_PNL = Decimal("999999999999.99")
# Validation bounds kept consistent with cloud journal limits so local
# rows can always be imported cleanly.
_MAX_ODDS = Decimal("9999.99")
_MAX_STAKE = Decimal("99999999.99")
_MAX_MATCH_LABEL_LEN = 200
_MAX_NOTE_LEN = 500

_SCHEMA = """
CREATE TABLE IF NOT EXISTS local_bets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id INTEGER,
    match_label TEXT,
    outcome TEXT NOT NULL,
    odds REAL NOT NULL,
    stake REAL NOT NULL,
    note TEXT,
    result TEXT NOT NULL DEFAULT 'pending',
    pnl REAL,
    settled_at TEXT,
    created_at TEXT NOT NULL,
    imported_at TEXT
)
"""


class JournalError(Exception):
    pass


class BetNotFoundError(JournalError):
    pass


class BetAlreadySettledError(JournalError):
    pass


def _utcnow() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(tzinfo=None)
        .isoformat(sep=" ", timespec="seconds")
    )


def _to_decimal(value, field: str) -> Decimal:
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"Invalid {field}: {value!r}") from None
    if not dec.is_finite():
        raise ValueError(f"Invalid {field}: {value!r}")
    return dec


def _dec(value) -> Decimal:
    return Decimal(str(value)) if value is not None else Decimal(0)


def _validate_amounts(odds: Decimal, stake: Decimal) -> None:
    if odds <= 1:
        raise ValueError(f"odds must be > 1, got {odds}")
    if odds > _MAX_ODDS:
        raise ValueError(f"odds must be <= {_MAX_ODDS}, got {odds}")
    if stake <= 0:
        raise ValueError(f"stake must be positive, got {stake}")
    if stake > _MAX_STAKE:
        raise ValueError(f"stake must be <= {_MAX_STAKE}, got {stake}")


def _validate_note(note: Optional[str]) -> Optional[str]:
    if note is not None and len(note) > _MAX_NOTE_LEN:
        raise ValueError(f"note must be <= {_MAX_NOTE_LEN} chars")
    return note


def _ratio(numerator: float, denominator: float) -> float:
    return round(numerator / denominator, 3) if denominator else 0.0


def _safe_int(value) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def bet_result_for(outcome: str, home_goals: int, away_goals: int) -> str:
    if outcome not in OUTCOMES:
        raise ValueError(f"Unknown outcome: {outcome!r}")
    home_win = home_goals > away_goals
    away_win = home_goals < away_goals
    if outcome == "win":
        return "won" if home_win else "lost"
    if outcome == "draw":
        return "won" if home_goals == away_goals else "lost"
    if outcome == "lose":
        return "won" if away_win else "lost"
    if outcome == "not_win":
        return "lost" if home_win else "won"
    return "lost" if away_win else "won"  # not_lose


def bet_pnl(result: str, odds, stake) -> Decimal:
    odds = _to_decimal(odds, "odds")
    stake = _to_decimal(stake, "stake")
    if result == "won":
        pnl = stake * (odds - Decimal(1))
    elif result == "lost":
        pnl = -stake
    elif result == "void":
        pnl = Decimal(0)
    else:
        raise ValueError(f"Cannot compute pnl for result: {result!r}")
    pnl = pnl.quantize(_CENTS)
    if abs(pnl) > _MAX_PNL:
        raise ValueError("pnl exceeds supported numeric range")
    return pnl


def _default_db_path() -> Path:
    home = Path(os.environ.get("SOCCERAI_HOME", "~/.soccerai")).expanduser()
    return home / "bets.db"


class LocalJournal:
    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = Path(db_path) if db_path else _default_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(_SCHEMA)
        self._conn.commit()
        # check_same_thread=False shares the connection across stdio
        # handler threads — serialize mutating writes so a concurrent
        # create/settle can never interleave an execute with a commit.
        self._lock = threading.Lock()
        self._imported_cloud_ids = set()

    def close(self) -> None:
        self._conn.close()

    # ------------------------------------------------------------ reads

    def _all(
        self,
        where: str = "",
        args: tuple = (),
        order: str = "ORDER BY created_at DESC, id DESC",
    ) -> list:
        sql = "SELECT * FROM local_bets " + where + " " + order
        return [dict(r) for r in self._conn.execute(sql, args)]

    def _get(self, bet_id: int) -> dict:
        row = self._conn.execute(
            "SELECT * FROM local_bets WHERE id = ?", (bet_id,)
        ).fetchone()
        if row is None:
            raise BetNotFoundError(f"Bet not found: {bet_id}")
        return dict(row)

    def _count_local(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM local_bets WHERE imported_at IS NULL"
        ).fetchone()
        return int(row["n"])

    @staticmethod
    def _stats(rows: list) -> dict:
        settled = [r for r in rows if r["result"] in SETTLE_RESULTS]
        decided = [r for r in settled if r["result"] in DECIDED_RESULTS]
        won = sum(1 for r in decided if r["result"] == "won")
        staked = sum((_dec(r["stake"]) for r in decided), Decimal(0))
        pnl = sum((_dec(r["pnl"]) for r in decided), Decimal(0))
        return {
            "total": len(rows),
            "settled": len(settled),
            "pending": sum(1 for r in rows if r["result"] == "pending"),
            "hitRate": _ratio(won, len(decided)),
            "totalStaked": float(staked.quantize(_CENTS)),
            "netPnl": float(pnl.quantize(_CENTS)),
            "roi": _ratio(float(pnl), float(staked)),
        }

    # ------------------------------------------------------------ writes

    def create_bet(
        self,
        *,
        match_id: Optional[int],
        match_label: Optional[str],
        outcome: str,
        odds: float,
        stake: float,
        note: Optional[str] = None,
    ) -> dict:
        if outcome not in OUTCOMES:
            raise ValueError(f"Invalid outcome: {outcome!r}")
        odds_d = _to_decimal(odds, "odds")
        stake_d = _to_decimal(stake, "stake")
        _validate_amounts(odds_d, stake_d)
        _validate_note(note)
        if match_id is not None and match_id < 1:
            raise ValueError(f"match_id must be >= 1, got {match_id}")
        label = (match_label or "").strip() or None
        if label is not None and len(label) > _MAX_MATCH_LABEL_LEN:
            raise ValueError(
                f"match_label must be <= {_MAX_MATCH_LABEL_LEN} chars"
            )
        if match_id is None and not label:
            raise ValueError("match_label is required for manual bets")
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO local_bets "
                "(match_id, match_label, outcome, odds, stake, note, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (match_id, label, outcome, float(odds_d), float(stake_d),
                 note or None, _utcnow()),
            )
            self._conn.commit()
            return self._get(cur.lastrowid)

    def update_bet(self, bet_id: int, **fields) -> dict:
        row = self._get(bet_id)
        if row["result"] != "pending":
            raise BetAlreadySettledError(f"Bet {bet_id} is already settled")
        values = {k: fields[k] for k in _UPDATE_FIELDS if k in fields}
        if not values:
            return row
        outcome = values.get("outcome", row["outcome"])
        if outcome not in OUTCOMES:
            raise ValueError(f"Invalid outcome: {outcome!r}")
        odds = _to_decimal(values["odds"], "odds") if "odds" in values else _dec(row["odds"])
        stake = _to_decimal(values["stake"], "stake") if "stake" in values else _dec(row["stake"])
        _validate_amounts(odds, stake)
        note = values["note"] if "note" in values else row["note"]
        _validate_note(note)
        with self._lock:
            cur = self._conn.execute(
                "UPDATE local_bets SET outcome = ?, odds = ?, stake = ?, note = ? "
                "WHERE id = ? AND result = 'pending'",
                (outcome, float(odds), float(stake), note, bet_id),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                fresh = self._get(bet_id)
                if fresh["result"] != "pending":
                    raise BetAlreadySettledError(
                        f"Bet {bet_id} is already settled"
                    )
                return fresh
            return self._get(bet_id)

    def manual_settle(
        self, bet_id: int, result: str, note: Optional[str] = None
    ) -> dict:
        if result not in SETTLE_RESULTS:
            raise ValueError(
                f"result must be one of {SETTLE_RESULTS}, got {result!r}"
            )
        row = self._get(bet_id)
        if row["result"] == result:
            raise ValueError(f"Bet {bet_id} is already '{result}'")
        pnl = float(bet_pnl(result, row["odds"], row["stake"]))
        with self._lock:
            if note is not None:
                self._conn.execute(
                    "UPDATE local_bets SET result = ?, pnl = ?, settled_at = ?, "
                    "note = ? WHERE id = ?",
                    (result, pnl, _utcnow(), note, bet_id),
                )
            else:
                self._conn.execute(
                    "UPDATE local_bets SET result = ?, pnl = ?, settled_at = ? "
                    "WHERE id = ?",
                    (result, pnl, _utcnow(), bet_id),
                )
            self._conn.commit()
            return self._get(bet_id)

    def delete_bet(self, bet_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM local_bets WHERE id = ?", (bet_id,)
            )
            self._conn.commit()
        return cur.rowcount > 0

    # --------------------------------------------------------- settlement

    async def list_and_settle(
        self, client, result_filter: Optional[str] = None
    ) -> dict:
        if result_filter is not None and result_filter not in RESULTS:
            raise ValueError(f"Invalid result filter: {result_filter!r}")
        await self._settle_open(client)
        if result_filter is None:
            bets = self._all()
        else:
            bets = self._all("WHERE result = ?", (result_filter,))
        return {"bets": bets, "stats": self._stats(self._all())}

    async def _settle_open(self, client) -> int:
        open_bets = self._all(
            "WHERE result = 'pending' AND match_id IS NOT NULL"
        )
        ids = sorted({b["match_id"] for b in open_bets})[:_SETTLE_FETCH_CAP]
        if not ids:
            return 0
        payloads = await asyncio.gather(
            *(client.request("GET", f"/api/v1/predictions/{mid}") for mid in ids)
        )
        by_id = dict(zip(ids, payloads))
        now = _utcnow()
        settled = 0
        for bet in open_bets:
            data = by_id.get(bet["match_id"])
            if is_error(data) or not isinstance(data, dict):
                continue
            if data.get("status") != "finished":
                continue
            actual = data.get("actual_result")
            if not isinstance(actual, dict):
                continue
            home = _safe_int(actual.get("home_score"))
            away = _safe_int(actual.get("away_score"))
            if home is None or away is None:
                continue
            result = bet_result_for(bet["outcome"], home, away)
            pnl = float(bet_pnl(result, bet["odds"], bet["stake"]))
            with self._lock:
                self._conn.execute(
                    "UPDATE local_bets SET result = ?, pnl = ?, settled_at = ? "
                    "WHERE id = ? AND result = 'pending'",
                    (result, pnl, now, bet["id"]),
                )
            settled += 1
        if settled:
            with self._lock:
                self._conn.commit()
        return settled

    # ------------------------------------------------------------- export

    def export_csv(self) -> str:
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(
            ["id", "match", "outcome", "odds", "stake", "result", "pnl",
             "settled_at", "created_at", "note"]
        )
        for b in self._all():
            w.writerow(
                [
                    b["id"],
                    b["match_label"] or f"match {b['match_id']}",
                    b["outcome"],
                    b["odds"],
                    b["stake"],
                    b["result"],
                    b["pnl"] if b["pnl"] is not None else "",
                    b["settled_at"] or "",
                    b["created_at"],
                    b["note"] or "",
                ]
            )
        return buf.getvalue()

    async def import_to_cloud(self, client) -> dict:
        """Upload every un-imported local row to the cloud journal.

        imported_at is stamped per row the instant its 201 lands, so a
        mid-batch quota stop never re-sends already-imported bets on retry.
        Per-row validation errors are skipped (reported, still local);
        quota_exceeded/auth_required abort the batch. A create that echoes
        a cloud id already imported this process is an idempotent replay —
        the batch stops without linking a second local row to it.

        Known limitation: a 201 response lost in transit produces a
        duplicate cloud row on retry — the POST carries no idempotency
        key and _imported_cloud_ids is in-memory only."""
        rows = self._all(
            "WHERE imported_at IS NULL", order="ORDER BY id ASC"
        )
        if not client.has_api_key:
            return {
                "status": "auth_required",
                "imported": 0,
                "remainingLocal": len(rows),
            }
        imported = 0
        errors = []
        status = "ok"
        for row in rows:
            body = {
                k: row[k]
                for k in _CREATE_FIELDS
                if row.get(k) is not None
            }
            res = await client.request(
                "POST", "/api/v1/journal/bets", json_body=body
            )
            if is_error(res):
                if res.get("status") in ("quota_exceeded", "auth_required"):
                    status = res["status"]
                    break
                errors.append(
                    {
                        "betId": row["id"],
                        "status": res.get("status"),
                        "reason": res.get("reason"),
                    }
                )
                continue
            cloud_id = res.get("id") if isinstance(res, dict) else None
            if cloud_id is not None and cloud_id in self._imported_cloud_ids:
                errors.append(
                    {
                        "betId": row["id"],
                        "status": "duplicate",
                        "reason": f"cloud bet id {cloud_id} already imported",
                    }
                )
                break
            if cloud_id is not None:
                self._imported_cloud_ids.add(cloud_id)
            with self._lock:
                self._conn.execute(
                    "UPDATE local_bets SET imported_at = ? WHERE id = ?",
                    (_utcnow(), row["id"]),
                )
                self._conn.commit()
            imported += 1
        out = {
            "status": status,
            "imported": imported,
            "remainingLocal": self._count_local(),
        }
        if errors:
            out["errors"] = errors
        return out
