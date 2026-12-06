"""Read-only Baccarat observation helpers.

The functions in this module intentionally work on DOM data only.  They do
not inspect odds, create coupons, or interact with any betting controls.
"""
from __future__ import annotations

import json
import hashlib
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

from .draw_rules import card_points
from .suit_calculator import (
    SUIT_SYMBOL_TO_NAME,
    calculate_cards_suit,
    calculate_final_result,
    normalize_suit,
)


@dataclass
class Game:
    game_id: str
    url: str
    time: str
    round_number: str
    status: str
    position: int
    active: bool = False
    player_score: str = ""
    banker_score: str = ""
    status_text: str = ""
    round_number_diagnostic: str = ""
    round_row_fragment: str = ""
    finished: bool = False
    started: bool = False
    is_countdown_to_start: bool = False
    timer_evidence: str = ""
    state_evidence: str = ""
    upcoming_by_sequence: bool = False


def is_finished_status(value: str) -> bool:
    normalized = value.casefold()
    negated = re.search(r"\bне\s+(?:была\s+)?(?:заверш|оконч)", normalized)
    return not negated and any(token in normalized for token in ("заверш", "оконч"))


def is_finished_flag_text(value: str) -> bool:
    """The in-game terminal flag is an exact, visible-text match, not a CSS class."""
    return " ".join(value.casefold().split()) == "игра завершена"


def classify_game_status(value: str) -> str:
    """Normalize only explicit status text; never infer state from a timer."""
    normalized = " ".join(value.casefold().split())
    if is_finished_status(normalized):
        return "Завершена"
    if any(token in normalized for token in ("идёт", "идет", "в игре", "live", "проводится")):
        return "Идёт"
    if any(token in normalized for token in ("ожида", "предстоит", "скоро", "ставки до начала")):
        return "Ожидается"
    return "Не удалось определить"


_COUNTDOWN_MARKERS = (
    "countdown", "pre-match", "before start", "not started", "ожидает начала",
    "до начала", "предстоит", "обратный отсчет", "обратный отсчёт",
)
_STARTED_MARKERS = (
    "live", "in progress", "started", "в игре", "идёт", "идет", "началась", "начался",
)


def _started_evidence(value: str) -> bool:
    """Ignore explicit negations such as ``not started`` and ``не началась``."""
    normalized = value.casefold()
    normalized = re.sub(r"\bnot[\s_-]+(?:started|in[\s_-]+progress|live)\b", " ", normalized)
    normalized = re.sub(r"\bне\s+(?:началась|начался|идёт|идет|в игре)\b", " ", normalized)
    return any(marker in normalized for marker in _STARTED_MARKERS)


def classify_game(game: Game) -> str:
    """Classify from explicit DOM state; a timer or 0:0 alone is insufficient."""
    status_text = " ".join((game.status_text, game.status)).casefold()
    timer_evidence = game.timer_evidence.casefold()
    state_evidence = game.state_evidence.casefold()
    if (game.finished or game.status.upper() == "FINISHED"
            or is_finished_status(status_text)
            or is_finished_status(state_evidence)
            or bool(re.search(r"\b(?:finished|ended)\b", f"{status_text} {state_evidence}"))):
        return "FINISHED"

    player_score = _score_value(game.player_score)
    banker_score = _score_value(game.banker_score)
    if (game.started or game.status.upper() == "STARTED"
            or _started_evidence(status_text)
            or _started_evidence(timer_evidence)
            or _started_evidence(state_evidence)
            or (player_score is not None and player_score > 0)
            or (banker_score is not None and banker_score > 0)):
        return "STARTED"

    countdown = (game.is_countdown_to_start
                 or any(marker in status_text for marker in _COUNTDOWN_MARKERS)
                 or any(_explicit_timer_state(timer_evidence, marker) for marker in _COUNTDOWN_MARKERS)
                 or any(_explicit_timer_state(state_evidence, marker) for marker in _COUNTDOWN_MARKERS))
    # A genuine countdown is the preferred proof. Some live site layouts
    # render no countdown text at all, even though a currently playing game
    # immediately precedes numbered, zero-zero future rows in the same list.
    # This second independent proof is created only by infer_upcoming_games().
    if ((countdown and bool(game.time.strip())) or game.upcoming_by_sequence) and player_score == 0 and banker_score == 0:
        return "UPCOMING"
    return "UNKNOWN"


def infer_upcoming_games(games: list[Game]) -> list[Game]:
    """Identify zero-zero future rows *only* behind a confirmed live round.

    This is a read-only navigation fallback for a Baccarat site which omits
    countdown labels. A timer or a zero-zero score on its own never suffices.
    Stop extending the chain at missing/non-consecutive round numbers or
    an explicit started/finished row; never fabricate round numbers or times.
    """
    ordered = sorted(games, key=lambda item: item.position)
    preceding: int | None = None
    for game in ordered:
        status = classify_game(game)
        raw = game.round_number.strip()
        number = int(raw) if raw.isdecimal() else None
        if status in ("STARTED", "FINISHED") and number is not None:
            preceding = number
            continue
        if (status == "UNKNOWN" and preceding is not None and number is not None
                and ((number - preceding) % 1440) == 1 and game.url
                and _score_value(game.player_score) == 0
                and _score_value(game.banker_score) == 0):
            game.upcoming_by_sequence = True
        # Do not extrapolate more than one step from a completed/live anchor;
        # an explicit UPCOMING row and an inferred row are not proof of
        # what follows, and must not turn all zero-zero rows into candidates.
        preceding = None
    return games


