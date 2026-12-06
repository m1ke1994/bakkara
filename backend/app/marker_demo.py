"""One fixed, virtual-only test per marker observation session."""
from __future__ import annotations

import json
from urllib.parse import urlsplit

AMOUNT = 10
ODDS = "1.90"


def marker_predeal(snapshot, expected_url):
    """Evidence from the actual observed page, never a cached list row."""
    actual = urlsplit(snapshot.get("url") or "")
    expected = urlsplit(expected_url)
    if not expected.netloc or (actual.scheme, actual.netloc, actual.path.rstrip("/")) != (
        expected.scheme, expected.netloc, expected.path.rstrip("/")
    ):
        return False
    if snapshot.get("finished") or snapshot.get("expired_screen"):
        return False
    counts = snapshot.get("counts") or {}
    return bool(
        counts.get("player_fields", 0) and counts.get("player_cards_containers", 0)
        and counts.get("player_card_boxes", 0) >= 2
        and str(snapshot.get("player_score_text") or "").strip() == "0"
        and str(snapshot.get("banker_score_text") or "").strip() == "0"
        and not snapshot.get("cards") and not snapshot.get("banker_cards")
    )


def update_marker_demo(db, sid, forecasts, observed, current, now, *, predeal=False):
    """Persist once, then settle from the same immutable forecast and final hand.

    This function has no access to the bookmaker, browser or live attempt ledger.
    Only the observer may provide predeal=True after a fresh DOM read.
    """
    db.execute("""CREATE TABLE IF NOT EXISTS marker_virtual_tests (
        session_id INTEGER PRIMARY KEY, game_id TEXT NOT NULL,
        round_number INTEGER NOT NULL, source_game_id TEXT NOT NULL,
        sources_json TEXT NOT NULL, suit TEXT NOT NULL,
        amount INTEGER NOT NULL, odds TEXT NOT NULL, created_at TEXT NOT NULL,
        result TEXT NOT NULL DEFAULT 'PENDING', checked_at TEXT,
        actual_cards_json TEXT, net INTEGER
    )""")
    row = db.execute("SELECT * FROM marker_virtual_tests WHERE session_id=?", (sid,)).fetchone()
    if row is None and predeal and current:
        mode = db.execute("SELECT mode FROM live_control WHERE id=1").fetchone() if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='live_control'"
        ).fetchone() else None
        gid = current.get("game_id")
        target = observed.get(gid) or {}
        candidates = [p for p in forecasts if p.get("target_game_id") == gid
                      and p.get("result") == "PENDING" and p.get("mode") == "LIVE"]
        if (mode and mode[0] == "DEMO" and len(candidates) == 1 and gid and target
                and not target.get("finished_at") and not target.get("player_hand_final")
                and target.get("cards_json") in (None, "[]")):
            p = candidates[0]
            db.execute("""INSERT OR IGNORE INTO marker_virtual_tests
                (session_id,game_id,round_number,source_game_id,sources_json,suit,amount,odds,created_at)
                VALUES(?,?,?,?,?,?,?,?,?)""", (sid, gid, p["target_round_number"], p["source_game_id"],
                p["sources_json"], p["predicted_suit"], AMOUNT, ODDS, now))
            row = db.execute("SELECT * FROM marker_virtual_tests WHERE session_id=?", (sid,)).fetchone()
    if row is not None and row["result"] == "PENDING":
        matches = [p for p in forecasts if p.get("target_game_id") == row["game_id"]
                   and p.get("source_game_id") == row["source_game_id"]
                   and p.get("predicted_suit") == row["suit"] and p.get("result") in ("WIN", "LOSE")]
        if len(matches) == 1:
            p = matches[0]
            db.execute("""UPDATE marker_virtual_tests SET result=?,checked_at=?,actual_cards_json=?,net=?
                WHERE session_id=? AND result='PENDING'""", (p["result"], now, p.get("actual_cards_json"),
                9 if p["result"] == "WIN" else -10, sid))
            row = db.execute("SELECT * FROM marker_virtual_tests WHERE session_id=?", (sid,)).fetchone()
    if row is None:
        return {"result": "WAITING", "amount": AMOUNT, "odds": ODDS}
    result = dict(row)
    result["source_round_numbers"] = json.loads(result.pop("sources_json"))
    return result
