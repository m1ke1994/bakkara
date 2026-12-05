"""Read-only full-history second-card statistics. No odds or bet execution.

The observations table is the source of truth. This is a retrospective score
of a fixed rule, not a claim that historical forecasts were placed in advance.
"""
from __future__ import annotations

from collections import Counter, deque
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Iterable

SUITS = {"hearts": "♥", "diamonds": "♦", "clubs": "♣", "spades": "♠",
         "♥": "♥", "♦": "♦", "♣": "♣", "♠": "♠"}
RANKS = frozenset(("A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"))
MAX_GAP_SECONDS = 600
# Numeric site IDs, not the repeating daily round number. Each candidate pair
# must also have consecutive round numbers AND plausible chronological times.
QUERY = """SELECT game_id,round_number,discovered_at,observed_at,finished_at,
    cards_json,completeness,calculation_status,final_snapshot_reverified,player_hand_final
    FROM observations ORDER BY CAST(game_id AS INTEGER), game_id"""


def timestamp(value):
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def hand(row):
    if not (row["player_hand_final"] or row["finished_at"]):
        return None
    if (row["completeness"] != "CONFIRMED" or row["calculation_status"] != "complete"
            or row["final_snapshot_reverified"] != 1):
        return None
    try:
        raw = json.loads(row["cards_json"])
        if not isinstance(raw, list) or len(raw) not in (2, 3):
            return None
        if not all(isinstance(card, dict) for card in raw):
            return None
        cards = sorted(raw, key=lambda card: card["position"])
        if [card["position"] for card in cards] != list(range(1, len(cards) + 1)):
            return None
        result = []
        for card in cards:
            rank = str(card["rank"]).strip().upper()
            suit = SUITS.get(str(card["suit"]).replace("\ufe0f", "").replace("\ufe0e", "").strip().lower())
            if rank not in RANKS or suit is None:
                return None
            result.append({"rank": rank, "suit": suit})
        return result
    except (KeyError, TypeError, ValueError):
        return None


def round_number(value):
    try:
        n = int(value)
        return n if 1 <= n <= 1440 else None
    except (TypeError, ValueError):
        return None


def identity(value):
    s = str(value)
    return int(s) if s.isascii() and s.isdigit() else None


def final_time(row):
    return timestamp(row["finished_at"] or row["observed_at"])


def adjacent(previous, current):
    a, b = round_number(previous["round_number"]), round_number(current["round_number"])
    left, right = identity(previous["game_id"]), identity(current["game_id"])
    t1, t2 = final_time(previous), final_time(current)
    return bool(a and b and b == a % 1440 + 1 and left is not None and right is not None
                and right > left and t1 and t2 and 0 <= (t2-t1).total_seconds() <= MAX_GAP_SECONDS)


def confirmed_results(rows: Iterable):
    """Yield confirmed hands in chronological order. Missing slots break pairs.

    Trailing unconfirmed/future slots do not erase the most recent *observed*
    losing streak. If a later confirmed hand arrives beyond a missing slot,
    the earlier streak is marked interrupted, not closed by WIN.
    """
    previous = previous_cards = None
    for row in rows:
        cards = hand(row)
        if cards is None:
            previous = previous_cards = None
            continue
        prediction = previous_cards[1]["suit"] if previous_cards and adjacent(previous, row) else None
        result = ("WIN" if prediction in {c["suit"] for c in cards} else "LOSE") if prediction else "GAP"
        yield {"game_id": row["game_id"], "round_number": row["round_number"],
               "at": row["finished_at"] or row["observed_at"], "cards": cards,
               "source_game_id": previous["game_id"] if prediction else None,
               "source_round_number": previous["round_number"] if prediction else None,
               "predicted_suit": prediction, "result": result}
        previous, previous_cards = row, cards


def summarize(entries, limit=100, selection=None):
    recent = deque(maxlen=limit)
    closed, interrupted = Counter(), Counter()
    count = wins = losses = streak = maximum = gaps = 0
    first_at = last_at = last_game_id = None
    selected = []
    for item in entries:
        if count == 0:
            first_at = item["at"]
        elif item["result"] == "GAP":
            gaps += 1
        count += 1
        if item["result"] == "WIN":
            wins += 1
            if streak:
                closed[streak] += 1
            streak = 0
        elif item["result"] == "LOSE":
            losses += 1
            streak += 1
            maximum = max(maximum, streak)
        else:
            if streak:
                interrupted[streak] += 1
            streak = 0
        item["lose_streak"] = streak if item["result"] != "GAP" else None
        last_at, last_game_id = item["at"], item["game_id"]
        recent.append(item)
        if selection and selection[0] <= count <= selection[1]:
            selected.append(item)
    histogram = closed + interrupted
    if streak:
        histogram[streak] += 1
    return {"strategy": "second_player_card", "confirmed_games": count,
            "checked_count": wins + losses, "wins": wins, "losses": losses,
            "win_rate": round(100 * wins / (wins + losses), 2) if wins + losses else None,
            "current_lose_streak": streak, "max_lose_streak": maximum,
            "gap_count": gaps, "first_at": first_at, "last_at": last_at,
            "last_game_id": last_game_id,
            "histogram": [{"length": k, "count": histogram[k], "closed_by_win": closed[k],
                           "interrupted": interrupted[k], "open": int(streak == k)}
                          for k in sorted(histogram)],
            "recent": list(reversed(selected if selection else recent))}


def read_archive(path: Path, limit=100, offset=0):
    """A consistent SQLite snapshot, bounded memory. Full history is never deleted.

    UI refreshes consume cached summary. Old pages use a second streaming pass
    in the same read transaction, avoiding a list of the entire archive.
    """
    limit = min(100, max(1, int(limit)))
    offset = max(0, int(offset))
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        result = summarize(confirmed_results(db.execute(QUERY)), limit)
        if offset:
            end = result["confirmed_games"] - offset
            result["recent"] = (summarize(confirmed_results(db.execute(QUERY)), limit,
                                          (max(1, end-limit+1), end))["recent"] if end > 0 else [])
        return result


def initialize_archive_indexes(path: Path):
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        # WAL allows the read-only dashboard snapshot to coexist with writes.
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE INDEX IF NOT EXISTS idx_monitor_numeric_game ON observations(CAST(game_id AS INTEGER),game_id)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_monitor_discovery ON observations(discovered_at)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_monitor_round_discovery ON observations(round_number,discovered_at)")