def _score_value(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    text = str(value).strip()
    return int(text) if text.isdigit() else None


def _explicit_timer_state(evidence: str, marker: str) -> bool:
    """Match status metadata, never the timer's numeric display text."""
    normalized = re.sub(r"[\s_-]+", " ", evidence.casefold())
    normalized_marker = re.sub(r"[\s_-]+", " ", marker.casefold())
    if marker in {"live", "started", "in progress"}:
        return bool(re.search(rf"(?<![a-z]){re.escape(normalized_marker)}(?![a-z])", normalized))
    if marker in {"countdown", "pre-match", "before start", "not started"}:
        return bool(re.search(rf"(?<![a-z]){re.escape(normalized_marker)}(?![a-z])", normalized))
    return normalized_marker in normalized


def is_same_upcoming_game(selected: Game, observed: Game) -> bool:
    """Require the same ID, URL, round and a still-upcoming DOM state before goto."""
    return (selected.game_id == observed.game_id
            and selected.url == observed.url
            and selected.round_number == observed.round_number
            and classify_game(observed) == "UPCOMING")


class _Node:
    def __init__(self, tag: str, attrs: dict[str, str], parent: _Node | None = None) -> None:
        self.tag, self.attrs, self.children, self.parent = tag, attrs, [], parent

    def text(self) -> str:
        return " ".join(" ".join(child.text().split()) if isinstance(child, _Node) else child for child in self.children).strip()


class _Tree(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.root, self.stack = _Node("root", {}), []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        parent = self.stack[-1] if self.stack else self.root
        node = _Node(tag, {key: value or "" for key, value in attrs}, parent)
        parent.children.append(node)
        self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data: str) -> None:
        (self.stack[-1] if self.stack else self.root).children.append(data)


def _has_class(node: _Node, class_name: str) -> bool:
    return class_name in node.attrs.get("class", "").split()


def _find(node: _Node, class_name: str) -> list[_Node]:
    found: list[_Node] = []
    for child in node.children:
        if isinstance(child, _Node):
            if _has_class(child, class_name):
                found.append(child)
            found.extend(_find(child, class_name))
    return found


def _find_tag(node: _Node, tag_name: str) -> list[_Node]:
    found: list[_Node] = []
    for child in node.children:
        if isinstance(child, _Node):
            if child.tag == tag_name:
                found.append(child)
            found.extend(_find_tag(child, tag_name))
    return found


def _find_all_nodes(node: _Node) -> list[_Node]:
    found: list[_Node] = []
    for child in node.children:
        if isinstance(child, _Node):
            found.append(child)
            found.extend(_find_all_nodes(child))
    return found


def _state_metadata(node: _Node | None) -> str:
    """Read state-bearing attributes from a node and two nearby ancestors."""
    values: list[str] = []
    current = node
    for _ in range(8):
        if current is None:
            break
        for name in ("class", "title", "aria-label", "data-state", "data-status", "data-test"):
            value = current.attrs.get(name, "").strip()
            if value:
                values.append(value)
        current = getattr(current, "parent", None)
    return " ".join(values)[:500]


def _row_state_metadata(node: _Node) -> str:
    values: list[str] = []
    for candidate in [node, *_find_all_nodes(node)]:
        for name in ("class", "title", "aria-label", "data-state", "data-status", "data-test"):
            value = candidate.attrs.get(name, "").strip()
            if value:
                values.append(value)
    return " ".join(values)[:1500]


def parse_game_list_html(
    html: str,
    base_url: str,
    player_name_text: str = "Игрок",
    banker_name_text: str = "Банкир",
) -> list[Game]:
    """Extract games only from the Baccarat championship game lists."""
    tree = _Tree(); tree.feed(html)
    games: list[Game] = []
    position = 0
    for section in _find(tree.root, "dashboard-champ-body"):
        for game_list in _find(section, "dashboard-champ-body__games"):
            rows = _find(game_list, "dashboard-game")
            if not rows:
                rows = [node for node in _find_all_nodes(game_list)
                        if _has_class(node, "dashboard-game-block") and _has_class(node, "dashboard-game__block")]
            for node in rows:
                list_position = position
                position += 1
                nodes = _find_all_nodes(node)
                game_container = next((candidate for candidate in [node, *nodes]
                                       if _has_class(candidate, "dashboard-game-block")
                                       and _has_class(candidate, "dashboard-game__block")), node)
                links = _find(game_container, "dashboard-game-block__link") or _find(node, "dashboard-game-block__link")
                if not links or not links[0].attrs.get("href"):
                    continue
                url = urljoin(base_url, links[0].attrs["href"])
                parsed_url = urlparse(url)
                if not re.search(r"/baccarat/|baccara", parsed_url.path.casefold()):
                    continue
                match = re.search(r"/(\d+)(?:-[^/]+)?/?$", parsed_url.path)
                game_id = match.group(1) if match else "url:" + hashlib.sha256(
                    (parsed_url.path + ("?" + parsed_url.query if parsed_url.query else "")).casefold().encode("utf-8")
                ).hexdigest()[:16]
                def field(name: str) -> str:
                    # The live site has shipped both a nested info container and
                    # a sibling layout. Keep the lookup scoped to this game row.
                    values = _find(game_container, name) or _find(node, name)
                    return values[0].text() if values else ""
                def count_field(name: str) -> int:
                    return len(_find(game_container, name) or _find(node, name))
                period, additional, clock = (field("dashboard-game-info__period"),
                                             field("dashboard-game-info__additional-info"),
                                             field("dashboard-game-info__time"))
                round_fields = ((".dashboard-game-info__period", period),
                                (".dashboard-game-info__additional-info", additional))
                round_entry = ((".dashboard-game-info__additional-info", additional)
                               if additional.strip().isdigit() else None)
                round_number = additional.strip() if round_entry else ""
                status_text = " ".join(value for _, value in round_fields if value and not value.strip().isdigit())
                info_text = field("dashboard-game-block__info")
                market_counts = [item.text() for item in _find(game_container, "dashboard-game-more__count")]
                round_number_diagnostic = (
                    f"Номер раздачи: {round_number or 'не найден'}"
                    f"{f' из {round_entry[0]}' if round_entry else ''}; "
                    f".dashboard-game-info__period={count_field('dashboard-game-info__period')}, "
                    f".dashboard-game-info__additional-info={count_field('dashboard-game-info__additional-info')}, "
                    f".dashboard-game-block__info text={info_text!r}; "
                    f".dashboard-game-more__count игнорируется как число рынков ({', '.join(market_counts) or 'узел отсутствует'}); "
                    "ID игры из URL не используется как номер раздачи."
                )
                status = classify_game_status(status_text)
                timer_nodes = _find(game_container, "dashboard-game-info__time") or _find(node, "dashboard-game-info__time")
                timer_node = timer_nodes[0] if timer_nodes else None
                timer_evidence = _state_metadata(timer_node)
                player_score, banker_score = "", ""
                team_containers = _find(game_container, "dashboard-game-block__teams")
                if team_containers:
                    names = [name.text().strip().casefold() for name in _find(team_containers[0], "ui-team-score-name")]
                    total_rows = _find(team_containers[0], "ui-game-scores__item--total")
                    scores = _find(total_rows[0], "ui-game-scores__num") if total_rows else []
                    if len(scores) == 2 and len(names) >= 2:
                        score_by_team = {name: score.text().strip() for name, score in zip(names, scores)}
                        player_score = score_by_team.get(player_name_text.strip().casefold(), "")
                        banker_score = score_by_team.get(banker_name_text.strip().casefold(), "")
                row_state_evidence = _row_state_metadata(game_container)
                state_evidence = f"{status_text} {timer_evidence} {row_state_evidence}".casefold()
                finished = is_finished_status(status_text) or is_finished_status(row_state_evidence) or bool(
                    re.search(r"\b(?:finished|ended)\b", state_evidence)
                )
                started = (_started_evidence(state_evidence)
                           or (_score_value(player_score) is not None and _score_value(player_score) > 0)
                           or (_score_value(banker_score) is not None and _score_value(banker_score) > 0))
                is_countdown = bool(clock.strip()) and any(
                    _explicit_timer_state(state_evidence, marker) for marker in _COUNTDOWN_MARKERS
                )
                games.append(Game(game_id, url, clock, round_number, status, list_position,
                                  player_score=player_score, banker_score=banker_score,
                                  status_text=status_text,
                                  round_number_diagnostic=round_number_diagnostic,
                                  finished=finished, started=started,
                                  is_countdown_to_start=is_countdown,
                                  timer_evidence=timer_evidence,
                                  state_evidence=row_state_evidence))
    return games


def list_timer_seconds(value: str | None) -> int | None:
    """Read the displayed MM:SS delay to a future Baccarat round."""
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", str(value or "").strip())
    if not match or int(match.group(2)) >= 60:
        return None
    return int(match.group(1)) * 60 + int(match.group(2))


def choose_observation_game(
    games: list[Game], handled_ids: set[str],
    *, after_round: int | None = None, prefer_betting_window: bool = False,
) -> Game | None:
    """Do not lose the next live hand while recovering stale/finished games.

    Active first; then the nearest future zero-zero hand, including rows whose
    explicit UPCOMING text was absent; only then recover finished hands.
    A future game more than one minute away is not worth opening early:
    prefer refreshing the list until it is closer to its start.
    """
    readable = [g for g in games if g.game_id and g.url and g.game_id not in handled_ids]
    if prefer_betting_window:
        open_games = [g for g in readable if classify_game(g) == "UPCOMING"
                      and ((seconds := list_timer_seconds(g.time)) is None or seconds > 0)]
        if after_round is not None:
            open_games = [g for g in open_games if g.round_number.isdecimal()
                          and 0 < (int(g.round_number) - after_round) % 1440 <= 60]
            if open_games:
                return min(open_games, key=lambda g: ((int(g.round_number)-after_round) % 1440,
                                                      list_timer_seconds(g.time) or 10000, g.position))
        elif open_games:
            return min(open_games, key=lambda g: (list_timer_seconds(g.time) or 10000, g.position))
    if after_round is not None:
        # A finished #400 must lead to #401 (or the earliest available later
        # physical round), never back to #399 or stale archive recovery.
        future = []
        for game in readable:
            raw = game.round_number.strip()
            if not raw.isdecimal():
                continue
            distance = (int(raw) - after_round) % 1440
            # Finished hands are recovered on the isolated history page.
            # Opening them in the live sequence consumes the next betting window.
            state = classify_game(game)
            if 0 < distance <= 60 and state != "FINISHED":
                future.append((distance, game))
        if future:
            # Following a numbered sequence takes precedence over guessed
            # UPCOMING/STARTED statuses and arbitrary list order. Reserve
            # the page for #N+1 immediately, even during its countdown.
            return min(future, key=lambda pair: pair[0])[1]
        # No later physical round has appeared yet. Recheck the list instead
        # of moving backwards to completed games with stale STARTED badges.
        return None
    active = [g for g in readable if classify_game(g) == "STARTED"]
    if active:
        return min(active, key=lambda g: g.position)
    near_future = [g for g in readable if classify_game(g) in ("UPCOMING", "UNKNOWN")
                   and g.player_score.strip() == "0" and g.banker_score.strip() == "0"
                   and (list_timer_seconds(g.time) is None
                        or list_timer_seconds(g.time) <= 60)]
    if near_future:
        return min(near_future, key=lambda g: (
            list_timer_seconds(g.time) if list_timer_seconds(g.time) is not None else 10000,
            g.position))
    # Avoid 12-second backfills when a fresh upcoming game is about to start.
    countdowns = [list_timer_seconds(g.time) for g in readable
                  if classify_game(g) in ("UPCOMING", "UNKNOWN")
                  and g.player_score.strip() == "0" and g.banker_score.strip() == "0"]
    if any(t is not None and t < 80 for t in countdowns):
        return None
    finished = [g for g in readable if classify_game(g) == "FINISHED"]
    if finished:
        return min(finished, key=lambda g: g.position)
    # If the list does not expose scores/timer at all, inspect the real game
    # URL rather than leaving the observer idle forever. This is a last
    # resort; never use it ahead of a fresh zero-zero hand.
    unknown = [g for g in readable if classify_game(g) == "UNKNOWN"
               and (list_timer_seconds(g.time) is None
                    or list_timer_seconds(g.time) <= 60)]
    return min(unknown, key=lambda g: g.position) if unknown else None


def choose_next_game(
    games: list[Game], handled_ids: set[str], inspect_ids: set[str] | None = None,
) -> Game | None:
    """Return the first unhandled, explicitly upcoming row in DOM order."""
    del inspect_ids  # Pending forecasts do not authorize opening a started/unknown row.
    return next((game for game in sorted(games, key=lambda item: item.position)
                 if game.game_id not in handled_ids and classify_game(game) == "UPCOMING"), None)


def suit_from_values(*values: str) -> str | None:
    text = " ".join(values).lower()
    for suit in ("hearts", "diamonds", "clubs", "spades"):
        if re.search(rf"(?:suit-|cardsuits\|){suit}\b", text, re.I):
            return suit
    return None


def valid_card_rank(value: str) -> bool:
    return value.strip().upper() in {"A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"}


def parse_player_cards_snapshot_html(html: str, player_name_text: str = "Игрок") -> dict[str, Any]:
    """Return only revealed Player cards and count empty/unconfirmed slots."""
    tree = _Tree(); tree.feed(html)
    sides = _find(tree.root, "baccarat-player")
    player_name = player_name_text.strip().casefold()
    player = next((side for side in sides
                   if any(name.text().casefold() == player_name
                          for name in _find(side, "baccarat-player__name"))), None)
    if player is None:
        return {"cards": [], "cards_count": 0, "pending_card_slots": 0}
    containers = _find(player, "baccarat-player__cards")
    if not containers:
        return {"cards": [], "cards_count": 0, "pending_card_slots": 0}
    cards: list[dict[str, str]] = []
    pending = 0
    for position, card in enumerate(_find(containers[0], "baccarat-player__card-box"), start=1):
        ranks = _find(card, "baccarat-card__rank")
        rank = ranks[0].text() if ranks else ""
        svg_values = [node.attrs.get("data-v-ico", "") for node in _find_tag(card, "svg")]
        class_values = [node.attrs.get("class", "") for node in _find_all_nodes(card)]
        suit = suit_from_values(card.attrs.get("class", ""), *class_values, *svg_values)
        if valid_card_rank(rank) and suit:
            cards.append({"position": position, "rank": rank.strip().upper(), "suit": suit})
        else:
            pending += 1
    return {"cards": cards, "cards_count": len(cards), "pending_card_slots": pending}


def parse_player_cards_html(html: str, player_name_text: str = "Игрок") -> list[dict[str, str]]:
    """Compatibility wrapper for callers interested in cards only."""
    return parse_player_cards_snapshot_html(html, player_name_text)["cards"]


def classify_player_scan(
    *,
    player_field_present: bool,
    cards_container_present: bool,
    card_boxes_count: int,
    cards_count: int,
    pending_card_slots: int,
    finished: bool,
) -> tuple[str, str]:
    """Classify only observed Player markup; no absent DOM is treated as empty cards."""
    if not player_field_present:
        return "PLAYER_FIELD_NOT_FOUND", "PARTIAL"
    if not cards_container_present:
        return "PLAYER_CARDS_CONTAINER_NOT_FOUND", "PARTIAL"
    if card_boxes_count and pending_card_slots:
        return "CARDS_UNCONFIRMED", "PARTIAL"
    if finished and cards_count:
        return "CARDS_CONFIRMED", "CONFIRMED"
    if cards_count:
        return "CARDS_FOUND", "PARTIAL"
    return "CARDS_NOT_FOUND", "PARTIAL"


def evaluate_prediction(
    predicted_suit: Any,
    actual_cards: list[dict[str, Any]],
    *,
    finished_confirmed: bool,
    final_snapshot_reverified: bool,
    pending_card_slots: int = 0,
    player_hand_final: bool = False,
) -> str:
    """Compare one incoming forecast with a confirmed final Player snapshot."""
    expected = normalize_suit(predicted_suit)
    if not expected:
        return "UNKNOWN"
    if not (finished_confirmed or player_hand_final):
        return "PENDING"
    if (not expected or not final_snapshot_reverified or pending_card_slots
            or len(actual_cards) not in (2, 3)
            or any(not valid_card_rank(str(card.get("rank", ""))) for card in actual_cards)):
        return "UNKNOWN"
    actual = [normalize_suit(card.get("suit")) for card in actual_cards]
    if any(suit is None for suit in actual):
        return "UNKNOWN"
    return "WIN" if expected in actual else "LOSE"


class ObservationStore:
    HISTORY_LIMIT = 100

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS observations (
                game_id TEXT PRIMARY KEY, url TEXT NOT NULL, round_number TEXT,
                discovered_at TEXT NOT NULL, finished_at TEXT, cards_json TEXT NOT NULL,
                completeness TEXT NOT NULL, reason TEXT,
                list_position INTEGER NOT NULL DEFAULT 0,
                site_status TEXT NOT NULL DEFAULT 'Не удалось определить',
                player_score TEXT NOT NULL DEFAULT '', banker_score TEXT NOT NULL DEFAULT '',
                scan_result TEXT NOT NULL DEFAULT '', last_scanned_at TEXT NOT NULL DEFAULT '',
                game_time TEXT NOT NULL DEFAULT '', final_snapshot_reverified INTEGER,
                observed_at TEXT NOT NULL DEFAULT '', calculated_suit TEXT,
                calculation_status TEXT NOT NULL DEFAULT 'not_calculated',
                prediction_for_next_round TEXT, prediction_checked INTEGER, prediction_hit INTEGER,
                player_hand_final INTEGER NOT NULL DEFAULT 0)
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(observations)")}
            migrations = {
                "list_position": "INTEGER NOT NULL DEFAULT 0",
                "site_status": "TEXT NOT NULL DEFAULT 'Не удалось определить'",
                "player_score": "TEXT NOT NULL DEFAULT ''",
                "banker_score": "TEXT NOT NULL DEFAULT ''",
                "scan_result": "TEXT NOT NULL DEFAULT ''",
                "last_scanned_at": "TEXT NOT NULL DEFAULT ''",
                "game_time": "TEXT NOT NULL DEFAULT ''",
                "final_snapshot_reverified": "INTEGER",
                "observed_at": "TEXT NOT NULL DEFAULT ''",
                "calculated_suit": "TEXT",
                "calculation_status": "TEXT NOT NULL DEFAULT 'not_calculated'",
                "prediction_for_next_round": "TEXT",
                "prediction_checked": "INTEGER",
                "prediction_hit": "INTEGER",
                "player_hand_final": "INTEGER NOT NULL DEFAULT 0",
                "baccarat_outcome": "TEXT NOT NULL DEFAULT ''",
                "banker_cards_json": "TEXT NOT NULL DEFAULT '[]'",
                "banker_hand_final": "INTEGER NOT NULL DEFAULT 0",
                "banker_final_count": "INTEGER",
                "banker_count_evidence": "TEXT NOT NULL DEFAULT ''",
                "outcome_confirmed_at": "TEXT",
            }
            for name, declaration in migrations.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE observations ADD COLUMN {name} {declaration}")
            db.execute("UPDATE observations SET round_number=NULL WHERE round_number=''")
            db.execute("""CREATE TABLE IF NOT EXISTS predictions (
                source_game_id TEXT PRIMARY KEY,
                source_round_number TEXT,
                target_game_id TEXT UNIQUE,
                target_round_number TEXT,
                predicted_suit TEXT,
                actual_player_cards TEXT,
                prediction_result TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                checked_at TEXT,
                FOREIGN KEY(source_game_id) REFERENCES observations(game_id),
                FOREIGN KEY(target_game_id) REFERENCES observations(game_id))""")
            target_column = next(row for row in db.execute("PRAGMA table_info(predictions)")
                                 if row[1] == "target_game_id")
            if target_column[3]:
                db.execute("ALTER TABLE predictions RENAME TO predictions_v1")
                db.execute("""CREATE TABLE predictions (
                    source_game_id TEXT PRIMARY KEY,
                    source_round_number TEXT,
                    target_game_id TEXT UNIQUE,
                    target_round_number TEXT,
                    predicted_suit TEXT,
                    actual_player_cards TEXT,
                    prediction_result TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    checked_at TEXT,
                    FOREIGN KEY(source_game_id) REFERENCES observations(game_id),
                    FOREIGN KEY(target_game_id) REFERENCES observations(game_id))""")
                db.execute("""INSERT INTO predictions(source_game_id,source_round_number,target_game_id,
                    target_round_number,predicted_suit,actual_player_cards,prediction_result,reason,created_at,checked_at)
                    SELECT source_game_id,source_round_number,target_game_id,target_round_number,predicted_suit,
                    actual_player_cards,prediction_result,reason,created_at,checked_at FROM predictions_v1""")
                db.execute("DROP TABLE predictions_v1")
                db.execute("DROP INDEX IF EXISTS idx_predictions_target")
            db.execute("CREATE INDEX IF NOT EXISTS idx_predictions_target ON predictions(target_game_id)")
            db.execute("""CREATE TABLE IF NOT EXISTS observation_recovery (
                game_id TEXT PRIMARY KEY, checked_at TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS observation_migrations (
                name TEXT PRIMARY KEY)""")
            if not db.execute("SELECT 1 FROM observation_migrations WHERE name='timer_two_v1'").fetchone():
                # Old timer-only conclusions are not proof of a final hand.
                db.execute("""UPDATE observations SET final_snapshot_reverified=0,
                    player_hand_final=0,calculated_suit=NULL,calculation_status='incomplete',
                    prediction_for_next_round=NULL,completeness='PARTIAL',
                    reason=COALESCE(reason,'') || ' Требуется повторная проверка: таймер не подтверждает конец раздачи.'
                    WHERE finished_at IS NULL AND player_hand_final=1
                    AND reason LIKE '%таймер%'""")
                db.execute("INSERT INTO observation_migrations VALUES('timer_two_v1')")
            if not db.execute("SELECT 1 FROM observation_migrations WHERE name='draw_rule_v1'").fetchone():
                for game_id, raw, banker_score in db.execute(
                        "SELECT game_id,cards_json,banker_score FROM observations").fetchall():
                    try:
                        cards = json.loads(raw)
                        if not isinstance(cards, list) or any(not isinstance(c, dict) for c in cards):
                            continue
                    except (TypeError, ValueError):
                        continue
                    points = [card_points(c.get("rank")) for c in cards]
                    # A final Banker score below 8 rules out a natural 8/9.
                    # A low two-card Player total therefore requires a third.
                    if (len(cards) == 2 and None not in points and sum(points) % 10 <= 5
                            and str(banker_score).isdigit() and int(banker_score) < 8):
                        db.execute("""UPDATE observations SET final_snapshot_reverified=0,
                            player_hand_final=0,calculated_suit=NULL,calculation_status='incomplete',
                            prediction_for_next_round=NULL,completeness='PARTIAL',
                            reason='По правилам добора не хватает третьей карты; требуется повторная проверка.'
                            WHERE game_id=?""", (game_id,))
                db.execute("INSERT INTO observation_migrations VALUES('draw_rule_v1')")
            self._backfill_legacy_calculations(db)
            db.execute("CREATE INDEX IF NOT EXISTS idx_observations_observed_at ON observations(observed_at)")
            self._trim_completed_history(db)

    @classmethod
    def _trim_completed_history(cls, db: sqlite3.Connection) -> None:
        """Keep the newest completed hands; leave unfinished games recoverable."""
        old_ids = [row[0] for row in db.execute("""
            SELECT game_id FROM observations
            WHERE cards_json<>'[]' AND (player_hand_final=1 OR finished_at IS NOT NULL)
            ORDER BY COALESCE(NULLIF(observed_at,''),last_scanned_at,discovered_at) DESC,
                     discovered_at DESC, game_id DESC
            LIMIT -1 OFFSET ?
        """, (cls.HISTORY_LIMIT,)).fetchall()]
        for start in range(0, len(old_ids), 400):
            group = old_ids[start:start + 400]
            placeholders = ",".join("?" for _ in group)
            db.execute(f"DELETE FROM predictions WHERE source_game_id IN ({placeholders}) "
                       f"OR target_game_id IN ({placeholders})", group + group)
            db.execute(f"DELETE FROM observation_recovery WHERE game_id IN ({placeholders})", group)
            db.execute(f"DELETE FROM observations WHERE game_id IN ({placeholders})", group)

    def clear_all(self) -> None:
        """Delete observation state without touching settings, auth, or other tables."""
        with sqlite3.connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM predictions")
            db.execute("DELETE FROM observation_recovery")
            db.execute("DELETE FROM observations")

    def record_unresolved_transition(self, source_game_id: str, reason: str) -> dict[str, Any] | None:
        """End an active forecast chain without assigning it to a guessed game."""
        now = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            source = db.execute("""SELECT round_number,calculated_suit,calculation_status,finished_at,player_hand_final
                FROM observations WHERE game_id=?""", (source_game_id,)).fetchone()
            if not source or not (source["finished_at"] or source["player_hand_final"]):
                return None
            existing = db.execute("SELECT prediction_result FROM predictions WHERE source_game_id=?",
                                  (source_game_id,)).fetchone()
            if existing and existing["prediction_result"] in {"WIN", "LOSE"}:
                return None
            db.execute("""INSERT INTO predictions(source_game_id,source_round_number,target_game_id,
                target_round_number,predicted_suit,actual_player_cards,prediction_result,reason,created_at,checked_at)
                VALUES(?,?,NULL,NULL,?,NULL,'UNKNOWN',?,?,?)
                ON CONFLICT(source_game_id) DO UPDATE SET target_game_id=NULL,target_round_number=NULL,
                actual_player_cards=NULL,prediction_result='UNKNOWN',reason=excluded.reason,
                checked_at=excluded.checked_at""",
                (source_game_id, source["round_number"],
                 source["calculated_suit"] if source["calculation_status"] == "complete" else None,
                 reason, now, now))
        return {"source_game_id": source_game_id, "target_game_id": None,
                "source_round_number": source["round_number"], "target_round_number": None,
                "predicted_suit": source["calculated_suit"], "prediction_result": "UNKNOWN",
                "reason": reason}

    def link_active_transition(self, source_game_id: str, target_game: Game) -> dict[str, Any] | None:
        """Link a forecast to the exact next game selected by the running scanner.

        Numeric round adjacency is deliberately irrelevant here. The in-memory
        observer chain, not historical timestamps or list neighbors, establishes
        that this target follows the source.
        """
        now = datetime.now(timezone.utc).isoformat()
        source_round = ""
        predicted = None
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            source = db.execute("""SELECT round_number,calculated_suit,calculation_status,finished_at,player_hand_final
                FROM observations WHERE game_id=?""", (source_game_id,)).fetchone()
            if not source or not (source["finished_at"] or source["player_hand_final"]):
                return None
            source_round = source["round_number"] or ""
            if source["calculation_status"] == "complete":
                predicted = source["calculated_suit"]
            result = "PENDING" if predicted else "UNKNOWN"
            reason = ("Связано по фактической последовательности сканера; номера раздач сверены планировщиком."
                      if predicted else "Игра завершена, но расчётная масть не подтверждена.")
            old_for_source = db.execute("SELECT * FROM predictions WHERE source_game_id=?",
                                        (source_game_id,)).fetchone()
            if old_for_source and old_for_source["prediction_result"] in {"WIN", "LOSE"}:
                return {"source_game_id": source_game_id, "target_game_id": old_for_source["target_game_id"],
                        "source_round_number": old_for_source["source_round_number"],
                        "target_round_number": old_for_source["target_round_number"],
                        "predicted_suit": old_for_source["predicted_suit"],
                        "prediction_result": old_for_source["prediction_result"],
                        "reason": old_for_source["reason"]}
            if (old_for_source and old_for_source["prediction_result"] in {"UNKNOWN", "SKIPPED"}
                    and old_for_source["target_game_id"] is None):
                # A previously recorded chain break is terminal; only a fresh
                # source game may create a new active transition.
                return None

            target_link = db.execute("SELECT * FROM predictions WHERE target_game_id=?",
                                     (target_game.game_id,)).fetchone()
            if target_link and target_link["source_game_id"] != source_game_id:
                if target_link["prediction_result"] in {"WIN", "LOSE"}:
                    return None
                # Old unconfirmed associations came from DOM/round heuristics.
                # Detach them before associating the target selected now.
                db.execute("""UPDATE predictions SET target_game_id=NULL,target_round_number=NULL,
                    actual_player_cards=NULL,prediction_result='UNKNOWN',
                    reason='Старая неподтверждённая связь снята: игра выбрана новой цепочкой сканера.',
                    checked_at=? WHERE source_game_id=?""", (now, target_link["source_game_id"]))

            db.execute("""UPDATE observations SET round_number=COALESCE(NULLIF(?,''),round_number),
                list_position=? WHERE game_id=?""",
                (target_game.round_number or "", target_game.position, target_game.game_id))
            if old_for_source:
                db.execute("""UPDATE predictions SET source_round_number=?,target_game_id=?,
                    target_round_number=?,predicted_suit=?,actual_player_cards=NULL,
                    prediction_result=?,reason=?,created_at=?,checked_at=NULL WHERE source_game_id=?""",
                    (source_round or None, target_game.game_id, target_game.round_number or None,
                     predicted, result, reason, now, source_game_id))
            else:
                db.execute("""INSERT INTO predictions(source_game_id,source_round_number,target_game_id,
                    target_round_number,predicted_suit,actual_player_cards,prediction_result,reason,created_at,checked_at)
                    VALUES(?,?,?,?,?,NULL,?,?,?,NULL)""",
                    (source_game_id, source_round or None, target_game.game_id,
                     target_game.round_number or None, predicted, result, reason, now))

        self.refresh_prediction_target(target_game.game_id)
        settled = self.get(target_game.game_id) or {}
        return {"source_game_id": source_game_id, "target_game_id": target_game.game_id,
                "source_round_number": source_round or None,
                "target_round_number": target_game.round_number or None,
                "predicted_suit": predicted,
                "prediction_result": settled.get("prediction_result", result),
                "reason": settled.get("prediction_reason", reason)}

    def break_incoming_transition(self, target_game_id: str, reason: str) -> bool:
        """Mark an unsettled incoming forecast unknown when its scan chain is lost."""
        now = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(self.path) as db:
            row = db.execute("SELECT source_game_id,prediction_result FROM predictions WHERE target_game_id=?",
                             (target_game_id,)).fetchone()
            if not row or row[1] in {"WIN", "LOSE"}:
                return False
            db.execute("""UPDATE predictions SET actual_player_cards=NULL,prediction_result='UNKNOWN',
                reason=?,checked_at=? WHERE source_game_id=?""", (reason, now, row[0]))
        return True

    @staticmethod
    def _backfill_legacy_calculations(db: sqlite3.Connection) -> None:
        """Backfill only timestamps and final suit results supported by existing records."""
        rows = db.execute("""SELECT game_id,finished_at,cards_json,completeness,scan_result,
            observed_at,last_scanned_at,discovered_at,calculated_suit,calculation_status
            FROM observations""").fetchall()
        for row in rows:
            game_id, finished_at, cards_json, completeness, scan_result = row[:5]
            observed_at, last_scanned_at, discovered_at, saved_suit, saved_status = row[5:]
            timestamp = observed_at or last_scanned_at or finished_at or discovered_at
            if not finished_at:
                if not observed_at:
                    db.execute("UPDATE observations SET observed_at=? WHERE game_id=?", (timestamp, game_id))
                continue
            if saved_status == "complete" and saved_suit:
                if not observed_at:
                    db.execute("UPDATE observations SET observed_at=? WHERE game_id=?", (timestamp, game_id))
                continue
            try:
                cards = json.loads(cards_json)
            except (TypeError, json.JSONDecodeError):
                cards = []
            calculated = None
            if completeness == "CONFIRMED" and len(cards) in (2, 3):
                symbol = calculate_cards_suit(cards)
                calculated = SUIT_SYMBOL_TO_NAME.get(symbol) if symbol else None
            status = "complete" if calculated else "incomplete"
            db.execute("""UPDATE observations SET observed_at=?,calculated_suit=?,
                calculation_status=?,prediction_for_next_round=? WHERE game_id=?""",
                (timestamp, calculated, status, calculated, game_id))

    def register_discovered_games(self, games: list[Game]) -> None:
        """Reserve a permanent slot for every visible game, including UNKNOWN.

        Never replace a previously captured hand. An empty discovery slot is
        not a confirmed hand and cannot generate a cycle-18 prediction.
        It can be filled later by an actual in-game DOM capture.
        """
        now = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(self.path) as db:
            db.executemany("""INSERT OR IGNORE INTO observations (
                game_id,url,round_number,discovered_at,cards_json,completeness,
                reason,list_position,site_status,player_score,banker_score,
                scan_result,last_scanned_at,game_time,observed_at
            ) VALUES (?, ?, ?, ?, '[]', 'PARTIAL', ?, ?, ?, ?, ?, 'DISCOVERED', ?, ?, ?)""",
                [(game.game_id, game.url, game.round_number or None, now,
                  'Раздача обнаружена; ожидаем реальные карты Игрока', game.position,
                  game.status, game.player_score, game.banker_score, now,
                  game.time, now)
                 for game in games if game.game_id and game.url])

    def recoverable_games(self, *, within_minutes: int = 20) -> list[Game]:
        """Recover real URLs of partial hands after they disappear from the list.

        Only timed-out/failed observations are eligible. The active observer
        decides when to attempt an old URL so fresh live games have priority.
        """
        discovery_wait = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
        retry_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("""
                SELECT o.game_id,o.url,o.game_time,o.round_number,o.site_status,o.list_position,
                       o.player_score,o.banker_score
                FROM observations o LEFT JOIN observation_recovery r ON r.game_id=o.game_id
                WHERE o.url!='' AND o.discovered_at<=?
                  AND (r.checked_at IS NULL OR r.checked_at<=?)
                  AND (o.calculation_status!='complete'
                       OR (json_array_length(o.cards_json)=2 AND r.checked_at IS NULL))
                ORDER BY r.checked_at IS NOT NULL,o.discovered_at DESC LIMIT 40
            """, (discovery_wait, retry_cutoff)).fetchall()
        return [Game(row["game_id"], row["url"], row["game_time"] or "",
                     row["round_number"] or "", row["site_status"],
                     row["list_position"], player_score=row["player_score"] or "",
                     banker_score=row["banker_score"] or "")
                for row in rows]

    def mark_recovery_attempt(self, game_id: str) -> None:
        with sqlite3.connect(self.path) as db:
            db.execute("""INSERT INTO observation_recovery VALUES(?,?)
                ON CONFLICT(game_id) DO UPDATE SET checked_at=excluded.checked_at""",
                (game_id, datetime.now(timezone.utc).isoformat()))

    def known_rounds_for_ids(self, game_ids: list[str]) -> dict[str, str]:
        """Recover only identities previously read for the EXACT same game_id.

        Live list hydration can temporarily remove every round label. Never
        guess a number from DOM position, relative offset or the site's ID.
        """
        ids = sorted(set(str(value) for value in game_ids if value))
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        with sqlite3.connect(self.path) as db:
            rows = db.execute(
                f"SELECT game_id, round_number FROM observations "
                f"WHERE game_id IN ({placeholders}) AND round_number IS NOT NULL",
                ids,
            ).fetchall()
        return {str(game_id): str(number) for game_id, number in rows
                if str(number).isdecimal()}

    def update_game_list_metadata(self, games: list[Game]) -> None:
        """Backfill newly visible round numbers without touching observed results."""
        updates = [(game.round_number.strip(), game.game_id)
                   for game in games if game.round_number and game.round_number.strip()]
        if not updates:
            return
        with sqlite3.connect(self.path) as db:
            db.executemany(
                """UPDATE observations SET round_number=? WHERE game_id=?
                   AND (round_number IS NULL OR TRIM(round_number)='')""",
                updates,
            )

    def upsert(
        self,
        game: Game,
        cards: list[dict[str, Any]],
        completeness: str,
        reason: str = "",
        scan_result: str = "CARDS_FOUND",
        finished_confirmed: bool = False,
        final_snapshot_reverified: bool | None = None,
        pending_card_slots: int = 0,
        player_hand_final: bool = False,
        baccarat_outcome: str = "",
    ) -> bool:
        """Insert/update one stable game record; return False for unchanged data."""
        now = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("""SELECT url,round_number,finished_at,cards_json,completeness,reason,
                list_position,site_status,player_score,banker_score,scan_result,game_time,final_snapshot_reverified,
                observed_at,calculated_suit,calculation_status,prediction_for_next_round,prediction_checked,prediction_hit,
                player_hand_final,baccarat_outcome
                FROM observations WHERE game_id=?""", (game.game_id,)).fetchone()
            previous_cards = json.loads(row["cards_json"]) if row else []
            merged_cards = merge_card_snapshots(previous_cards, cards)
            cards_changed = bool(row and merged_cards != previous_cards)
            stored_finished = bool(finished_confirmed or (row and row["finished_at"]))
            stored_hand_final = bool(player_hand_final or (row and row["player_hand_final"]))
            saved_reverified = row["final_snapshot_reverified"] if row else None
            reverified = final_snapshot_reverified if final_snapshot_reverified is not None else saved_reverified
            if merged_cards != previous_cards and row:
                reverified = bool(final_snapshot_reverified)
                stored_hand_final = bool(player_hand_final)
            calculated, calculation_status = calculate_final_result(
                merged_cards,
                finished=stored_finished,
                final_snapshot_reverified=reverified is True or reverified == 1,
                pending_card_slots=pending_card_slots,
                player_hand_final=stored_hand_final,
            )
            if (calculation_status == "complete" and
                    (not row or row["calculation_status"] != "complete" or merged_cards != previous_cards)):
                db.execute("DELETE FROM observation_recovery WHERE game_id=?", (game.game_id,))
            old_calculation_status = row["calculation_status"] if row else None
            old_calculated = row["calculated_suit"] if row else None
            prediction = calculated if calculation_status == "complete" else None
            prediction_checked = row["prediction_checked"] if row else None
            prediction_hit = row["prediction_hit"] if row else None
            cards_json = json.dumps(merged_cards, ensure_ascii=False)
            # Round identity is assigned once per URL/game_id. The live list
            # sometimes briefly displays the next round's number for a row
            # that is already finished; never overwrite a confirmed identity.
            canonical_round = (row["round_number"] if row and row["round_number"]
                               else game.round_number or "")
            values = (game.url, canonical_round, completeness, reason, game.position,
                      game.status, game.player_score, game.banker_score, scan_result,
                      cards_json, game.time, stored_finished, reverified,
                      calculated, calculation_status, prediction, prediction_checked, prediction_hit,
                      stored_hand_final)
            existing_values = ((row["url"], row["round_number"] or "", row["completeness"], row["reason"] or "",
                                row["list_position"], row["site_status"], row["player_score"], row["banker_score"],
                                row["scan_result"], json.dumps(previous_cards, ensure_ascii=False), row["game_time"],
                                bool(row["finished_at"]), saved_reverified, old_calculated, old_calculation_status,
                                row["prediction_for_next_round"], prediction_checked, prediction_hit,
                                bool(row["player_hand_final"])) if row else None)
            needs_unknown = stored_hand_final and (not row or not row["baccarat_outcome"])
            needs_outcome = (baccarat_outcome in ("DRAW", "PLAYER", "BANKER")
                and stored_hand_final and reverified
                and (cards_changed or not row
                     or row["baccarat_outcome"] not in ("DRAW", "PLAYER", "BANKER")))
            if existing_values == values and not needs_outcome and not needs_unknown:
                return False
            finished_at = (row["finished_at"] if row else None) or (now if finished_confirmed else None)
            db.execute("""INSERT INTO observations(
                game_id,url,round_number,discovered_at,finished_at,cards_json,completeness,reason,
                list_position,site_status,player_score,banker_score,scan_result,last_scanned_at,game_time,final_snapshot_reverified,
                observed_at,calculated_suit,calculation_status,prediction_for_next_round,prediction_checked,prediction_hit,
                player_hand_final)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(game_id) DO UPDATE SET
                url=excluded.url,round_number=COALESCE(NULLIF(observations.round_number,''),excluded.round_number),
                finished_at=COALESCE(observations.finished_at,excluded.finished_at),
                cards_json=excluded.cards_json,completeness=excluded.completeness,reason=excluded.reason,
                list_position=excluded.list_position,site_status=excluded.site_status,
                player_score=excluded.player_score,banker_score=excluded.banker_score,
                scan_result=excluded.scan_result,last_scanned_at=excluded.last_scanned_at,
                game_time=COALESCE(NULLIF(excluded.game_time,''),observations.game_time),
                final_snapshot_reverified=COALESCE(excluded.final_snapshot_reverified,observations.final_snapshot_reverified),
                observed_at=excluded.observed_at,calculated_suit=excluded.calculated_suit,
                calculation_status=excluded.calculation_status,prediction_for_next_round=excluded.prediction_for_next_round,
                prediction_checked=COALESCE(excluded.prediction_checked,observations.prediction_checked),
                prediction_hit=COALESCE(excluded.prediction_hit,observations.prediction_hit),
                player_hand_final=excluded.player_hand_final""",
                (game.game_id, game.url, canonical_round or None, now, finished_at,
                 cards_json, completeness, reason,
                 game.position, game.status, game.player_score, game.banker_score, scan_result, now,
                 game.time, None if reverified is None else int(bool(reverified)), now,
                 calculated, calculation_status, prediction, prediction_checked, prediction_hit,
                 int(stored_hand_final)))
            if cards_changed:
                # A corrected Player hand invalidates any earlier Banker
                # comparison until both complete hands are checked again.
                db.execute("""UPDATE observations SET baccarat_outcome='UNKNOWN',
                    banker_cards_json='[]',banker_hand_final=0,outcome_confirmed_at=NULL,
                    banker_final_count=NULL,banker_count_evidence=''
                    WHERE game_id=?""", (game.game_id,))
            if needs_unknown:
                db.execute("""UPDATE observations SET baccarat_outcome='UNKNOWN' WHERE game_id=?
                    AND (baccarat_outcome IS NULL OR baccarat_outcome='')""", (game.game_id,))
            if needs_outcome:
                db.execute("""UPDATE observations SET baccarat_outcome=? WHERE game_id=?
                    AND baccarat_outcome NOT IN ('DRAW','PLAYER','BANKER')""",
                    (baccarat_outcome, game.game_id))
            if merged_cards and (stored_finished or stored_hand_final):
                self._trim_completed_history(db)
            return True

    def confirm_banker_count(self, game_id: str, round_number: str,
                             player_cards: list[dict[str, Any]], initial_ranks: list[str],
                             *, banker_turn_seen: bool = False) -> dict[str, Any] | None:
        """Confirm required hand size without inventing unseen Banker card faces."""
        from .draw_rules import banker_card_count, player_card_count
        if len(initial_ranks) != 2 or player_card_count(player_cards, initial_ranks) != len(player_cards):
            return None
        count = banker_card_count(player_cards, initial_ranks)
        if count not in (2, 3):
            return None
        evidence = "DRAW_RULE+BANKER_TURN" if count == 3 and banker_turn_seen else "DRAW_RULE"
        with sqlite3.connect(self.path, timeout=3) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT round_number,cards_json,player_hand_final,
                final_snapshot_reverified,banker_hand_final,banker_cards_json,banker_final_count
                FROM observations WHERE game_id=?""", (game_id,)).fetchone()
            if (not row or row[0] != round_number or json.loads(row[1]) != player_cards
                    or not row[2] or row[3] != 1):
                return None
            observed = json.loads(row[5] or "[]")
            if len(observed) > count or (row[4] and len(observed) != count):
                return None
            if any(card.get("position") in (1, 2) and
                   card.get("rank") != initial_ranks[card["position"] - 1] for card in observed):
                return None
            if row[6] is not None and row[6] != count:
                return None
            if row[4]:
                evidence = "FULL_HAND"
            db.execute("""UPDATE observations SET banker_final_count=?,banker_count_evidence=?
                WHERE game_id=?""", (count, evidence, game_id))
        return {"banker_final_count": count, "banker_count_evidence": evidence,
                "banker_cards": observed, "banker_hand_final": bool(row[4])}

    def record_banker_snapshot(
        self, game_id: str, round_number: str, player_cards: list[dict[str, Any]],
        banker_cards: list[dict[str, Any]],
    ) -> bool:
        """Store only observed Banker faces; this does not certify a final hand.

        The exact persisted Player hand and game number must match.
        Never replace a confirmed Banker hand with a partial observation.
        """
        if not banker_cards or len(banker_cards) > 3:
            return False
        positions = [card.get("position") for card in banker_cards]
        if (positions != sorted(set(positions)) or any(p not in (1, 2, 3) for p in positions)
                or any(not valid_card_rank(str(card.get("rank", "")))
                       or card.get("suit") not in ("hearts", "diamonds", "clubs", "spades")
                       for card in banker_cards)):
            return False
        with sqlite3.connect(self.path, timeout=3) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT round_number,cards_json,player_hand_final,
                final_snapshot_reverified,banker_hand_final,banker_cards_json
                FROM observations WHERE game_id=?""", (game_id,)).fetchone()
            if (not row or row[0] != round_number or json.loads(row[1]) != player_cards
                    or not row[2] or row[3] != 1 or row[4]):
                return False
            previous = json.loads(row[5] or "[]")
            if len(banker_cards) < len(previous) or banker_cards == previous:
                return False
            db.execute("UPDATE observations SET banker_cards_json=? WHERE game_id=? AND banker_hand_final=0",
                       (json.dumps(banker_cards, ensure_ascii=False), game_id))
            return True

    def confirm_baccarat_outcome(
        self, game_id: str, round_number: str, player_cards: list[dict[str, Any]],
        banker_cards: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Atomically attach a card-derived outcome to one verified physical hand."""
        from .draw_rules import resolved_baccarat_outcome

        resolved = resolved_baccarat_outcome(player_cards, banker_cards)
        if resolved is None:
            return None
        outcome, player_points, banker_points = resolved
        with sqlite3.connect(self.path, timeout=3) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("""SELECT round_number,cards_json,player_hand_final,
                final_snapshot_reverified,baccarat_outcome,banker_cards_json,
                banker_hand_final,player_score,banker_score,outcome_confirmed_at
                FROM observations WHERE game_id=?""", (game_id,)).fetchone()
            if (row is None or row["round_number"] != round_number
                    or not row["player_hand_final"] or row["final_snapshot_reverified"] != 1
                    or json.loads(row["cards_json"]) != player_cards):
                return None
            if (row["baccarat_outcome"] != outcome
                    or json.loads(row["banker_cards_json"] or "[]") != banker_cards
                    or not row["banker_hand_final"]
                    or row["player_score"] != str(player_points)
                    or row["banker_score"] != str(banker_points)
                    or not row["outcome_confirmed_at"]):
                now = datetime.now(timezone.utc).isoformat()
                db.execute("""UPDATE observations SET baccarat_outcome=?,banker_cards_json=?,
                    banker_hand_final=1,banker_final_count=?,banker_count_evidence='FULL_HAND',
                    player_score=?,banker_score=?,
                    outcome_confirmed_at=?,finished_at=COALESCE(finished_at,?)
                    WHERE game_id=?""",
                    (outcome, json.dumps(banker_cards, ensure_ascii=False), len(banker_cards),
                     str(player_points), str(banker_points), now, now, game_id))
        return {"game_id": game_id, "round_number": round_number,
                "baccarat_outcome": outcome, "player_score": player_points,
                "banker_score": banker_points, "banker_cards": banker_cards}

    @staticmethod
    def _record(row: sqlite3.Row) -> dict[str, Any]:
        cards = json.loads(row["cards_json"])
        finished = bool(row["finished_at"])
        return {"game_id": row["game_id"], "url": row["url"], "game_url": row["url"],
                "round_number": row["round_number"], "discovered_at": row["discovered_at"],
                "observed_at": row["observed_at"], "finished_at": row["finished_at"],
                "cards": cards, "player_cards": cards, "cards_count": len(cards),
                "completeness": row["completeness"], "reason": row["reason"],
                "finished_confirmed": finished, "game_status": "finished" if finished else "in_progress",
                "player_hand_final": bool(row["player_hand_final"]),
                "position": row["list_position"], "site_status": row["site_status"],
                "player_score": row["player_score"], "banker_score": row["banker_score"],
                "scan_result": row["scan_result"], "last_scanned_at": row["last_scanned_at"],
                "time": row["game_time"],
                "final_snapshot_reverified": None if row["final_snapshot_reverified"] is None else bool(row["final_snapshot_reverified"]),
                "calculated_suit": row["calculated_suit"], "calculation_status": row["calculation_status"],
                "baccarat_outcome": row["baccarat_outcome"],
                "banker_cards": json.loads(row["banker_cards_json"] or "[]"),
                "banker_hand_final": bool(row["banker_hand_final"]),
                "banker_final_count": (len(json.loads(row["banker_cards_json"] or "[]"))
                                       if row["banker_hand_final"] else row["banker_final_count"]),
                "banker_count_evidence": "FULL_HAND" if row["banker_hand_final"] else row["banker_count_evidence"],
                "outcome_confirmed_at": row["outcome_confirmed_at"],
                "prediction_for_next_round": row["prediction_for_next_round"],
                "outgoing_prediction": row["prediction_for_next_round"],
                "incoming_prediction": None,
                "prediction_checked": None if row["prediction_checked"] is None else bool(row["prediction_checked"]),
                "prediction_hit": None if row["prediction_hit"] is None else bool(row["prediction_hit"])}

    def get(self, game_id: str) -> dict[str, Any] | None:
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("""SELECT game_id,url,round_number,discovered_at,finished_at,cards_json,
                completeness,reason,list_position,site_status,player_score,banker_score,scan_result,last_scanned_at,game_time,final_snapshot_reverified,
                observed_at,calculated_suit,calculation_status,prediction_for_next_round,prediction_checked,prediction_hit,
                player_hand_final,baccarat_outcome,banker_cards_json,banker_hand_final,outcome_confirmed_at,banker_final_count,banker_count_evidence
                FROM observations WHERE game_id=?""", (game_id,)).fetchone()
        if not row:
            return None
        return dict(self._record(row), **self._incoming_predictions([game_id]).get(game_id, {}),
                    **self._outgoing_predictions([game_id]).get(game_id, {}))

    @staticmethod
    def _batched_game_ids(game_ids: list[str], size: int = 400):
        """Avoid SQLite variable limits when retrieving history entries."""
        for start in range(0, len(game_ids), size):
            yield game_ids[start:start + size]

    def _saved_forecasts_for_history(self, game_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Read only actually saved predictions for the exact target game ID.

        Do not reconstruct a prediction from the final cards, the current
        strategy, a round number or an audit backfill. When the forecast was
        created after the hand finished, it is not a historical pre-hand signal.
        """
        if not game_ids:
            return {}
        snapshots: dict[str, dict[str, Any]] = {}
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            tables = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if "cycle18_forecasts" in tables and "cycle18_sessions" in tables:
                for group in self._batched_game_ids(game_ids):
                    placeholders = ",".join("?" for _ in group)
                    saved = db.execute(f"""
                        SELECT f.target_game_id, f.predicted_suit, f.result,
                               f.mode, f.created_at, f.session_id,
                               s.strategy, o.finished_at AS target_finished_at,
                               o.observed_at AS target_observed_at
                        FROM cycle18_forecasts f
                        JOIN cycle18_sessions s ON s.id=f.session_id
                        JOIN observations o ON o.game_id=f.target_game_id
                        WHERE f.target_game_id IN ({placeholders})
                          AND f.mode NOT IN ('MISSED', 'UNLINKED')
                          AND f.predicted_suit IS NOT NULL
                        ORDER BY f.created_at ASC, f.session_id ASC
                    """, group).fetchall()
                    for row in saved:
                        game_id = row["target_game_id"]
                        if game_id in snapshots:
                            continue  # Preserve the first recorded pre-hand forecast.
                        created = row["created_at"]
                        finished = row["target_finished_at"] or row["target_observed_at"]
                        if not created or not finished or created > finished:
                            continue
                        snapshots[game_id] = {
                            "forecast_suit": row["predicted_suit"],
                            "forecast_source": "STRATEGY",
                            "forecast_strategy": row["strategy"],
                            "forecast_result": row["result"],
                            "forecast_mode": row["mode"],
                            "forecast_created_at": created,
                        }
            if "live_attempts" in tables:
                for group in self._batched_game_ids(game_ids):
                    placeholders = ",".join("?" for _ in group)
                    bets = db.execute(f"""
                        SELECT game_id,suit,amount,step,status,result,signal_source
                        FROM live_attempts WHERE game_id IN ({placeholders})
                    """, group).fetchall()
                    for bet in bets:
                        snapshots.setdefault(bet["game_id"], {}).update({
                            "bet_suit": bet["suit"],
                            "bet_amount": bet["amount"],
                            "bet_step": bet["step"],
                            "bet_status": bet["status"],
                            "bet_result": bet["result"],
                            "bet_source": bet["signal_source"],
                        })
        return snapshots

    def history(self, limit: int = 50) -> list[dict[str, Any]]:
        limit = min(self.HISTORY_LIMIT, max(1, int(limit)))
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("""SELECT game_id,url,round_number,discovered_at,finished_at,cards_json,
                completeness,reason,list_position,site_status,player_score,banker_score,scan_result,last_scanned_at,game_time,final_snapshot_reverified,
                observed_at,calculated_suit,calculation_status,prediction_for_next_round,prediction_checked,prediction_hit,
                player_hand_final,baccarat_outcome,banker_cards_json,banker_hand_final,outcome_confirmed_at,banker_final_count,banker_count_evidence
                FROM observations WHERE cards_json<>'[]'
                    AND (player_hand_final=1 OR finished_at IS NOT NULL)
                ORDER BY COALESCE(NULLIF(observed_at,''),last_scanned_at,discovered_at) DESC,discovered_at DESC LIMIT ?""", (limit,)).fetchall()
        ids = [row["game_id"] for row in rows]
        incoming = self._incoming_predictions(ids)
        outgoing = self._outgoing_predictions(ids)
        saved = self._saved_forecasts_for_history(ids)
        history_rows = []
        for row in rows:
            game_id = row["game_id"]
            item = dict(self._record(row), **incoming.get(game_id, {}),
                        **outgoing.get(game_id, {}))
            item.update({
                "forecast_suit": None, "forecast_source": None,
                "forecast_strategy": None, "forecast_result": None,
                "forecast_mode": None, "forecast_created_at": None,
                "bet_suit": None, "bet_amount": None, "bet_step": None,
                "bet_status": None, "bet_result": None, "bet_source": None,
            })
            item.update(saved.get(game_id, {}))
            # Older versions stored a separate N -> N+1 forecast chain.
            # Label that provenance instead of pretending it is the current vote.
            if not item["forecast_suit"] and item.get("incoming_prediction"):
                created = item.get("prediction_created_at")
                finished = item.get("finished_at") or item.get("observed_at")
                if created and finished and created <= finished:
                    item["forecast_suit"] = item["incoming_prediction"]
                    item["forecast_source"] = "LEGACY"
                    item["forecast_result"] = item.get("prediction_result")
                    item["forecast_created_at"] = created
            history_rows.append(item)
        return history_rows

    def finished_game_ids(self) -> set[str]:
        """IDs with a confirmed final Player hand; incomplete finished rows are recoverable."""
        with sqlite3.connect(self.path) as db:
            rows = db.execute(
                """SELECT game_id FROM observations
                WHERE (player_hand_final=1 OR finished_at IS NOT NULL)
                AND final_snapshot_reverified=1 AND calculation_status='complete'
                AND completeness='CONFIRMED' AND cards_json<>'[]' """
            ).fetchall()
        return {row[0] for row in rows}

    def recoverable_game_for_round(self, round_number: str, excluded_ids: set[str] | None = None) -> Game | None:
        """Return a previously discovered, still-unconfirmed game with the requested round number."""
        excluded_ids = excluded_ids or set()
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("""SELECT game_id,url,game_time,round_number,site_status,list_position,
                player_score,banker_score FROM observations
                WHERE round_number=? AND calculation_status!='complete'
                ORDER BY list_position""", (round_number,)).fetchall()
        row = next((item for item in rows if item["game_id"] not in excluded_ids and item["url"]), None)
        if not row:
            return None
        return Game(row["game_id"], row["url"], row["game_time"], row["round_number"],
                    row["site_status"], row["list_position"], player_score=row["player_score"],
                    banker_score=row["banker_score"],
                    round_number_diagnostic="Повторно открыта ранее сохранённая незавершённая игра.")

    def pending_prediction_targets(self) -> set[str]:
        with sqlite3.connect(self.path) as db:
            rows = db.execute("SELECT target_game_id FROM predictions WHERE prediction_result='PENDING'").fetchall()
        return {row[0] for row in rows}

    def refresh_prediction_target(self, target_game_id: str) -> bool:
        """Update actual cards and settle an incoming prediction exactly once."""
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            prediction = db.execute("SELECT * FROM predictions WHERE target_game_id=?", (target_game_id,)).fetchone()
            target = db.execute("""SELECT cards_json,finished_at,final_snapshot_reverified,player_hand_final
                FROM observations WHERE game_id=?""", (target_game_id,)).fetchone()
            if not prediction or not target:
                return False
            cards = json.loads(target["cards_json"])
            current_result = prediction["prediction_result"]
            # A confirmed result is immutable. Linkage uncertainty is terminal too:
            # never turn it into WIN/LOSE just because more rows later appear.
            if current_result in {"WIN", "LOSE"}:
                return False
            cards_json = json.dumps(cards, ensure_ascii=False)
            if current_result in {"SKIPPED", "UNKNOWN"}:
                db.execute("UPDATE predictions SET actual_player_cards=? WHERE source_game_id=?",
                           (cards_json, prediction["source_game_id"]))
                return True
            finished = bool(target["finished_at"])
            hand_final = bool(target["player_hand_final"])
            outcome = evaluate_prediction(
                prediction["predicted_suit"], cards,
                finished_confirmed=finished,
                final_snapshot_reverified=target["final_snapshot_reverified"] is True
                or target["final_snapshot_reverified"] == 1,
                player_hand_final=hand_final,
            )
            reason = prediction["reason"]
            checked_at = prediction["checked_at"]
            if outcome in {"WIN", "LOSE"}:
                reason = ("Прогноз подтверждён: искомая масть присутствует среди финальных карт Игрока."
                          if outcome == "WIN" else
                          "Прогноз проверен по финальным картам Игрока; искомой масти нет.")
                checked_at = datetime.now(timezone.utc).isoformat()
                db.execute("UPDATE observations SET prediction_checked=1,prediction_hit=? WHERE game_id=?",
                           (int(outcome == "WIN"), prediction["source_game_id"]))
            elif outcome == "UNKNOWN" and (finished or hand_final):
                reason = ("Целевая раздача завершена, но достоверных финальных двух или трёх карт Игрока нет; "
                          "результат не считается LOSE.")
                checked_at = datetime.now(timezone.utc).isoformat()
            db.execute("""UPDATE predictions SET actual_player_cards=?,prediction_result=?,reason=?,checked_at=?
                WHERE source_game_id=? AND prediction_result NOT IN ('WIN','LOSE','SKIPPED')""",
                (cards_json, outcome, reason, checked_at, prediction["source_game_id"]))
            return True

    def _incoming_predictions(self, game_ids: list[str] | None = None) -> dict[str, dict[str, Any]]:
        if game_ids is not None and not game_ids:
            return {}
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            if game_ids is None:
                rows = db.execute("SELECT * FROM predictions").fetchall()
            else:
                rows = []
                for group in self._batched_game_ids(game_ids):
                    placeholders = ",".join("?" for _ in group)
                    rows.extend(db.execute(
                        f"SELECT * FROM predictions WHERE target_game_id IN ({placeholders})",
                        group).fetchall())
        return {row["target_game_id"]: {
            "source_game_id": row["source_game_id"],
            "source_round_number": row["source_round_number"],
            "target_game_id": row["target_game_id"],
            "target_round_number": row["target_round_number"],
            "predicted_suit": row["predicted_suit"],
            "incoming_prediction": row["predicted_suit"],
            "prediction_created_at": row["created_at"],
            "actual_player_cards": json.loads(row["actual_player_cards"] or "null"),
            "prediction_result": row["prediction_result"],
            "prediction_reason": row["reason"],
        } for row in rows if row["target_game_id"] is not None}

    def incoming_prediction_for(self, target_game_id: str) -> dict[str, Any]:
        """Expose a linked forecast in the Current Observation panel before cards exist."""
        return self._incoming_predictions([target_game_id]).get(target_game_id, {})

    def _outgoing_predictions(self, game_ids: list[str] | None = None) -> dict[str, dict[str, Any]]:
        if game_ids is not None and not game_ids:
            return {}
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            if game_ids is None:
                rows = db.execute("SELECT * FROM predictions").fetchall()
            else:
                rows = []
                for group in self._batched_game_ids(game_ids):
                    placeholders = ",".join("?" for _ in group)
                    rows.extend(db.execute(
                        f"SELECT * FROM predictions WHERE source_game_id IN ({placeholders})",
                        group).fetchall())
        return {row["source_game_id"]: {
            "outgoing_prediction": row["predicted_suit"],
            "outgoing_target_game_id": row["target_game_id"],
            "outgoing_target_round_number": row["target_round_number"],
            "outgoing_prediction_result": row["prediction_result"],
            "outgoing_prediction_reason": row["reason"],
        } for row in rows}

    def statistics(self) -> dict[str, Any]:
        with sqlite3.connect(self.path) as db:
            rows = db.execute("""SELECT prediction_result,COALESCE(checked_at,created_at)
                FROM predictions ORDER BY COALESCE(checked_at,created_at),created_at""").fetchall()
        wins = sum(result == "WIN" for result, _ in rows)
        losses = sum(result == "LOSE" for result, _ in rows)
        current_win = current_lose = max_lose = losing = 0
        for result, _ in rows:
            if result == "PENDING":
                continue
            if result == "WIN":
                current_win += 1
                current_lose = 0
                losing = 0
            elif result == "LOSE":
                current_lose += 1
                current_win = 0
                losing += 1
                max_lose = max(max_lose, losing)
            else:
                current_win = current_lose = losing = 0
        checked = wins + losses
        return {
            "checked_count": checked,
            "wins": wins,
            "losses": losses,
            "win_rate": round(wins * 100 / checked, 2) if checked else None,
            "current_win_streak": current_win,
            "current_lose_streak": current_lose,
            "max_lose_streak": max_lose,
        }


def merge_card_snapshots(previous: list[dict[str, Any]], current: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep known positions through transient DOM gaps and append newly revealed cards."""
    if not current:
        return previous
    by_position: dict[int, dict[str, Any]] = {}
    for index, card in enumerate(previous, start=1):
        by_position[int(card.get("position", index))] = card
    for index, card in enumerate(current, start=1):
        by_position[int(card.get("position", index))] = card
    return [by_position[position] for position in sorted(by_position)]

