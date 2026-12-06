import asyncio
import json
import logging
import sqlite3
import re
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import urlparse

from playwright.async_api import BrowserContext, Page, Playwright, TimeoutError as PlaywrightTimeoutError, async_playwright

from .draw_rules import banker_card_count, player_card_count, resolved_baccarat_outcome
from .cycle18 import moment
from .config import settings
from .live_bets import LiveBets, settle_test_hand
from .strategy_eight import STRATEGY_EIGHT
from .cycle18 import STRATEGY_SECOND_CARD, STRATEGY_MARKERS
from .marker_demo import marker_predeal
from .live_executor import PlacementError
from .live_coupon_test import place_regular_coupon
from .live_market_probe import INIT_SCRIPT
from .auth_state import authorization_allows_observation, classify_auth_probe
from .observation import (
    Game,
    ObservationStore,
    choose_next_game,
    choose_observation_game,
    classify_game_status,
    classify_game,
    infer_upcoming_games,
    list_timer_seconds,
    is_finished_status,
    is_same_upcoming_game,
    classify_player_scan,
    evaluate_prediction,
    merge_card_snapshots,
    parse_game_list_html,
)

log = logging.getLogger(__name__)

# Old N-1 browser-to-browser prediction links are retired in the live bot.
# All user-visible results now come from Cycle18Engine; historical legacy
# records remain readable for migrations and old test fixtures.
LEGACY_NEXT_GAME_MODE = False


def forecast_precedes_attempt(forecast_created: str, attempt_created: str) -> bool:
    """Old SQLite attempts have second precision; new ones have microseconds."""
    forecast_at, attempt_at = moment(forecast_created), moment(attempt_created)
    if forecast_at is None or attempt_at is None:
        return False
    end = (attempt_at + timedelta(seconds=1) if "T" not in attempt_created
           else attempt_at)
    return forecast_at <= end


def verified_second_card_settlement(db_path, attempt: dict, observed: dict | None) -> str | None:
    """Validate an ACCEPTED N-1 LIVE wager against saved Player cards only.

    Avoid the full-history forecast refresh on the narrow handoff path.
    Never derive a bet result from Banker cards, guessed cards or a
    post-result forecast. An unknown status remains unresolved.
    """
    if (not observed or attempt.get("status") != "ACCEPTED"
            or attempt.get("signal_source") != "STRATEGY"
            or attempt.get("strategy") != STRATEGY_SECOND_CARD
            or not attempt.get("strategy_session_id")
            or attempt.get("single_test_run_id")
            or observed.get("game_id") != attempt.get("game_id")
            or str(observed.get("round_number")) != str(attempt.get("round_number"))):
        return None
    with sqlite3.connect(db_path, timeout=3) as db:
        db.row_factory = sqlite3.Row
        forecasts = db.execute("""SELECT predicted_suit, created_at, mode, target_round_number
            FROM cycle18_forecasts
            WHERE session_id=? AND target_game_id=?""",
            (attempt["strategy_session_id"], attempt["game_id"])).fetchall()
    if len(forecasts) != 1:
        return None
    forecast = forecasts[0]
    if (forecast["mode"] != "LIVE"
            or str(forecast["target_round_number"]) != str(attempt["round_number"])
            or forecast["predicted_suit"] != attempt["suit"]
            or not forecast_precedes_attempt(forecast["created_at"], attempt["created_at"])):
        return None
    result = evaluate_prediction(
        forecast["predicted_suit"], observed.get("cards") or [],
        finished_confirmed=bool(observed.get("finished_confirmed")),
        player_hand_final=bool(observed.get("player_hand_final")),
        final_snapshot_reverified=bool(observed.get("final_snapshot_reverified")),
    )
    return result if result in ("WIN", "LOSE") else None


def prefetched_round_urls(games: list[Game]) -> dict[int, Game]:
    """Cache only unambiguous, already discovered real round URLs.

    Do not guess URL paths or round IDs, and do not use a cached hand
    if two list entries claim the same physical round number.
    """
    result: dict[int, Game] = {}
    duplicates: set[int] = set()
    for game in games:
        value = str(game.round_number or "")
        if not value.isdecimal():
            continue
        round_no = int(value)
        if not (1 <= round_no <= 1440) or not game.url or not game.game_id:
            continue
        if round_no in result:
            duplicates.add(round_no)
        else:
            result[round_no] = game
    for round_no in duplicates:
        result.pop(round_no, None)
    return result


def pop_prefetched_successor(
    candidates: dict[int, Game], last_round: int | None,
    unavailable_ids: set[str],
) -> Game | None:
    """Only the verified next physical round N+1 may bypass list navigation."""
    if last_round is None or not (1 <= last_round <= 1440):
        return None
    next_no = last_round % 1440 + 1
    game = candidates.pop(next_no, None)
    if (game is None or game.game_id in unavailable_ids
            or game.round_number != str(next_no)
            or not game.url or not game.game_id
            or classify_game(game) != "UPCOMING"):
        return None
    return game


def scan_timeout_budget(game: Game, base_seconds: float) -> float:
    """Keep the observation window open through prestart and card settlement.

    Examples from the real log: a 00:28 prestart countdown can yield Player
    cards 31 seconds after opening. A global 45-second deadline is too short.
    """
    if game.finished or is_finished_status(game.status) or is_finished_status(game.status_text):
        return float(base_seconds)
    delay = list_timer_seconds(game.time)
    if delay is not None:
        # The site countdown is to START, not to the result. Leave time
        # for the following cards, possible third card and end banner.
        return max(float(base_seconds), float(min(delay + 55, 150)))
    # During site hydration the same future game often loses its list timer
    # completely. The old fallback to 45 seconds closed a hand while its
    # real clock still showed 00:04 (production log #468, 2026-10-22).
    # Keep explicit small timeouts in isolated tests and old finished games.
    if not (game.finished or is_finished_status(game.status)
            or is_finished_status(game.status_text)) and base_seconds >= 30:
        return max(float(base_seconds), 105.0)
    return float(base_seconds)


def final_card_wait_budget(
    baseline_seconds: float,
    *,
    first_card_elapsed: float | None = None,
    result_elapsed: float | None = None,
    expired_without_player: bool = False,
) -> float:
    """Deadline relative to opening, never shortened by a Baccarat result.

    A result banner means that the *cards should be captured next*, not that
    the observer may leave an empty Player hand after three seconds. In the
    real run #485 was abandoned at 18.5 seconds with no Player cards, whereas
    nearby hands exposed their cards around 60 seconds after opening.
    """
    maximum = float(baseline_seconds)
    if first_card_elapsed is not None:
        maximum = max(maximum, first_card_elapsed + 45.0)
    if result_elapsed is not None:
        maximum = max(maximum, result_elapsed + 30.0)
    # The site can replace an old event with an unrecoverable generic
    # "Событие завершено" screen. No actual Baccarat/Player DOM exists there.
    if expired_without_player and result_elapsed is None and first_card_elapsed is None:
        maximum = min(maximum, 2.5)
    return maximum


def parse_round_timer(value: str | None) -> int | None:
    """Read a valid, visible MM:SS timer without treating other statuses as time."""
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", str(value or "").strip())
    if not match or int(match.group(2)) >= 60:
        return None
    return int(match.group(1)) * 60 + int(match.group(2))



GAME_LIST_SNAPSHOT_SCRIPT = r"""() => {
  const selector = '.dashboard-game-block__link[href]';
  const links = [...document.querySelectorAll(selector)];
  const matchesGame = url => /\/baccarat\/|baccara/i.test(url.pathname);
  const result = [];
  for (const link of links) {
    let url;
    try { url = new URL(link.href, document.baseURI); } catch { continue; }
    if (!matchesGame(url)) continue;

    // Climb to the nearest shared ancestor containing exactly this game link
    // and its info. The visual block itself is not always the list-row root.
    const ancestors = [];
    for (let node = link.parentElement; node && node !== document.body; node = node.parentElement) {
      const rowLinks = [...node.querySelectorAll(selector)];
      if (rowLinks.length === 1 && rowLinks[0] === link) ancestors.push(node);
    }
    const hasInfo = node => node.querySelector(
      '.dashboard-game-info__additional-info, .dashboard-game-info__time, .dashboard-game-info__period'
    );
    const row = ancestors.find(node => hasInfo(node))
      || ancestors.find(node => node.matches('li.dashboard-game'))
      || ancestors.find(node => node.matches('.dashboard-game-block.dashboard-game__block'))
      || ancestors[0]
      || link.parentElement;
    const text = node => (node?.textContent || '').replace(/\s+/g, ' ').trim();
    const additionalNodes = [...(row?.querySelectorAll('.dashboard-game-info__additional-info') || [])];
    const additional = additionalNodes.map(text).find(value => /^\d+$/.test(value)) || '';
    const timer = text(row?.querySelector('.dashboard-game-info__time'));
    const statusCandidates = [
      ...[...(row?.querySelectorAll('.dashboard-game-info__period, [class*="status"], [data-test*="status"]') || [])]
        .map(text),
    ];
    const statusText = statusCandidates.find(value =>
      /заверш|оконч|ид[её]т|в игре|live|проводится|ожида|предстоит|ставки до начала/i.test(value)
    ) || '';
    const probeNodes = [...(row?.querySelectorAll(
      '[class*="info"], [class*="time"], [class*="period"], [class*="round"], [data-test*="game"]'
    ) || [])].slice(0, 14);
    const numericNodes = [...(row?.querySelectorAll('*') || [])].filter(node => {
      const value = text(node);
      return /^\d{1,4}$/.test(value) && node.children.length === 0;
    }).slice(0, 8);
    const diagnosticFragment = JSON.stringify({
      numeric_candidates: numericNodes.map(node => ({
        tag: node.tagName.toLowerCase(), class: typeof node.className === 'string' ? node.className : '',
        data_test: node.getAttribute('data-test') || '', text: text(node),
        html: (node.outerHTML || '').slice(0, 250),
      })),
      row_text: (row?.innerText || text(row)).slice(0, 900),
      candidates: probeNodes.map(node => ({
        tag: node.tagName.toLowerCase(), class: typeof node.className === 'string' ? node.className : '',
        data_test: node.getAttribute('data-test') || '', text: text(node).slice(0, 80),
        html: (node.outerHTML || '').slice(0, 240),
      })),
      row_head: (row?.outerHTML || '').slice(0, 400),
    }).slice(0, 3500);
    const id = url.pathname.match(/\/(\d+)(?:-[^/]+)?\/?$/)?.[1] || '';
    const position = result.length;
    result.push({
      href: link.getAttribute('href') || link.href,
      absolute_url: url.href,
      game_id: id,
      round_number: additional || null,
      timer: timer || null,
      status_text: statusText,
      dom_position: position,
      selector_counts: {
        row_tag: row?.tagName?.toLowerCase() || '',
        row_class: typeof row?.className === 'string' ? row.className : '',
        game_links: row?.querySelectorAll(selector).length || 0,
        additional_info: additionalNodes.length,
        game_time: row?.querySelectorAll('.dashboard-game-info__time').length || 0,
        game_period: row?.querySelectorAll('.dashboard-game-info__period').length || 0,
      },
      row_html: diagnosticFragment,
    });
  }
  return result;
}"""


GAME_LIST_BLOCK_SNAPSHOT_SCRIPT = r"""() => {
  const blockSelector = '.dashboard-game-block.dashboard-game__block';
  const linkSelector = '.dashboard-game-block__link[href]';
  const text = node => (node?.textContent || '').replace(/\s+/g, ' ').trim();
  const matchingBlocks = [...document.querySelectorAll(blockSelector)];
  // Older list builds omit the wrapper classes but still have one game per
  // .dashboard-game list item. Keep that layout readable without mixing rows.
  const blocks = matchingBlocks.length ? matchingBlocks : [...document.querySelectorAll('li.dashboard-game')];
  const result = [];

  for (const [blockIndex, block] of blocks.entries()) {
    const exactBlock = block.matches(blockSelector);
    // A node belongs to the closest matching game block, preventing nested
    // blocks from borrowing a neighboring game's link or round number.
    const owned = selector => [...block.querySelectorAll(selector)]
      .filter(node => exactBlock ? node.closest(blockSelector) === block : !node.closest(blockSelector));
    const links = owned(linkSelector);
    if (links.length !== 1) continue;
    const link = links[0];
    const href = link.getAttribute('href') || '';
    const idMatch = href.match(/\/(\d+)-player-banker(?:[/?#]|$)/i);
    if (!idMatch) continue;

    let absoluteUrl;
    try { absoluteUrl = new URL(href, document.baseURI).href; } catch { continue; }
    if (!/\/baccarat\/|baccara/i.test(absoluteUrl)) continue;

    const roundNode = owned('.dashboard-game-info__additional-info')[0] || null;
    const roundText = text(roundNode);
    const timerNode = owned('.dashboard-game-info__time')[0] || null;
    const timer = text(timerNode);
    const periodNode = owned('.dashboard-game-info__period')[0] || null;
    const stateTextPattern = /(?:\b(?:finished|ended|live|in progress|started|countdown|pre[\s_-]?match|before[\s_-]?start|not[\s_-]?started)\b|игра\s+(?:завершена|окончена)|завершена|окончена|в игре|ид[её]т|начал[ао]сь|ожидает\s+начала|до\s+начала|предстоит|обратн\w*\s+отсч[её]т)/i;
    const statusCandidates = [
      text(periodNode),
      ...owned('[class*="status"], [data-test*="status"]').map(text),
      ...owned('*').filter(node => !node.children.length && stateTextPattern.test(text(node))).map(text),
    ].filter((value, index, values) => value && !/^\d+$/.test(value) && values.indexOf(value) === index);
    const statusText = statusCandidates[0] || '';
    const rowStateNodes = [
      block,
      ...owned('[class], [data-state], [data-status], [aria-label], [title]').slice(0, 60),
    ];
    const statusEvidence = rowStateNodes.flatMap(node => [
      typeof node.className === 'string' ? node.className : '',
      ...['data-state', 'data-status', 'aria-label', 'title']
        .map(name => node.getAttribute(name) || ''),
    ]).filter(Boolean).join(' ').slice(0, 1500);
    const stateNodes = [];
    for (let node = timerNode; node; node = node.parentElement) {
      stateNodes.push(node);
      if (node === block || stateNodes.length >= 8) break;
    }
    const timerEvidence = stateNodes.flatMap(node => node ? [
      typeof node.className === 'string' ? node.className : '',
      ...['aria-label', 'title', 'data-state', 'data-status', 'data-test']
        .map(name => node.getAttribute(name) || ''),
    ] : []).filter(Boolean).join(' ').slice(0, 500);
    const stateEvidence = `${statusCandidates.join(' ')} ${timerEvidence}`.toLowerCase();
    const combinedStateEvidence = [stateEvidence, statusEvidence].join(' ').toLowerCase();
    const isCountdownToStart = Boolean(timerNode && timer.trim())
      && /countdown|pre[\s_-]?match|before[\s_-]?start|not[\s_-]?started|ожидает\s+начала|до\s+начала|предстоит|обратн\w*\s+отсч[её]т/i.test(combinedStateEvidence);
    const finished = /(?:игра\s+)?(?:завершена|окончена)|\b(?:finished|ended)\b/i.test(combinedStateEvidence)
      && !/\bне\s+(?:завершена|окончена)|\bnot[\s_-]+(?:finished|ended)\b/i.test(combinedStateEvidence);
    const started = /\b(?:live|in progress|started)\b|в игре|ид[её]т|начал[ао]сь/i.test(combinedStateEvidence)
      && !/\bnot[\s_-]+started\b|не\s+(?:начал[ао]сь|в игре)/i.test(combinedStateEvidence);
    const teamNames = owned('.ui-game-scores__item--total ~ .ui-team-score-name, .ui-team-score-name')
      .map(text).map(value => value.toLocaleLowerCase());
    const totalScores = owned('.ui-game-scores__item--total .ui-game-scores__num').map(text);
    // Some Baccarat skins render the two scores without a --total wrapper.
    // Use this scoped fallback only when there are exactly two score nodes.
    const visibleScores = owned('.ui-game-scores__num').map(text);
    const scores = totalScores.length === 2 ? totalScores
      : visibleScores.length === 2 ? visibleScores : totalScores;
    const playerIndex = teamNames.findIndex(value => /^(?:игрок|player)$/.test(value));
    const bankerIndex = teamNames.findIndex(value => /^(?:банкир|banker)$/.test(value));
    const playerScore = scores.length === teamNames.length && playerIndex >= 0 ? scores[playerIndex] : null;
    const bankerScore = scores.length === teamNames.length && bankerIndex >= 0 ? scores[bankerIndex] : null;

    result.push({
      href,
      absolute_url: absoluteUrl,
      game_id: idMatch[1],
      round_number: /^\d+$/.test(roundText) ? Number(roundText) : null,
      timer: timer || null,
      status_text: statusText,
      period_text: text(periodNode),
      timer_evidence: timerEvidence,
      status_evidence: statusEvidence,
      finished,
      started,
      is_countdown_to_start: isCountdownToStart,
      player_score: /^\d+$/.test(playerScore || '') ? Number(playerScore) : null,
      banker_score: /^\d+$/.test(bankerScore || '') ? Number(bankerScore) : null,
      position: blockIndex + 1,
      dom_position: blockIndex + 1,
      selector_counts: {
        row_tag: block.tagName.toLowerCase(),
        row_class: typeof block.className === 'string' ? block.className : '',
        game_links: links.length,
        additional_info: owned('.dashboard-game-info__additional-info').length,
        game_time: owned('.dashboard-game-info__time').length,
        game_period: owned('.dashboard-game-info__period').length,
        score_nodes: scores.length,
        team_names: teamNames.length,
      },
      row_html: (block.outerHTML || '').slice(0, 3500),
    });
  }
  return result;
}"""


def live_test_prestart_evidence(game: Game, diagnostics: dict[str, Any],
                                actual_url: str) -> tuple[bool, str]:
    """Verify UNKNOWN tournament-list status from the actual Baccarat page.

    The same conservative pre-deal evidence is required for a manual test
    or the selected N-1 second-card strategy. UNKNOWN alone never authorizes
    a coupon, changes the game's classification or creates a forecast.
    """
    expected_path = urlparse(game.url).path.rstrip("/")
    actual_path = urlparse(actual_url).path.rstrip("/")
    expected = urlparse(game.url)
    actual = urlparse(actual_url)
    if (not expected_path or expected_path != actual_path
            or expected.scheme != actual.scheme or expected.netloc != actual.netloc):
        return False, "Открытая страница не соответствует выбранному URL"
    status = classify_game(game)
    if status in ("STARTED", "FINISHED"):
        return False, f"Игра уже {status}; тестовая ставка запрещена"
    if status != "UNKNOWN":
        return False, f"Неподходящее состояние списка: {status}"
    list_zero = (str(game.player_score).strip() == "0"
                 and str(game.banker_score).strip() == "0")
    # On some skins the tournament row omits the score together with the
    # state. Reverify both zeroes on the actual, matching game page instead.
    page_zero = (str(diagnostics.get("player_score_text") or "").strip() == "0"
                 and str(diagnostics.get("banker_score_text") or "").strip() == "0")
    if not list_zero and not page_zero:
        return False, "Нет подтверждённого счёта 0:0 ни в списке, ни на странице"
    if diagnostics.get("finished") or diagnostics.get("expired_screen"):
        return False, "Игра уже завершена или недоступна"
    if diagnostics.get("cards") or diagnostics.get("banker_cards"):
        return False, "Уже открыты реальные карты; окно ставки закрыто"
    counts = diagnostics.get("counts") or {}
    if int(counts.get("player_fields") or 0) < 1 or int(counts.get("player_cards_containers") or 0) < 1:
        return False, "Игровой компонент ещё не загрузился"
    if int(counts.get("player_card_boxes") or 0) < 2:
        return False, "Карточные позиции Игрока ещё не появились"
    timer_text = str(diagnostics.get("round_timer_text") or "")
    visible_seconds = parse_round_timer(timer_text)
    # The visible clock is more up-to-date than a cached list timer.
    if visible_seconds is None:
        return False, "Таймер на странице не прочитан"
    if not 3 <= visible_seconds <= 60:
        return False, f"Время на странице {timer_text}: нет безопасного окна до раздачи"
    return True, f"0:0, пустые карты, часы {timer_text}, URL и игровой компонент совпадают"


def cached_successor_prestart_evidence(
    game: Game, diagnostics: dict[str, Any], actual_url: str,
) -> tuple[bool, str]:
    """Verify an expired LIST countdown on the actual NEXT game's DOM.

    A stale cached timer is valid for locating N+1, never proof of its
    betting window. Do not accept an already started/finished game, visible
    Player cards, missing components, or an unverified on-page countdown.
    """
    if classify_game(game) != "UPCOMING":
        return False, "Нет подтверждённого UPCOMING-состояния в списке"
    if not (game.is_countdown_to_start or game.upcoming_by_sequence):
        return False, "Нет подтверждения будущей раздачи из списка или последовательности"
    if str(game.player_score).strip() != "0" or str(game.banker_score).strip() != "0":
        return False, "Последний счёт списка не 0:0"
    # Same identity and fresh live-page evidence required even for a
    # correctly numbered, prefetched URL. The old timer is NOT reused.
    if urlparse(actual_url).netloc != urlparse(game.url).netloc:
        return False, "Домен страницы изменился"
    if urlparse(actual_url).path.rstrip("/") != urlparse(game.url).path.rstrip("/"):
        return False, "Открыта другая раздача"
    if diagnostics.get("finished") or diagnostics.get("expired_screen"):
        return False, "Раздача завершилась или недоступна"
    if diagnostics.get("cards") or diagnostics.get("banker_cards"):
        return False, "Карты уже открыты, LIVE-вход слишком поздний"
    counts = diagnostics.get("counts") or {}
    if (int(counts.get("player_fields") or 0) < 1
            or int(counts.get("player_cards_containers") or 0) < 1
            or int(counts.get("player_card_boxes") or 0) < 2):
        return False, "Игровой компонент ещё не готов"
    clock = str(diagnostics.get("round_timer_text") or "")
    seconds = parse_round_timer(clock)
    if seconds is None or not 3 <= seconds <= 60:
        return False, f"Нет подтверждённого окна ставки на странице: {clock or 'без таймера'}"
    return True, f"Проверена актуальная страница: 0:0, пустые карты, {clock}"


async def keep_single_browser_page(context: BrowserContext, preferred_url: str) -> Page:
    """Reuse one persisted tab, closing surplus tabs restored by Chromium.

    The observer and LIVE coupon must share the same Page. Historical
    snapshots remain in SQLite; background recovery must not open a new tab.
    """
    pages = [page for page in context.pages if not page.is_closed()]
    preferred_path = urlparse(preferred_url).path.rstrip("/")
    main = next(
        (page for page in pages
         if preferred_path and urlparse(page.url).path.rstrip("/") == preferred_path),
        pages[0] if pages else None,
    )
    if main is None:
        main = await context.new_page()
    for extra in pages:
        if extra is not main:
            await extra.close()
    return main


class BrowserService:
    """Owns one visible, persistent Playwright Chromium context."""

    def __init__(self) -> None:
        self.playwright: Playwright | None = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self.status = "STOPPED"
        self.authorization = "UNKNOWN"
        self.diagnostic = "Браузер ещё не запущен."
        self.events: deque[dict[str, str]] = deque(maxlen=100)
        self.lock = asyncio.Lock()
        self.page_lock = asyncio.Lock()
        self.monitor_task: asyncio.Task[None] | None = None
        self.observation_task: asyncio.Task[None] | None = None
        self._outcome_watchers: dict[str, tuple[Page, asyncio.Task[None]]] = {}
        self._opening_primary_page = False
        self._outcome_conflicts: set[str] = set()
        self.observation_status = "STOPPED"
        self.current_observation: dict[str, Any] | None = None
        self.observation_diagnostic = "Наблюдение ещё не запускалось."
        self.observation_phase = "список игр"
        self.game_diagnostics: list[dict[str, str]] = []
        self._last_no_game_signature: tuple[Any, ...] | None = None
        self._active_chain_source_id: str | None = None
        self._queued_games: list[Game] = []
        self._lifecycle_states: dict[str, str] = {}
        self.state_version = 0
        self.state_epoch = uuid.uuid4().hex
        self.store = ObservationStore(settings.observation_db)
        self.live_bets = LiveBets(settings.observation_db)
        self.cycle_engine = None  # Assigned by the API after construction.

    def _second_card_observation_active(self) -> bool:
        """Only the active N-1 session gets the Player-only fast path."""
        engine = getattr(self, "cycle_engine", None)
        if engine is None or not callable(getattr(engine, "get_strategy", None)):
            return False
        return engine.get_strategy().get("active") == STRATEGY_SECOND_CARD

    async def _reconcile_second_card_accepted(self) -> None:
        """Settle old accepted N-1 attempts from verified saved Player hands.

        The previous finalization path settles only the round currently open
        in the scanner. After restarts or interrupted observations, an old
        ACCEPTED with no result can otherwise block every later LIVE round.
        This method cannot create a wager and never presumes an unknown LOSE.
        """
        ledger = getattr(self, "live_bets", None)
        store = getattr(self, "store", None)
        if ledger is None or store is None:
            return
        accepted = await asyncio.to_thread(ledger.pending_accepted)
        if not accepted:
            self._last_live_blocker_notice = None
            return

        for attempt in accepted:
            if attempt.get("strategy") != STRATEGY_SECOND_CARD:
                continue
            game_id = attempt["game_id"]
            observed = await asyncio.to_thread(store.get, game_id)
            result = await asyncio.to_thread(
                verified_second_card_settlement, store.path, attempt, observed)
            if result in ("WIN", "LOSE"):
                plan = await asyncio.to_thread(self.live_plan_store.load)
                if await asyncio.to_thread(ledger.settle, game_id, result, len(plan.row)):
                    self.event("INFO", f"LIVE_BACKLOG_SETTLED Раздача №{attempt['round_number']}, "
                               f"ID {game_id}: ранее принятая ставка {result}; "
                               "результат сверен по сохранённым окончательным картам Игрока; "
                               "LIVE-блокировка пересчитана.")
                    self._last_live_blocker_notice = None
                continue
            notice = (game_id, attempt.get("status"), attempt.get("strategy_session_id"))
            if getattr(self, "_last_live_blocker_notice", None) != notice:
                self._last_live_blocker_notice = notice
                self.event("WARNING", f"LIVE_BACKLOG_UNVERIFIED Раздача №{attempt['round_number']}, "
                           f"ID {game_id}: ставка принята ранее, но финальный результат "
                           "не удаётся подтвердить по сохранённым картам и исходному "
                           "прогнозу. Деньги повторно не отправляем. "
                           "Нужна сверка истории ставок и данных раздачи.")

    async def _live_before_cards(self, game: Game) -> None:
        settlement = getattr(self, "_pending_live_settlement", None)
        if settlement is not None:
            self._pending_live_settlement = None
            await settlement
        if not hasattr(self, "live_bets") or getattr(self, "cycle_engine", None) is None:
            return
        config = self.live_bets.snapshot()
        reconcile = getattr(self, "_reconcile_second_card_accepted", None)
        if (config["mode"] == "LIVE" and getattr(self, "store", None) is not None
                and callable(reconcile)):
            await reconcile()
            config = self.live_bets.snapshot()
        if config["mode"] != "LIVE":
            if config.get("warmup_test"):
                self.event("WARNING", "Тест первой раздачи включён, но режим ДЕМО. "
                           "Для проверки купона выберите LIVE.")
            return
        if not game.round_number.isdecimal():
            self.event("WARNING", f"LIVE пропуск игры {game.game_id}: номер раздачи не подтверждён.")
            return

        first_round_test = bool(config.get("warmup_test"))
        strategy_config = (self.cycle_engine.get_strategy()
                           if callable(getattr(self.cycle_engine, "get_strategy", None)) else {})
        selected_strategy = strategy_config.get("selected")
        if selected_strategy == STRATEGY_MARKERS:
            self.event("WARNING", "Стратегия по маркерам доступна только для виртуального теста; LIVE не вызывается.")
            return
        if first_round_test and int(strategy_config.get("entry_losses") or 0) > 0:
            self.event("WARNING", "Тест первой раздачи отключите перед LIVE: "
                       "он обходит обязательное ожидание виртуальных LOSE.")
            return
        eight_gate = None
        eight_session = None
        state = classify_game(game)
        if state != "UPCOMING":
            second_card_session = (
                not first_round_test and selected_strategy == STRATEGY_SECOND_CARD
                and strategy_config.get("active") == STRATEGY_SECOND_CARD
            )
            verify_unknown = state == "UNKNOWN" and (first_round_test or second_card_session)
            if not verify_unknown:
                self.event("WARNING", f"LIVE №{game.round_number}: вход в купон отменён: "
                           f"статус списка {state}; тест={first_round_test}; "
                           f"стратегия={selected_strategy}.")
                return
            # The list can be UNKNOWN while the exact game page is still
            # pre-deal. The *actual* DOM must prove the window is open.
            # Forecast, loss threshold and amount are checked independently
            # below; this exception alone never sends a wager.
            last_reason = "Игровой компонент пока недоступен"
            allowed = False
            for _ in range(12):
                async with self.page_lock:
                    active_url = self.page.url if self.page else ""
                    denied = await self.page.evaluate("""() =>
                        /доступ\\s+запрещ[её]н|access\\s+denied/i.test(
                            (document.body?.innerText || '').slice(0,3000))""")
                    if denied:
                        last_reason = "Букмекер показывает «Доступ запрещён»"
                        break
                    diagnostics = await self._inspect_game_dom(
                        settings.player_name_text, settings.banker_name_text)
                allowed, last_reason = live_test_prestart_evidence(game, diagnostics, active_url)
                if allowed:
                    self.event("INFO", f"LIVE_PRESTART_VERIFIED Раздача №{game.round_number}, "
                               f"ID {game.game_id}: статус списка UNKNOWN, "
                               f"{'тестовый' if first_round_test else 'стратегия N−1'} "
                               f"вход разрешён по актуальному DOM: {last_reason}.")
                    break
                if ("Уже открыты" in last_reason or "завершена" in last_reason
                        or "0:0" in last_reason or "не соответствует" in last_reason):
                    break
                await asyncio.sleep(0.2)
            else:
                allowed = False
            if not allowed:
                self.event("WARNING", f"LIVE_PRESTART_UNVERIFIED Раздача №{game.round_number}, "
                           f"ID {game.game_id}: купон не открываем. "
                           f"Статус списка UNKNOWN; {last_reason}.")
                return
        if first_round_test:
            # Manual-suit execution check: intentionally does NOT ask for a
            # prediction and MUST NOT create a cycle18 forecast.
            suit = config["test_suit"]
            signal_source = "MANUAL_TEST"
            self.event("INFO", f"ТЕСТ LIVE №{game.round_number}: "
                       f"выбрана вручную масть {suit}; ожидание подготовки 20/40 рук отключено.")
        else:
            forecast_started = asyncio.get_running_loop().time()
            cycle = await asyncio.to_thread(self.cycle_engine.refresh, self.current_observation)
            forecast = next((p for p in cycle["live_preview"]
                             if p["phase"] == "CURRENT" and p["available"]
                             and p["target_round_number"] == int(game.round_number)), None)
            if not cycle["ready"] or forecast is None:
                missing = next((p for p in cycle.get("live_preview", [])
                                if p["phase"] == "CURRENT"
                                and p["target_round_number"] == int(game.round_number)), None)
                absent = missing.get("missing_sources", []) if missing else []
                if not cycle["ready"]:
                    reason = (f"подготовлено {cycle.get('warmup_count', 'неизвестно')}/"
                              f"{cycle.get('warmup_required', 'неизвестно')} рук")
                elif missing and missing.get("entry_paused"):
                    gate = cycle.get("entry_gate") or {}
                    reason = (f"Порог LIVE: {missing.get('reason')}; "
                              f"виртуальных LOSE {gate.get('virtual_losses', 0)}/"
                              f"{gate.get('required_losses', 0)}.")
                elif missing and missing.get("filter_paused"):
                    reason = missing.get("reason") or "Фильтр активен: текущая раздача пропускается."
                    self.event("INFO", f"FILTER_DRAW_DIAMOND_12 Раздача №{game.round_number}: {reason}.")
                elif absent:
                    reason = "; ".join(
                        f"источник N−{item['offset']} = №{item['round_number']} "
                        f"{item['reason']}" for item in absent)
                elif missing and missing.get("skip_reason"):
                    # Frequency-filter skips are deliberate, not absent links.
                    reason = missing["skip_reason"]
                else:
                    reason = "прогноз не связан с текущей раздачей"
                self.event("INFO", f"PREDICTION_SOURCE_CHECK Раздача №{game.round_number}, "
                           f"ID {game.game_id}: {reason}.")
                self.event("WARNING", f"Раздача №{game.round_number}, ID {game.game_id}: "
                           f"прогноз пропущен — {reason}.")
                return
            recorded = cycle.get("current") or {}
            if not (recorded.get("target_game_id") == game.game_id
                    and recorded.get("target_round_number") == int(game.round_number)
                    and recorded.get("predicted_suit") == forecast["predicted_suit"]
                    and recorded.get("result") == "PENDING"
                    and recorded.get("mode") == "LIVE"):
                self.event("WARNING", f"Раздача №{game.round_number}, ID {game.game_id}: "
                           "предварительная масть есть, но сохранённый LIVE-прогноз "
                           "не привязан к этой игре; купон не открываем.")
                return
            suit = forecast["predicted_suit"]
            signal_source = "STRATEGY"
            if cycle.get("strategy") in (STRATEGY_SECOND_CARD, STRATEGY_EIGHT):
                eight_gate = cycle.get("entry_gate")
                eight_session = cycle.get("session_id")
                if not (eight_gate and eight_gate.get("bet_allowed")
                        and eight_gate.get("phase") == "BETTING" and eight_session):
                    self.event("WARNING", "Порог LIVE: подтверждённого разрешения на ставку нет.")
                    return
            if forecast.get("partial_vote"):
                self.event("WARNING", f"PREDICTION_SOURCE_CHECK Раздача №{game.round_number}, "
                           f"ID {game.game_id}: частичное голосование "
                           f"{forecast.get('vote_count', 0)}/5; подтверждены "
                           f"{forecast.get('source_round_numbers', [])}, "
                           f"недоступны {forecast.get('missing_sources', [])}.")
            else:
                self.event("INFO", f"PREDICTION_SOURCE_CHECK Раздача №{game.round_number}, "
                           f"ID {game.game_id}: все источники {forecast.get('source_round_numbers', [])} подтверждены.")
            remaining = list_timer_seconds(getattr(game, "time", ""))
            timer_seen_at = getattr(self, "_game_timer_observed_at", None)
            if remaining is not None and timer_seen_at is not None:
                remaining = max(0, remaining - int(asyncio.get_running_loop().time()-timer_seen_at))
            self.event("INFO", f"Раздача №{game.round_number}, ID {game.game_id}: "
                       f"прогноз {suit} готов за {(asyncio.get_running_loop().time()-forecast_started)*1000:.0f} мс; "
                       f"оценка оставшегося окна ставок по таймеру списка "
                       f"{remaining if remaining is not None else 'неизвестна'} с.")
            self.event("INFO", f"PREDICTION_READY Раздача №{game.round_number}, "
                       f"ID {game.game_id}: {suit}.")
        plan = await asyncio.to_thread(self.live_plan_store.load)
        if eight_gate is not None:
            limit = int(eight_gate["max_steps"])
            if len(plan.row) != limit or plan.steps != limit:
                self.event("WARNING", f"Порог LIVE: в калькуляторе требуется {limit} шагов. "
                           "LIVE-ставка заблокирована; существующий ряд не изменяем.")
                return
            step = int(eight_gate["step"])
        else:
            step = self.live_bets.snapshot()["step"]
        if step > len(plan.row):
            self.event("WARNING", "Ряд ставок исчерпан; LIVE ожидает изменения настроек.")
            return
        amount = plan.row[step - 1]
        if first_round_test and config.get("single_test_run_id"):
            amount = Decimal("10")
            self.event("INFO", f"ТЕСТ LIVE №{game.round_number}, ID {game.game_id}: "
                       "разовая сумма 10 RUB; сохранённый шаг стратегии не меняем.")
        # The prefetched N+1 URL is safe for immediate OBSERVATION even when
        # its cached list countdown expired. It is NOT enough to submit money:
        # reread the actual page and confirm a fresh pre-deal window first.
        if getattr(self, "_stale_cached_game_id", None) == game.game_id:
            allowed, why = False, "Игровой компонент пока загружается"
            for _ in range(6):
                async with self.page_lock:
                    live_url = self.page.url
                    live_diagnostics = await self._inspect_game_dom(
                        settings.player_name_text, settings.banker_name_text)
                allowed, why = cached_successor_prestart_evidence(
                    game, live_diagnostics, live_url)
                if allowed:
                    break
                if (live_diagnostics.get("finished") or live_diagnostics.get("expired_screen")
                        or live_diagnostics.get("cards") or live_diagnostics.get("banker_cards")
                        or "другая раздача" in why):
                    break
                await asyncio.sleep(0.1)
            if not allowed:
                self.event("WARNING", f"LIVE №{game.round_number}: быстрый переход выполнен, "
                           f"но ставка запрещена: {why}. Продолжаем читать карты.")
                return
            self.event("INFO", f"LIVE №{game.round_number}: {why}; "
                       "сохранённый таймер списка не использовался для разрешения ставки.")

        if not self.live_bets.reserve(game.game_id, game.round_number, suit, amount,
                                      signal_source=signal_source,
                                      expected_step=step if eight_gate is not None else None,
                                      strategy=cycle["strategy"] if eight_gate is not None else None,
                                      strategy_session_id=eight_session):
            current = self.live_bets.snapshot()
            blocking = await asyncio.to_thread(self.live_bets.pending_blocker)
            if blocking:
                self.event("WARNING", f"LIVE_BLOCKED_BY_ATTEMPT Раздача №{game.round_number}: "
                           f"не урегулирована ставка раздачи №{blocking['round_number']}, "
                           f"ID {blocking['game_id']}, статус {blocking['status']}, "
                           f"шаг {blocking['step']}, результат {blocking['result'] or 'UNKNOWN'}. "
                           "Автоматически не удаляем ACCEPTED и не повторяем отправку.")
            else:
                self.event("WARNING", f"LIVE №{game.round_number}: попытка не создана; "
                           f"блокировка={current.get('blocked')}, "
                           f"последняя={current.get('attempt') and current['attempt'].get('status')}.")
            return
        self.event("INFO", f"LIVE раздача №{game.round_number}: начинаем поиск рынка, Canvas и суммы {amount} RUB.")
        try:
            def coupon_stage(message: str) -> None:
                self.event("INFO", f"LIVE №{game.round_number}: {message}")
                if message.startswith("Canvas: выбран исход"):
                    self.event("INFO", f"LIVE_MARKET_FOUND Раздача №{game.round_number}, "
                               f"ID {game.game_id}: {message}.")
                elif message == "Купон готов: исход, сумма и кнопка подтверждены":
                    self.event("INFO", f"LIVE_BET_PREPARED Раздача №{game.round_number}, "
                               f"ID {game.game_id}: {suit}, {amount} RUB.")
            async with self.page_lock:
                status = await place_regular_coupon(
                    self.page, suit, amount,
                    lambda: self.live_bets.update(game.game_id, "SUBMITTING"),
                    coupon_stage, expected_url=getattr(game, "url", None))
            self.live_bets.update(game.game_id, status)
            if status in ("ACCEPTED", "REJECTED"):
                self.event("INFO" if status == "ACCEPTED" else "WARNING",
                           f"LIVE_BET_{status} Раздача №{game.round_number}, "
                           f"ID {game.game_id}: {suit}, {amount} RUB.")
            self.event("INFO" if status == "ACCEPTED" else "WARNING",
                       f"LIVE раздача №{game.round_number}: {status}, {suit}, {amount} RUB.")
            if status == "UNKNOWN":
                self.event("WARNING", f"LIVE раздача №{game.round_number}, ID {game.game_id}: "
                           "подтверждение не получено; новые отправки заблокированы до сверки истории ставок БК.")
        except Exception as exc:
            current = self.live_bets.snapshot()["attempt"]
            status = "UNKNOWN" if current and current["status"] == "SUBMITTING" else "NOT_SUBMITTED"
            detail = str(exc) if isinstance(exc, PlacementError) else type(exc).__name__
            self.live_bets.update(game.game_id, status, detail)
            self.event("WARNING", f"LIVE раздача №{game.round_number}: {status} — {detail}.")
            if status == "UNKNOWN":
                self.event("WARNING", f"LIVE раздача №{game.round_number}, ID {game.game_id}: "
                           "новые отправки заблокированы до сверки истории ставок БК.")

    async def _live_after_cards(
        self, game: Game, observation: dict[str, Any] | None = None,
    ) -> None:
        if getattr(self, "cycle_engine", None) is None:
            return
        attempt = await asyncio.to_thread(self.live_bets.get_attempt, game.game_id)
        if attempt is None:
            # The ordinary N-1 waiting phase has no accepted wager to settle.
            # Do NOT replay the entire forecast history here: the next game's
            # pre-bet refresh will count the newly confirmed virtual LOSE.
            return
        if attempt and attempt["signal_source"] == "MANUAL_TEST":
            # No invented forecast: check only confirmed final cards of THIS game.
            observed = await asyncio.to_thread(self.store.get, game.game_id)
            result = settle_test_hand(attempt, observed)
            if result in ("WIN", "LOSE"):
                plan = await asyncio.to_thread(self.live_plan_store.load)
                if self.live_bets.settle(game.game_id, result, len(plan.row)):
                    self.event("INFO", f"LIVE_RESULT_CONFIRMED ТЕСТ LIVE №{game.round_number}, "
                               f"ID {game.game_id}: {result} по фактическим картам Игрока; "
                               + ("сохранённый шаг стратегии не меняем."
                                  if attempt.get("single_test_run_id") else "следующий шаг обновлён."))
            else:
                self.event("WARNING", f"ТЕСТ LIVE №{game.round_number}: "
                           "финальный набор карт не подтверждён; шаг не меняем.")
            return
        if attempt.get("strategy") == STRATEGY_SECOND_CARD:
            observed = await asyncio.to_thread(self.store.get, game.game_id)
            result = await asyncio.to_thread(
                verified_second_card_settlement, self.store.path, attempt, observed)
            if result in ("WIN", "LOSE"):
                plan = await asyncio.to_thread(self.live_plan_store.load)
                if self.live_bets.settle(game.game_id, result, len(plan.row)):
                    self.event("INFO", f"LIVE_RESULT_CONFIRMED Раздача №{game.round_number}, "
                               f"ID {game.game_id}: {result}; следующий шаг пересчитан только "
                               "по финальным картам Игрока, без Банкира.")
            else:
                self.event("WARNING", f"LIVE_RESULT_UNCONFIRMED Раздача №{game.round_number}, "
                           f"ID {game.game_id}: итог по картам Игрока не подтверждён; "
                           "новая денежная отправка запрещена до проверки.")
            return
        cycle = await asyncio.to_thread(
            self.cycle_engine.refresh,
            observation if observation is not None else self.current_observation,
        )
        result = next((p["result"] for p in cycle["recent"]
                       if attempt and attempt["status"] == "ACCEPTED"
                       and p["target_game_id"] == game.game_id
                       and p["target_round_number"] == int(attempt["round_number"])
                       and p["predicted_suit"] == attempt["suit"]
                       and forecast_precedes_attempt(p["created_at"], attempt["created_at"])), None)
        if result in ("WIN", "LOSE"):
            plan = await asyncio.to_thread(self.live_plan_store.load)
            if self.live_bets.settle(game.game_id, result, len(plan.row)):
                self.event("INFO", f"LIVE_RESULT_CONFIRMED Раздача №{game.round_number}, "
                           f"ID {game.game_id}: {result}; шаг обновлён.")
        elif attempt and attempt.get("status") == "ACCEPTED":
            # Diagnostic only; NEVER convert a missing verified hand to LOSE.
            checked = next((p for p in cycle.get("recent", [])
                            if p.get("target_game_id") == game.game_id), None)
            why = checked.get("reason") if checked else (
                "прогноз для точной игры не связан с финальными картами")
            self.event("WARNING", f"LIVE_RESULT_UNCONFIRMED Раздача №{game.round_number}, "
                       f"ID {game.game_id}: {why or 'ожидаем подтверждения'}; "
                       "шаг ставки НЕ изменён.")

    def event(self, level: str, message: str) -> None:
        # Never include page content, credentials, tokens, or cookies here.
        item = {"at": datetime.now(timezone.utc).isoformat(), "level": level, "message": message}
        self.events.appendleft(item)
        self.state_version = getattr(self, "state_version", 0) + 1
        getattr(log, level.lower(), log.info)(message)

    def _set_lifecycle_state(self, game_id: str, state: str, detail: str = "") -> None:
        """Record monotonic, game-ID-keyed lifecycle transitions for diagnostics."""
        order = {
            "DISCOVERED": 0,
            "SELECTED": 1,
            "OPENING": 2,
            "OBSERVING": 3,
            "CARDS_COMPLETE": 4,
            "FINALIZED": 5,
            "PREDICTION_EVALUATED": 6,
            "NEXT_GAME": 7,
        }
        states = getattr(self, "_lifecycle_states", None)
        if states is None:
            states = self._lifecycle_states = {}
        previous = states.get(game_id)
        if state not in order or (previous in order and order[state] <= order[previous]):
            return
        states[game_id] = state
        current = getattr(self, "current_observation", None)
        if current and str(current.get("game_id")) == game_id and current.get("lifecycle_state") != state:
            current["lifecycle_state"] = state
            self.state_version = getattr(self, "state_version", 0) + 1
        suffix = f" {detail}" if detail else ""
        self.event("INFO", f"LIFECYCLE game_id={game_id} state={state}{suffix}")

    async def start(self) -> None:
        async with self.lock:
            if self.context is not None:
                if self.page is not None and not self.page.is_closed():
                    observer = getattr(self, "observation_task", None)
                    if observer is not None and not observer.done():
                        self.event("INFO", "Наблюдение активно; браузер не перезапускаем.")
                        return
                    try:
                        await asyncio.wait_for(self.page.evaluate("1"), timeout=3)
                        self.event("INFO", "Браузер уже запущен.")
                        return
                    except Exception:
                        pass
                self.event("WARNING", "Контекст Chromium недоступен; восстанавливаем без очистки профиля.")
                await self._close_locked()
            if not settings.target_url:
                self.status = "ERROR"
                self.diagnostic = "В настройках не указан адрес целевой страницы."
                self.event("ERROR", self.diagnostic)
                return
            self.status = "STARTING"
            self.authorization = "UNKNOWN"
            self.event("INFO", "Запускаем видимый Chromium с отдельным профилем Bakkara.")
            try:
                settings.profile_dir.mkdir(parents=True, exist_ok=True)
                self.playwright = await async_playwright().start()
                self.context = await self.playwright.chromium.launch_persistent_context(
                    user_data_dir=str(settings.profile_dir), headless=False, viewport=None
                )
                # Install before navigation so early Canvas2D draw calls are captured.
                await self.context.add_init_script(script=INIT_SCRIPT)
                self.page = await keep_single_browser_page(self.context, settings.target_url)
                # The bookmaker may open a popup. During scanning a second
                # Playwright page would steal focus and CPU from the timed
                # handoff, so close it without touching the primary page.
                self.context.on("page", self._on_context_page)
                await self.page.goto(settings.target_url, wait_until="domcontentloaded", timeout=45_000)
                self.event("INFO", "Один браузерный таб: история не открывается параллельно LIVE.")
                self.status = "WAITING_AUTH"
                self.authorization = "UNCONFIRMED"
                self.diagnostic = "Страница открыта. Войдите вручную в окне Chromium."
                self.event("INFO", "Целевая страница открыта; ожидаем вход вручную.")
                self.monitor_task = asyncio.create_task(self._monitor_auth())
            except Exception as exc:
                await self._close_locked()
                self.status = "ERROR"
                self.diagnostic = "Не удалось запустить браузер. Подробности записаны в технический журнал."
                self.event("ERROR", self.diagnostic)
                log.exception("Не удалось запустить браузер (%s).", type(exc).__name__)

    def _on_context_page(self, page: Page) -> None:
        """Ignore sign-in popups before scanning; close extra tabs during it."""
        observer = self.observation_task
        if (page is self.page or getattr(self, "_opening_primary_page", False)
                or page in (item[0] for item in getattr(self, "_outcome_watchers", {}).values())
                or observer is None or observer.done()):
            return
        asyncio.create_task(self._close_unexpected_page(page))

    async def _close_unexpected_page(self, page: Page) -> None:
        try:
            if page is not self.page and not page.is_closed():
                await page.close()
                self.event("WARNING", "Закрыта лишняя вкладка. LIVE остаётся на основной странице.")
        except Exception as exc:
            self.event("WARNING", f"Не удалось закрыть лишнюю вкладку: {type(exc).__name__}.")

    async def stop(self) -> None:
        async with self.lock:
            await self._close_locked()
            self.status = "STOPPED"
            self.authorization = "UNKNOWN"
            self.diagnostic = "Браузер остановлен."
            self.event("INFO", "Браузер остановлен.")

    async def start_observation(self) -> None:
        async with self.lock:
            if not authorization_allows_observation(self.authorization) or self.page is None:
                self.observation_status = "WAITING_AUTH"
                self.observation_diagnostic = "Для сканирования войдите на сайт в открытом окне браузера."
                self.event("WARNING", self.observation_diagnostic)
                return
            if self.observation_task and not self.observation_task.done():
                return
            # Manual authorization may have opened auxiliary tabs after
            # start(). Close them before scanning: only the primary Page is
            # allowed to navigate between Baccarat rounds.
            if self.context is not None:
                for extra in list(self.context.pages):
                    if extra is not self.page and not extra.is_closed():
                        await extra.close()
                        self.event("INFO", "Перед наблюдением закрыта дополнительная вкладка Chromium.")
            # A new scan session never inherits a forecast chain from history.
            self._active_chain_source_id = None
            self._queued_games.clear()
            self.observation_status = "WAITING_FOR_GAME"
            self.observation_diagnostic = "Ищем ближайшую игру баккары."
            self.observation_task = asyncio.create_task(self._observe())
            self.event("INFO", "Наблюдение запущено.")

    async def stop_observation(self) -> None:
        task, self.observation_task = self.observation_task, None
        if task and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        watchers = list(getattr(self, "_outcome_watchers", {}).values())
        for _page, watcher in watchers:
            watcher.cancel()
        if watchers:
            await asyncio.gather(*(watcher for _page, watcher in watchers), return_exceptions=True)
        getattr(self, "_outcome_watchers", {}).clear()
        settlement, self._pending_live_settlement = getattr(self, "_pending_live_settlement", None), None
        if settlement is not None:
            try:
                await settlement
            except Exception as exc:
                self.event("ERROR", f"Сверка принятой ставки при остановке не завершена: {type(exc).__name__}.")
        source_id, self._active_chain_source_id = getattr(self, "_active_chain_source_id", None), None
        if source_id:
            self.store.record_unresolved_transition(
                source_id, "Сканирование остановлено до выбора следующей игры; цепочка прогноза прервана."
            )
        current_id = (self.current_observation or {}).get("game_id")
        if current_id:
            self.store.break_incoming_transition(
                str(current_id), "Сканирование остановлено; незавершённая цепочка прогноза прервана."
            )
        self._active_chain_source_id = None
        getattr(self, "_queued_games", []).clear()
        self.observation_status = "STOPPED"
        self.current_observation = None
        self.observation_diagnostic = "Наблюдение остановлено."
        self.event("INFO", "Наблюдение остановлено.")

    async def clear_history(self) -> dict[str, Any]:
        """Stop writes and clear all local game and wager history, retaining authorization."""
        async with self.lock:
            await self.stop_observation()
            self.store.clear_all()
            ledger = getattr(self, "live_bets", None)
            if ledger is not None:
                await asyncio.to_thread(ledger.clear_all)
            self._last_live_blocker_notice = None
            self.current_observation = None
            self.game_diagnostics = []
            self._active_chain_source_id = None
            self.observation_status = "STOPPED"
            self.observation_diagnostic = "История раздач и LIVE-попыток очищена; шаг 1, режим DEMO."
            return self.snapshot()

    def clear_logs(self) -> dict[str, Any]:
        """Clear the in-memory event feed only; do not affect scanning or history."""
        self.events.clear()
        return self.snapshot()

    async def _close_locked(self) -> None:
        await self.stop_observation()
        task, self.monitor_task = self.monitor_task, None
        if task and task is not asyncio.current_task():
            task.cancel()
        if self.context:
            try:
                await self.context.close()
            except Exception:
                pass
        self.context = None
        self.page = None
        if self.playwright:
            try:
                await self.playwright.stop()
            except Exception:
                pass
        self.playwright = None

    async def _observe(self) -> None:
        """One visible tab and one active game throughout scanning.

        Previously the asynchronous history-recovery worker opened a second
        tab and repeatedly navigated it, competing with LIVE odds capture.
        Keep incomplete rows recoverable in SQLite, but never launch another
        page while the timed observer is running.
        """
        await self._observe_live()

    async def _recover_history(self) -> None:
        """Optional historical repair routine, not launched during live observation.

        The active observer deliberately skips this browser-level task:
        opening a history tab in parallel is incompatible with one-tab mode.
        """
        while self.context is not None and self.page is not None:
            page = None
            game = None
            try:
                await asyncio.sleep(5)
                if not authorization_allows_observation(self.authorization):
                    continue
                games = await asyncio.to_thread(self.store.recoverable_games)
                current_id = (self.current_observation or {}).get("game_id")
                game = next((g for g in games if g.game_id != current_id), None)
                if game is None:
                    continue
                page = await self.context.new_page()
                await page.goto(game.url, wait_until="domcontentloaded", timeout=15000)
                if urlparse(page.url).path.rstrip("/") != urlparse(game.url).path.rstrip("/"):
                    continue
                first = None
                ended_at = None
                deadline = asyncio.get_running_loop().time() + 8
                while asyncio.get_running_loop().time() < deadline:
                    snapshot = await self._inspect_game_dom(
                        settings.player_name_text, settings.banker_name_text, page=page)
                    now = asyncio.get_running_loop().time()
                    if snapshot.get("finished") and ended_at is None:
                        ended_at = now
                    cards = snapshot.get("cards", [])
                    count = len(cards)
                    boxes = int(snapshot.get("counts", {}).get("player_card_boxes", 0))
                    pending = int(snapshot.get("pending_card_slots", 0))
                    valid = (count in (2, 3)
                             and boxes in (count, 3)
                             and pending == boxes-count
                             and (count == 3 or player_card_count(cards, snapshot.get("banker_initial_ranks", [])) != 3) and cards == first
                             and [c.get("position") for c in cards] == list(range(1, count + 1))
                             and (count == 3 or (ended_at is not None and now-ended_at >= 2)))
                    if valid:
                        await asyncio.to_thread(
                            self.store.upsert, game, cards, "CONFIRMED",
                            "Финальные карты повторно проверены по сохранённому URL.",
                            "CARDS_CONFIRMED", finished_confirmed=ended_at is not None,
                            player_hand_final=True, final_snapshot_reverified=True)
                        self.event("INFO", f"Повторно проверена раздача №{game.round_number}: {count} карты.")
                        break
                    first = cards
                    await asyncio.sleep(0.25)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.event("WARNING", f"Повторная проверка истории отложена: {type(exc).__name__}.")
            finally:
                if page is not None:
                    if game is not None:
                        await asyncio.to_thread(self.store.mark_recovery_attempt, game.game_id)
                    await page.close()

    async def _enforce_single_observer_page(self) -> None:
        """Close leftover pages before navigating the next round.

        The event callback handles newly opened popups; this also catches
        tabs left open before observation started or while it was paused.
        Only the primary page may navigate between game URLs.
        """
        if self.context is None or self.page is None:
            return
        for extra in list(self.context.pages):
            if (extra is self.page or extra.is_closed()
                    or extra in (item[0] for item in getattr(self, "_outcome_watchers", {}).values())):
                continue
            await self._close_unexpected_page(extra)

    async def _confirm_outcome_from_snapshot(
        self, game: Game, player_cards: list[dict[str, Any]], snapshot: dict[str, Any],
        *, page: Page | None = None, allow_missing_player: bool = False,
    ) -> dict[str, Any] | None:
        """Persist complete Banker cards only when the game identity was verified.

        The watcher may lose Player markup AFTER seeing the exact saved Player
        hand in this same un-navigated page. A terminal Banker-only snapshot
        is then acceptable; mismatching partial Player cards never are.
        """
        observed_url = urlparse(snapshot.get("url") or game.url)
        expected_url = urlparse(game.url)
        if (observed_url.netloc != expected_url.netloc
                or observed_url.path.rstrip("/") != expected_url.path.rstrip("/")):
            return None
        observed_player = snapshot.get("cards") or []
        if observed_player != player_cards:
            if not (allow_missing_player and not observed_player and snapshot.get("finished")):
                return None
        banker_cards = snapshot.get("banker_cards") or []
        resolved = resolved_baccarat_outcome(player_cards, banker_cards)
        if resolved is None:
            return None
        if page is not None and not snapshot.get("finished"):
            # A complete third slot may briefly precede the terminal label.
            # One independent reread rejects an animation/transient card face.
            await asyncio.sleep(0.05)
            reread = await self._inspect_game_dom(
                settings.player_name_text, settings.banker_name_text, page=page)
            if (reread.get("banker_cards") != banker_cards
                    or urlparse(reread.get("url") or game.url).path.rstrip("/")
                    != expected_url.path.rstrip("/")):
                return None
            reread_player = reread.get("cards") or []
            if reread_player != player_cards:
                if not (allow_missing_player and not reread_player and reread.get("finished")):
                    return None
            snapshot = reread
        caption = str(snapshot.get("finish_flag_text") or "").strip().casefold()
        explicit = ("DRAW" if caption in ("ничья", "draw", "tie") else
                    "PLAYER" if "игрок" in caption or "player" in caption else
                    "BANKER" if "банкир" in caption or "banker" in caption else None)
        if explicit and explicit != resolved[0]:
            conflicts = getattr(self, "_outcome_conflicts", set())
            if game.game_id not in conflicts:
                conflicts.add(game.game_id)
                self._outcome_conflicts = conflicts
                self.event("WARNING", f"Раздача №{game.round_number}: надпись результата противоречит полным картам; исход ожидает проверки.")
            return None
        result = await asyncio.to_thread(
            self.store.confirm_baccarat_outcome, game.game_id, game.round_number,
            player_cards, banker_cards)
        if result:
            current = self.current_observation
            if current and current.get("game_id") == game.game_id:
                current.update(result)
                current["banker_hand_final"] = True
                self.state_version += 1
            self.event("INFO", f"BACCARAT_OUTCOME_CONFIRMED Раздача №{game.round_number}, ID {game.game_id}: "
                       f"{result['baccarat_outcome']} ({result['player_score']}:{result['banker_score']}); "
                       f"карты Игрока и Банкира подтверждены.")
        return result

    async def _refresh_marker_virtual(self, current: dict[str, Any], *, predeal: bool = False):
        """Analytics must not interrupt reading a physical round on DB failure."""
        try:
            result = await asyncio.to_thread(self.cycle_engine.refresh, current, marker_predeal=predeal)
            return result.get("marker_demo") or {}
        except Exception as exc:
            self.event("WARNING", f"MARKER_ANALYSIS_ERROR: {type(exc).__name__}; наблюдение продолжается.")
            return None

    async def _complete_marker_hand(self, game: Game, cards: list[dict[str, Any]],
                                    snapshot: dict[str, Any]) -> dict[str, Any] | None:
        """For virtual marker analysis keep the same page until both hands are final."""
        loop = asyncio.get_running_loop()
        page = self.page
        deadline = loop.time() + max(8.0, min(30.0, settings.finished_recovery_timeout_seconds))
        banker_turn_seen = False
        previous_ranks = None
        while page is not None and not page.is_closed():
            async with self.page_lock:
                outcome = await self._confirm_outcome_from_snapshot(
                    game, cards, snapshot, page=page, allow_missing_player=True)
                if outcome:
                    outcome["banker_final_count"] = len(outcome["banker_cards"])
                    outcome["banker_count_evidence"] = "FULL_HAND"
                    return outcome
            # Keep actual partial Banker evidence visible and stored separately
            # from the final-hand flag; never convert it into a marker.
            actual = urlparse(snapshot.get("url") or "")
            expected = urlparse(game.url)
            same_game = (actual.scheme, actual.netloc, actual.path.rstrip("/")) == (
                expected.scheme, expected.netloc, expected.path.rstrip("/"))
            if (same_game and snapshot.get("cards") == cards
                    and snapshot.get("banker_cards")):
                await asyncio.to_thread(self.store.record_banker_snapshot,
                                        game.game_id, game.round_number, cards,
                                        snapshot["banker_cards"])
            if same_game and snapshot.get("cards") == cards:
                banker_turn_seen = banker_turn_seen or bool(snapshot.get("banker_turn"))
                ranks = snapshot.get("banker_initial_ranks") or []
                required = banker_card_count(cards, ranks)
                # Re-read the first two ranks in the same game, and confirm
                # that the Player's final size obeys the draw rule as well.
                if (len(ranks) == 2 and required in (2, 3)
                        and player_card_count(cards, ranks) == len(cards)
                        and ranks == previous_ranks):
                    count_record = await asyncio.to_thread(
                        self.store.confirm_banker_count, game.game_id, game.round_number,
                        cards, list(ranks), banker_turn_seen=banker_turn_seen)
                    if count_record:
                        current = self.current_observation
                        if current and current.get("game_id") == game.game_id:
                            current.update(count_record)
                            self.state_version += 1
                        self.event("INFO", f"MARKER_BANKER_COUNT №{game.round_number}: "
                                   f"{required}; {count_record['banker_count_evidence']}. "
                                   "Неизвестные карты не подставляются.")
                        return count_record
                previous_ranks = list(ranks)
            else:
                previous_ranks = None
            current = self.current_observation
            if same_game and current and current.get("game_id") == game.game_id:
                current["banker_cards"] = snapshot.get("banker_cards") or current.get("banker_cards") or []
                current["banker_hand_final"] = False
                current["reason"] = (
                    f"Игрок подтверждён ({len(cards)}); Банкир: "
                    f"{len(current['banker_cards'])}/{snapshot.get('banker_card_boxes', 0)} "
                    f"прочитано, пустых позиций {snapshot.get('banker_pending_card_slots', 0)}.")
                self.state_version += 1
            if loop.time() >= deadline:
                break
            await asyncio.sleep(0.15)
            async with self.page_lock:
                snapshot = await self._inspect_game_dom(
                    settings.player_name_text, settings.banker_name_text, page=page)
        self.event("WARNING", f"MARKER_INCOMPLETE №{game.round_number}: "
                   f"финальные карты Банкира не подтверждены; "
                   f"прочитано {len(snapshot.get('banker_cards') or [])}, "
                   f"позиций {snapshot.get('banker_card_boxes', 0)}, "
                   f"пустых {snapshot.get('banker_pending_card_slots', 0)}; маркер исключён.")
        return None

    async def _watch_outcome(
        self, game: Game, player_cards: list[dict[str, Any]], page: Page,
        *, verified_before_handoff: bool = False,
    ) -> None:
        """Keep old game DOM until Banker completes, without delaying next round."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 60
        last_evidence: dict[str, Any] = {}
        # The primary scanner already verified the Player cards in this exact
        # page before handing it to the watcher; they may vanish immediately.
        actual = urlparse(getattr(page, "url", ""))
        expected = urlparse(game.url)
        original_player_seen = bool(
            verified_before_handoff and actual.netloc == expected.netloc
            and actual.path.rstrip("/") == expected.path.rstrip("/")
        )
        try:
            while loop.time() < deadline and not page.is_closed():
                snapshot = await self._inspect_game_dom(
                    settings.player_name_text, settings.banker_name_text, page=page)
                # Do not trust a Banker-only DOM after navigation or without
                # first seeing the exact original Player hand in this page.
                if (snapshot.get("cards") or []) == player_cards:
                    original_player_seen = True
                last_evidence = {
                    "player_cards": len(snapshot.get("cards") or []),
                    "banker_cards": len(snapshot.get("banker_cards") or []),
                    "banker_boxes": snapshot.get("banker_card_boxes", 0),
                    "banker_pending": snapshot.get("banker_pending_card_slots", 0),
                    "frames": snapshot.get("frame_count", 0),
                    "caption": str(snapshot.get("finish_flag_text") or "")[:50],
                }
                if await self._confirm_outcome_from_snapshot(
                    game, player_cards, snapshot, page=page,
                    allow_missing_player=original_player_seen,
                ):
                    return
                await asyncio.sleep(0.15)
            self.event("WARNING", f"Раздача №{game.round_number}, ID {game.game_id}: "
                       f"исход Банкира не подтверждён за 60 секунд; UNKNOWN; "
                       f"последний DOM: {last_evidence}.")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.event("WARNING", f"Раздача №{game.round_number}, ID {game.game_id}: "
                       f"проверка исхода прервана ({type(exc).__name__}: {str(exc)[:140]}); UNKNOWN.")
        finally:
            try:
                if not page.is_closed():
                    await page.close()
            except Exception:
                pass
            finally:
                self._outcome_watchers.pop(game.game_id, None)

    async def _handoff_outcome_page(self, game: Game, player_cards: list[dict[str, Any]]) -> None:
        """Move the primary observer to a fresh tab without losing the old DOM."""
        if (getattr(self, "context", None) is None or self.page is None
                or game.game_id in getattr(self, "_outcome_watchers", {})):
            return
        old_page = self.page
        next_page = None
        try:
            async with self.page_lock:
                self._opening_primary_page = True
                try:
                    next_page = await self.context.new_page()
                    self.page = next_page
                    await next_page.bring_to_front()
                finally:
                    self._opening_primary_page = False
            task = asyncio.create_task(self._watch_outcome(
                game, list(player_cards), old_page, verified_before_handoff=True))
            self._outcome_watchers[game.game_id] = (old_page, task)
            self.event("INFO", f"Раздача №{game.round_number}: наблюдаем Банкира в сохранённой вкладке; "
                       "основная вкладка переходит к следующей игре.")
        except Exception as exc:
            self.page = old_page
            if next_page is not None and not next_page.is_closed():
                await next_page.close()
            self.event("WARNING", f"Раздача №{game.round_number}: не удалось открыть вкладку "
                       f"для следующей игры ({type(exc).__name__}); исход остаётся UNKNOWN.")

    async def _observe_live(self) -> None:
        """Run one game at a time until its final Player hand is observed."""
        # A new scan is a new physical sequence; never reuse the preceding
        # session's last round as its starting position.
        self._last_selected_round_number = None
        self._known_round_numbers = {}
        self._prefetched_rounds = {}
        try:
            processed_ids = await asyncio.to_thread(self.store.finished_game_ids)
        except Exception as exc:
            processed_ids = set()
            self.event("ERROR", f"Не удалось загрузить обработанные игры из истории ({type(exc).__name__}).")
        retry_after: dict[str, float] = {}
        self.event("INFO", f"Загружено завершённых игр из истории: {len(processed_ids)}.")
        while self.context is not None and self.page is not None:
            if not authorization_allows_observation(self.authorization):
                if self.authorization == "ACCESS_DENIED":
                    self.observation_status = "ACCESS_DENIED"
                    self.observation_diagnostic = ("Сайт сообщает «Доступ запрещён». "
                        "Игровой DOM недоступен, сканер ожидает восстановления разрешённого доступа.")
                elif self.authorization == "AUTH_LOST":
                    source_id, self._active_chain_source_id = self._active_chain_source_id, None
                    if source_id:
                        self.store.record_unresolved_transition(
                            source_id, "Сессия входа потеряна до выбора следующей игры; цепочка прогноза прервана."
                        )
                    current_id = (self.current_observation or {}).get("game_id")
                    if current_id:
                        self.store.break_incoming_transition(
                            str(current_id), "Сессия входа потеряна во время сканирования; цепочка прогноза прервана."
                        )
                    self._active_chain_source_id = None
                    self.observation_status = "AUTH_LOST"
                    self.observation_diagnostic = "Сессия входа завершена. Войдите вручную в окне браузера."
                elif self.authorization == "CHECK_ERROR":
                    self.observation_status = "AUTH_CHECK_ERROR"
                    self.observation_diagnostic = "Не удалось проверить вход. Повторяем проверку."
                else:
                    self.observation_status = "AUTH_TEMPORARY"
                    self.observation_diagnostic = "Признак входа временно не виден. Повторяем проверку."
                await asyncio.sleep(max(settings.auth_poll_seconds, 0.5))
                continue
            try:
                await self._enforce_single_observer_page()
                await self._observe_iteration(processed_ids, retry_after)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                source_id, self._active_chain_source_id = self._active_chain_source_id, None
                if source_id:
                    self.store.record_unresolved_transition(
                        source_id, "Цепочка прервана после ошибки чтения или перехода списка игр."
                    )
                failed_id = (self.current_observation or {}).get("game_id")
                if failed_id and failed_id not in processed_ids:
                    retry_after[failed_id] = asyncio.get_running_loop().time() + max(settings.incomplete_retry_seconds, 5)
                self.observation_status = "RECOVERING"
                self.observation_diagnostic = f"Ошибка этапа «{self.observation_phase}»: {type(exc).__name__}. Продолжаем обход списка."
                self.event("ERROR", self.observation_diagnostic)
                log.exception("Ошибка наблюдения на этапе «%s» (%s).", self.observation_phase, type(exc).__name__)
                await self._recover_to_game_list()
                await asyncio.sleep(max(settings.observation_poll_seconds, 0.25))

    async def _remember_game_scan(
        self,
        game: Game,
        cards: list[dict[str, Any]],
        completeness: str,
        reason: str,
        scan_result: str,
        pending_card_slots: int = 0,
        *,
        finished_confirmed: bool = False,
        player_hand_final: bool = False,
        diagnostics: dict[str, Any] | None = None,
        final_snapshot_reverified: bool | None = None,
        baccarat_outcome: str = "",
    ) -> bool:
        try:
            def persist() -> dict[str, Any] | None:
                # Preserve legacy behavior before opening the page: only
                # discovered list slots or hands with visible cards enter DB.
                stored = self.store.get(game.game_id)
                if cards or stored or finished_confirmed:
                    self.store.upsert(
                        game, cards, completeness, reason, scan_result,
                        finished_confirmed=finished_confirmed,
                        final_snapshot_reverified=final_snapshot_reverified,
                        pending_card_slots=pending_card_slots,
                        player_hand_final=player_hand_final,
                        baccarat_outcome=baccarat_outcome,
                    )
                    stored = self.store.get(game.game_id)
                if stored and LEGACY_NEXT_GAME_MODE:
                    self.store.refresh_prediction_target(game.game_id)
                    stored = self.store.get(game.game_id)
                return stored

            stored_record = await asyncio.to_thread(persist)
            if stored_record and not game.round_number:
                game.round_number = str(stored_record.get("round_number") or "")
            display_cards = stored_record["cards"] if stored_record else cards
            if LEGACY_NEXT_GAME_MODE and finished_confirmed and not display_cards:
                await asyncio.to_thread(
                    self.store.break_incoming_transition,
                    game.game_id,
                    "Игра завершилась, но достоверные карты не прочитаны; результат UNKNOWN, не LOSE.",
                )
        except Exception:
            display_cards = cards
            self.observation_status = "ERROR"
            self.observation_diagnostic = "Не удалось сохранить результат в историю; игра не отмечена обработанной."
            self.event("ERROR", self.observation_diagnostic)
            log.exception("Не удалось сохранить историю игры %s.", game.game_id)
            stored_record = None
        current = self.current_observation or {}
        current.update({
            "game_id": game.game_id,
            "url": game.url,
            "position": game.position + 1,
            "round_number": game.round_number,
            "round_number_diagnostic": game.round_number_diagnostic,
            "time": game.time,
            "site_status": game.status,
            "status_text": game.status_text,
            "player_score": game.player_score,
            "banker_score": game.banker_score,
            "cards": display_cards,
            "cards_count": len(display_cards),
            "pending_card_slots": pending_card_slots,
            "scan_result": scan_result,
            "reason": reason,
            "finished_confirmed": finished_confirmed,
            "player_hand_final": player_hand_final or bool(stored_record and stored_record.get("player_hand_final")),
            "observed_at": stored_record.get("observed_at") if stored_record else None,
            "calculated_suit": stored_record.get("calculated_suit") if stored_record else None,
            "calculation_status": stored_record.get("calculation_status") if stored_record else "not_calculated",
            "prediction_for_next_round": stored_record.get("prediction_for_next_round") if stored_record else None,
            "predicted_suit": stored_record.get("predicted_suit") if stored_record else None,
            "incoming_prediction": stored_record.get("incoming_prediction", stored_record.get("predicted_suit")) if stored_record else None,
            "outgoing_prediction": stored_record.get("outgoing_prediction", stored_record.get("prediction_for_next_round")) if stored_record else None,
            "prediction_result": stored_record.get("prediction_result") if stored_record else None,
            "prediction_reason": stored_record.get("prediction_reason") if stored_record else None,
            "baccarat_outcome": stored_record.get("baccarat_outcome") if stored_record else None,
        })
        if diagnostics is not None:
            current["diagnostics"] = diagnostics
        if final_snapshot_reverified is not None:
            current["final_snapshot_reverified"] = final_snapshot_reverified
        self.current_observation = current
        self.state_version = getattr(self, "state_version", 0) + 1
        if not cards:
            return True
        return bool(stored_record and
                    (not finished_confirmed or stored_record.get("finished_confirmed")) and
                    (not player_hand_final or stored_record.get("player_hand_final")))

    async def _read_game_list_snapshot(self) -> list[Game]:
        """Read each game's URL, number, timer, and status in one synchronous DOM pass."""
        assert self.page is not None
        rows = await self.page.evaluate(GAME_LIST_BLOCK_SNAPSHOT_SCRIPT)
        entries: list[Game] = []
        for item in rows:
            url = str(item.get("absolute_url") or item.get("href") or "")
            game_id = str(item.get("game_id") or "")
            round_value = str(item.get("round_number") or "").strip()
            round_number = round_value if re.fullmatch(r"\d+", round_value) else ""
            status_text = str(item.get("status_text") or "").strip()
            status = classify_game_status(status_text)
            player_score = "" if item.get("player_score") is None else str(item.get("player_score"))
            banker_score = "" if item.get("banker_score") is None else str(item.get("banker_score"))
            timer_evidence = str(item.get("timer_evidence") or "")[:500]
            state_evidence = str(item.get("status_evidence") or "")[:1500]
            counts = item.get("selector_counts") or {}
            fragment = str(item.get("row_html") or "")[:3500]
            diagnostic = (
                f".dashboard-game-info__additional-info={counts.get('additional_info', 0)}; "
                f".dashboard-game-info__time={counts.get('game_time', 0)}; "
                f".dashboard-game-info__period={counts.get('game_period', 0)}; "
                f"root={counts.get('row_tag', '')}.{counts.get('row_class', '')}; "
                "снимок строки получен одним page.evaluate; ID не используется вместо номера."
            )
            if not game_id:
                log.warning(
                    "Строка Baccarat пропущена: не удалось прочитать числовой game_id. %s",
                    json.dumps({"href": item.get("href"), "url": url, "dom_position": item.get("dom_position")},
                               ensure_ascii=False),
                )
                continue
            game = Game(
                game_id=game_id,
                url=url,
                time=str(item.get("timer") or ""),
                round_number=round_number,
                status=status,
                position=max(int(item.get("dom_position", len(entries) + 1)) - 1, 0),
                active=bool(item.get("started")),
                player_score=player_score,
                banker_score=banker_score,
                status_text=status_text,
                round_number_diagnostic=diagnostic,
                round_row_fragment=fragment,
                finished=bool(item.get("finished")),
                started=bool(item.get("started")),
                is_countdown_to_start=bool(item.get("is_countdown_to_start")),
                timer_evidence=timer_evidence,
                state_evidence=state_evidence,
            )
            entries.append(game)

        # Some site builds render duplicate clickable descendants for the same
        # round. Keep one entry per ID, preferring the row carrying the number.
        unique: dict[str, Game] = {}
        for game in entries:
            previous = unique.get(game.game_id)
            if previous is None or (not previous.round_number and game.round_number):
                if previous is not None:
                    game.position = previous.position
                unique[game.game_id] = game
        games = sorted(unique.values(), key=lambda game: game.position)
        # Some list re-renders strip every .additional-info round number.
        # Retain actual, previously observed numbers for the very same ID.
        # NEVER infer round N from the bookmaker's numeric game_id.
        remembered = getattr(self, "_known_round_numbers", None)
        if remembered is None:
            remembered = self._known_round_numbers = {}
        missing = [game.game_id for game in games if not game.round_number]
        saved = {}
        if missing and getattr(self, "store", None) is not None:
            saved = await asyncio.to_thread(self.store.known_rounds_for_ids, missing)
        for game in games:
            if game.round_number:
                remembered[game.game_id] = game.round_number
            else:
                actual_number = remembered.get(game.game_id) or saved.get(game.game_id)
                if actual_number:
                    game.round_number = actual_number
                    remembered[game.game_id] = actual_number
                    game.round_number_diagnostic += (
                        f" Восстановлен ранее прочитанный номер #{actual_number}"
                        f" по идентичному game_id={game.game_id}.")
        return infer_upcoming_games(games)

    @staticmethod
    def _log_game_list_snapshot(games: list[Game]) -> None:
        for game in games:
            state = classify_game(game)
            record = {
                "href": game.url,
                "game_id": game.game_id,
                "round_number": game.round_number or None,
                "timer": game.time or None,
                "status": game.status,
                "status_text": game.status_text or None,
                "status_evidence": game.state_evidence or None,
                "game_state": state,
                "player_score": game.player_score or None,
                "banker_score": game.banker_score or None,
                "is_countdown_to_start": game.is_countdown_to_start,
                "upcoming_by_sequence": game.upcoming_by_sequence,
                "timer_evidence": game.timer_evidence or None,
                "dom_position": game.position + 1,
            }
            log.info("СТРОКА: %s", json.dumps(record, ensure_ascii=False))
            log.info("GAME_LIST game_id=%s -> round_number=%s",
                     game.game_id, game.round_number or "unknown")
            if state == "UNKNOWN" and game.round_row_fragment:
                log.info("UNKNOWN: DOM-строка раздачи № %s: %s",
                         game.round_number or "не указана", game.round_row_fragment)
            if not game.round_number:
                log.warning("Номер не прочитан в этой строке; ограниченный HTML-фрагмент: %s", game.round_row_fragment)

    async def _inspect_game_dom(
        self, player_name: str, banker_name: str, *,
        page: Page | None = None, player_only: bool = False,
    ) -> dict[str, Any]:
        """Inspect the Baccarat widget in the main document and every iframe."""
        page = page or self.page
        assert page is not None
        frames: list[dict[str, Any]] = []
        for frame in list(page.frames):
            try:
                result = await frame.evaluate(r"""({playerName, bankerName, finishSelector, finishText, playerOnly}) => {
                  const visible = node => {
                    if (!node || !(node.offsetWidth || node.offsetHeight || node.getClientRects().length)) return false;
                    for (let parent = node; parent && parent.nodeType === 1; parent = parent.parentElement) {
                      const style = getComputedStyle(parent);
                      if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
                    }
                    return true;
                  };
                  const exactFinish = node => visible(node) &&
                    (node.innerText || node.textContent || '').replace(/\s+/g, ' ').trim() === finishText;
                  const text = node => (node?.innerText || node?.textContent || '').replace(/\s+/g, ' ').trim();
                  const wrappers = [...document.querySelectorAll('.baccarat-player')].filter(visible);
                  const names = wrappers.flatMap(side => [...side.querySelectorAll('.baccarat-player__name')]
                    .filter(visible).map(node => ({text: text(node)})));
                  const playerSides = wrappers.filter(side => [...side.querySelectorAll('.baccarat-player__name')]
                    .some(node => visible(node) && text(node).toLocaleLowerCase() === playerName));
                  const playerSide = playerSides[0] || null;
                  const cardsContainer = [...(playerSide?.querySelectorAll('.baccarat-player__cards') || [])].find(visible) || null;
                  const boxes = cardsContainer ? [...cardsContainer.querySelectorAll('.baccarat-player__card-box')].filter(visible) : [];
                  const cards = [];
                  let pending = 0;
                  let rankCount = 0;
                  let suitCount = 0;
                  for (const [boxIndex, box] of boxes.entries()) {
                    // The live Baccarat skin renders ranks both as
                    // .baccarat-card__rank and as plain DOM leaf nodes inside
                    // a card face. Only inspect the CURRENT Player card box,
                    // never the Banker side or the scoreboard.
                    const validRank = value => /^(?:A|[2-9]|10|J|Q|K)$/.test(value);
                    const rankNodes = [
                      ...box.querySelectorAll('.baccarat-card__rank, [data-rank], [class*="card__value"], [class*="card-rank"]'),
                      ...box.querySelectorAll('*'),
                    ];
                    const rankNode = rankNodes.find(node =>
                      visible(node) && (node.children.length === 0 || node.hasAttribute('data-rank')) &&
                      validRank((node.getAttribute('data-rank') || text(node)).toUpperCase()));
                    const rank = (rankNode?.getAttribute('data-rank') || text(rankNode)).toUpperCase();
                    if (rankNode) rankCount += 1;
                    // Card suits may be rendered in CSS classes, data-v-ico,
                    // an SVG <use href>, or a real Unicode suit glyph.
                    const cardNodes = [box, ...box.querySelectorAll('*')];
                    const cardMeta = cardNodes.map(node => [
                      node.getAttribute('class') || '',
                      node.getAttribute('data-v-ico') || '',
                      node.getAttribute('data-suit') || '',
                      node.getAttribute('href') || '',
                      node.getAttribute('xlink:href') || '',
                      node.getAttribute('aria-label') || '',
                      node.getAttribute('title') || '',
                      node.getAttribute('alt') || '',
                    ].join(' ')).join(' ').toLowerCase();
                    const symbolText = text(box);
                    const suit = [
                      ['hearts', '♥', 'heart'],
                      ['diamonds', '♦', 'diamond'],
                      ['clubs', '♣', 'club'],
                      ['spades', '♠', 'spade'],
                    ].find(([plural, glyph, singular]) =>
                      new RegExp('(?:^|[^a-z])' + singular + 's?(?:$|[^a-z])').test(cardMeta)
                      || symbolText.includes(glyph))?.[0] || '';
                    if (suit) suitCount += 1;
                    if (validRank(rank) && suit) cards.push({position: boxIndex + 1, rank, suit});
                    else pending += 1;
                  }
                  // With a Player-only strategy, a two-card Player total 6-9
                  // always stands. For totals 0-5, the Banker may have a
                  // natural 8/9 and prevent the third Player card. Only then
                  // inspect the FIRST TWO Banker ranks; never read its suits,
                  // third card or final outcome on this fast path.
                  const firstTwoPlayer = cards.length === 2 &&
                    cards[0]?.position === 1 && cards[1]?.position === 2;
                  const cardPoints = value => {
                    const rank = String(value || '').toUpperCase();
                    return rank === 'A' ? 1 : /^(10|J|Q|K)$/.test(rank) ? 0
                      : /^[2-9]$/.test(rank) ? Number(rank) : null;
                  };
                  const playerPoints = firstTwoPlayer
                    ? cards.slice(0, 2).map(card => cardPoints(card.rank)) : [];
                  const playerTotal = playerPoints.length === 2
                    && playerPoints.every(value => value !== null)
                    ? (playerPoints[0] + playerPoints[1]) % 10 : null;
                  const needBankerNatural = playerOnly && playerTotal !== null
                    && playerTotal <= 5;
                  const bankerSide = (!playerOnly || needBankerNatural)
                    ? wrappers.find(side => [...side.querySelectorAll('.baccarat-player__name')]
                        .some(node => visible(node) && text(node).toLocaleLowerCase() === bankerName))
                    : null;
                  const bankerContainer = [...(bankerSide?.querySelectorAll('.baccarat-player__cards') || [])].find(visible) || null;
                  const bankerBoxes = [...((bankerContainer || bankerSide)?.querySelectorAll('.baccarat-player__card-box') || [])]
                    .filter(visible);
                  const bankerRankBoxes = playerOnly ? bankerBoxes.slice(0, 2) : bankerBoxes;
                  const banker_ranks = bankerRankBoxes.map(box => {
                    const nodes = [
                      box,
                      ...box.querySelectorAll('.baccarat-card__rank, [data-rank], [class*="card__value"], [class*="card-rank"]'),
                      ...box.querySelectorAll('*'),
                    ];
                    const node = nodes.find(node => visible(node) &&
                      (node.children.length === 0 || node.hasAttribute('data-rank')) &&
                      /^(?:A|[2-9]|10|J|Q|K)$/.test((node.getAttribute('data-rank') || text(node)).toUpperCase()));
                    return (node?.getAttribute('data-rank') || text(node)).toUpperCase();
                  });
                  const banker_initial_ranks = banker_ranks.slice(0, 2);
                  // The exact visible turn label is additional evidence, not a substitute
                  // for the deterministic draw rule or proof of a card face.
                  const banker_turn = Boolean(playerSide && bankerSide &&
                    [...document.querySelectorAll('body *')].some(node =>
                      node.children.length === 0 && visible(node) &&
                      /^(?:ход банкира|banker(?:'s)? turn)$/i.test(text(node))));
                  const banker_cards = [];
                  let banker_pending_card_slots = 0;
                  for (const [index, box] of (playerOnly ? [] : bankerBoxes).entries()) {
                    const rank = banker_ranks[index];
                    // Ignore hidden backs of cards during Banker card flips.
                    const metadata = [box, ...box.querySelectorAll('*')].filter(visible).map(node => [
                      node.getAttribute('class') || '', node.getAttribute('data-v-ico') || '',
                      node.getAttribute('data-suit') || '', node.getAttribute('href') || '',
                      node.getAttribute('xlink:href') || '',
                      node.getAttribute('aria-label') || '',
                      node.getAttribute('title') || '',
                      node.getAttribute('alt') || '',
                      node.children.length === 0 ? text(node) : '',
                    ].join(' ')).join(' ').toLowerCase();
                    const suit = [
                      ['hearts', '♥', 'heart'], ['diamonds', '♦', 'diamond'],
                      ['clubs', '♣', 'club'], ['spades', '♠', 'spade'],
                    ].find(([plural, glyph, singular]) =>
                      new RegExp('(?:^|[^a-z])' + singular + 's?(?:$|[^a-z])').test(metadata)
                      || metadata.includes(glyph))?.[0] || '';
                    if (rank && suit) banker_cards.push({position: index + 1, rank, suit});
                    else banker_pending_card_slots += 1;
                  }
                  const timerLabels = [...document.querySelectorAll('.ui-game-timer__label')]
                    .filter(visible).map(text).filter(value => /^\d{1,2}:\d{2}$/.test(value));
                  const statusTexts = [...document.querySelectorAll('.scoreboard-header__match-info, .scoreboard-status')]
                    .filter(visible).map(text).filter(Boolean);
                  let finishFlag = null;
                  try {
                    finishFlag = [...new Set([...document.querySelectorAll('.ui-caption--size-xl.ui-caption--weight-700'),
                      ...document.querySelectorAll(finishSelector)])].find(exactFinish) || null;
                  } catch (_) {}
                  // The current Baccarat skin announces the *result* with
                  // <span class="... baccarat-panel__caption">Победа</span>
                  // (or Ничья), not "Игра завершена". Only trust a visible
                  // Baccarat result badge in the SAME frame as Player cards.
                  // The site may display "Победа"/"Ничья" for only one
                  // render frame, between our Playwright polls. Keep the
                  // observed terminal caption in THIS page until navigation.
                  // Never synthesize a result from a timer or card count.
                  const isBaccaratOutcome = value =>
                    /^(?:победа(?:\s*:\s*(?:игрок|банкир|player|banker))?|ничья)$/i.test(value);
                  const scanOutcome = () => [...document.querySelectorAll('.baccarat-panel__caption')]
                    .find(node => visible(node) && isBaccaratOutcome(text(node))) || null;
                  const latch = window.__bakkaraOutcomeLatch || (
                    window.__bakkaraOutcomeLatch = {text: '', observer: null});
                  const outcomeFlag = scanOutcome();
                  if (outcomeFlag) latch.text = text(outcomeFlag);
                  if (!latch.observer && document.documentElement) {
                    const captureResult = () => {
                      const node = scanOutcome();
                      if (node) latch.text = text(node);
                    };
                    latch.observer = new MutationObserver(captureResult);
                    latch.observer.observe(document.documentElement, {
                      childList: true, subtree: true, characterData: true,
                      attributes: true, attributeFilter: ['class', 'style'],
                    });
                  }
                  const outcomeLabel = (outcomeFlag ? text(outcomeFlag) : latch.text) || '';
                  const finished = Boolean(finishFlag || outcomeLabel);
                  // An expired match can replace the Baccarat widget with an
                  // unavailable-event screen. Distinguish that from a game
                  // whose cards are still loading.
                  const expiredScreen = !playerSide && /событие\s+завершено/i
                    .test(document.body?.innerText || '');
                  const finishLabel = finishFlag ? text(finishFlag) : outcomeLabel;
                  const relevant = playerSide || finishFlag || outcomeFlag ||
                    [...document.querySelectorAll('.scoreboard-header__match-info, .ui-game-timer__label, .scoreboard-status')].find(visible);
                  const cardSlotEvidence = boxes.map(box => ({
                    text: text(box).slice(0, 80),
                    html: (box.outerHTML || '').slice(0, 700),
                  }));
                  return {
                    url: location.href,
                    captured_at_ms: performance.now(),
                    counts: {
                      baccarat_player_wrappers: wrappers.length,
                      baccarat_player_confirmed_wrappers: wrappers.filter(side => side.matches('.baccarat-player.baccarat__player')).length,
                      baccarat_player_name_nodes: names.length,
                      player_names: names.filter(item => item.text.toLocaleLowerCase() === playerName).length,
                      banker_names: names.filter(item => item.text.toLocaleLowerCase() === bankerName).length,
                      player_fields: playerSides.length,
                      player_cards_containers: playerSides.filter(side => [...side.querySelectorAll('.baccarat-player__cards')].some(visible)).length,
                      player_card_boxes: boxes.length,
                      player_card_ranks: rankCount,
                      player_card_suits: suitCount
                    },
                    banker_initial_ranks, banker_ranks, banker_cards, banker_turn,
                    banker_card_boxes: bankerBoxes.length, banker_pending_card_slots,
                    banker_slot_evidence: bankerBoxes.map(box => ({
                      text: text(box).slice(0, 80),
                      html: (box.outerHTML || '').slice(0, 700),
                    })),
                    player_score_text: text(playerSide?.querySelector('.baccarat-player__number')),
                    banker_score_text: text(bankerSide?.querySelector('.baccarat-player__number')),
                    cards, pending_card_slots: pending, status_texts: statusTexts,
                    card_slot_evidence: pending ? cardSlotEvidence : [],
                    round_timer_text: timerLabels[0] || '',
                    finished, finish_flag_text: finishLabel,
                    baccarat_result_visible: Boolean(outcomeLabel),
                    expired_screen: expiredScreen,
                    fragment: relevant ? (relevant.outerHTML || '').slice(0, 3500) : ''
                  };
                }""", {"playerName": player_name.strip().casefold(),
                       "bankerName": banker_name.strip().casefold(),
                       "playerOnly": player_only,
                       "finishSelector": settings.round_finished_selector,
                       "finishText": "Игра завершена"})
                frames.append(result)
            except Exception as exc:
                frames.append({"url": frame.url, "error": f"{type(exc).__name__}: {str(exc)[:200]}", "counts": {}})

        count_names = (
            "baccarat_player_wrappers", "baccarat_player_confirmed_wrappers", "baccarat_player_name_nodes", "player_names", "banker_names",
            "player_fields", "player_cards_containers", "player_card_boxes", "player_card_ranks", "player_card_suits",
        )
        totals = {name: sum(frame.get("counts", {}).get(name, 0) for frame in frames) for name in count_names}
        player_frames = [frame for frame in frames if frame.get("counts", {}).get("player_fields")]
        banker_frames = [frame for frame in frames if frame.get("counts", {}).get("banker_names")]
        # Keep each atomic frame intact. On a finished game the Player widget
        # can disappear before the Banker result is displayed. Use Banker-only
        # data then, but never merge Player and Banker from different frames.
        if player_frames:
            data_frame = max(player_frames, key=lambda frame: (
                frame.get("counts", {}).get("player_card_boxes", 0),
                frame.get("counts", {}).get("player_card_ranks", 0)
                + frame.get("counts", {}).get("player_card_suits", 0),
                frame.get("captured_at_ms", 0),
            ))
        else:
            data_frame = max(banker_frames, key=lambda frame: (
                len(frame.get("banker_cards") or []),
                frame.get("banker_card_boxes", 0),
                frame.get("captured_at_ms", 0),
            ), default=None)
        diagnostic_frame = data_frame or next((frame for frame in frames if frame.get("fragment")), None)
        selected_counts = (data_frame or {}).get("counts", {})
        if not selected_counts.get("player_fields"):
            cause = "Player wrapper .baccarat-player с именем Игрок отсутствует во всех доступных документах/frame."
        elif not selected_counts.get("player_cards_containers"):
            cause = "Player wrapper найден, но контейнер .baccarat-player__cards отсутствует."
        elif not selected_counts.get("player_card_boxes"):
            cause = "Player-контейнер найден, но .baccarat-player__card-box отсутствует; данных карты в DOM нет."
        elif (data_frame or {}).get("pending_card_slots", 0):
            cause = "Найдены card-box, но в некоторых отсутствует ранг или масть; снимок неполный."
        else:
            cause = "Player wrapper, контейнер и DOM-данные карт найдены."
        return {
            "url": page.url,
            "frame_count": len(frames),
            "iframe_count": max(0, len(frames) - 1),
            "frames": frames,
            "counts": {**selected_counts, "frame_totals": totals,
                       "snapshot_frame_url": (data_frame or {}).get("url", "")},
            "cards": (data_frame or {}).get("cards", []),
            "pending_card_slots": (data_frame or {}).get("pending_card_slots", 0),
            "banker_initial_ranks": (data_frame or {}).get("banker_initial_ranks", []),
            "banker_turn": bool((data_frame or {}).get("banker_turn")),
            "banker_ranks": (data_frame or {}).get("banker_ranks", []),
            "banker_cards": (data_frame or {}).get("banker_cards", []),
            "banker_card_boxes": (data_frame or {}).get("banker_card_boxes", 0),
            "banker_pending_card_slots": (data_frame or {}).get("banker_pending_card_slots", 0),
            "banker_slot_evidence": (data_frame or {}).get("banker_slot_evidence", []),
            "player_score_text": (data_frame or {}).get("player_score_text", ""),
            "banker_score_text": (data_frame or {}).get("banker_score_text", ""),
            "snapshot_captured_at_ms": (data_frame or {}).get("captured_at_ms"),
            "round_timer_text": next((frame["round_timer_text"] for frame in frames
                                      if frame.get("round_timer_text")), ""),
            "finished": any(frame.get("finished", False) for frame in frames),
            "baccarat_result_visible": any(frame.get("baccarat_result_visible", False) for frame in frames),
            "expired_screen": any(frame.get("expired_screen", False) for frame in frames),
            "finish_flag_text": next((frame.get("finish_flag_text", "") for frame in frames if frame.get("finished")), ""),
            "status_text": " ".join(dict.fromkeys(text for frame in frames for text in frame.get("status_texts", []))),
            "dom_fragment": (diagnostic_frame or {}).get("fragment", ""),
            "cause": cause,
            "card_slot_evidence": (data_frame or {}).get("card_slot_evidence", []),
        }

    async def _probe_observation_auth_locked(self) -> bool:
        """Recheck immediately before navigation so explicit logout is never bypassed."""
        previous = self.authorization
        try:
            result, diagnostic = await self._is_authorized()
        except Exception as exc:
            result, diagnostic = "CHECK_ERROR", f"Не удалось перепроверить авторизацию перед переходом ({type(exc).__name__})."
        self.authorization = result
        self.diagnostic = diagnostic
        if result == "AUTHORIZED":
            self.status = "AUTHORIZED"
        elif result == "TEMPORARILY_UNCONFIRMED":
            self.status = "AUTH_TEMPORARY"
            if previous != result:
                self.event("WARNING", "Маркер входа временно отсутствует; продолжается только чтение доступной страницы.")
        elif result == "ACCESS_DENIED":
            self.status = "ACCESS_DENIED"
            self.observation_status = "ACCESS_DENIED"
            self.observation_diagnostic = "Доступ запрещён сайтом; игровое поле недоступно."
            if previous != result:
                self.event("ERROR", self.observation_diagnostic)
        elif result == "AUTH_LOST":
            self.status = "AUTH_LOST"
            self.observation_status = "AUTH_LOST"
            self.observation_diagnostic = "Обнаружена явная форма входа; навигация наблюдателя остановлена."
            if previous != result:
                self.event("WARNING", self.observation_diagnostic)
        else:
            self.status = "AUTH_CHECK_ERROR"
            self.observation_status = "AUTH_CHECK_ERROR"
            self.observation_diagnostic = "Не удалось проверить вход перед переходом; навигация приостановлена."
            if previous != result:
                self.event("WARNING", self.observation_diagnostic)
        return authorization_allows_observation(result)

    async def _observe_iteration_legacy(self, processed_ids: set[str], retry_after: dict[str, float]) -> None:
        """Legacy implementation retained temporarily while the queue scheduler is introduced."""
        assert self.page is not None
        self.observation_phase = "загрузка списка игр"
        async with self.page_lock:
            if not await self._probe_observation_auth_locked():
                return
            await self.page.goto(settings.game_list_url, wait_until="domcontentloaded", timeout=30_000)
            if not await self._probe_observation_auth_locked():
                return
            await self.page.locator("li.dashboard-champ-body").first.wait_for(timeout=15_000)
            try:
                await self.page.wait_for_function(
                    "() => document.querySelectorAll('li.dashboard-champ-body .dashboard-champ-body__games li.dashboard-game, li.dashboard-champ-body .dashboard-champ-body__games .dashboard-game-block.dashboard-game__block').length > 0",
                    timeout=7_000,
                )
            except PlaywrightTimeoutError:
                pass
            sections = await self.page.locator("li.dashboard-champ-body").evaluate_all(
                "nodes => nodes.map(node => node.outerHTML)"
            )
            base_url = self.page.url

        games = parse_game_list_html(
            "\n".join(sections), base_url, settings.player_name_text, settings.banker_name_text
        )
        # The live list can render row shells before its round labels. Re-read the
        # same rows and merge only by their URL-derived game IDs; never guess a value.
        for _ in range(2):
            if not any(not item.round_number for item in games):
                break
            await asyncio.sleep(0.35)
            async with self.page_lock:
                if self.page is None or self.page.is_closed():
                    break
                try:
                    fresh_sections = await self.page.locator("li.dashboard-champ-body").evaluate_all(
                        "nodes => nodes.map(node => node.outerHTML)"
                    )
                    fresh_base_url = self.page.url
                except Exception:
                    fresh_sections, fresh_base_url = [], base_url
            if not fresh_sections:
                continue
            fresh_games = parse_game_list_html(
                "\n".join(fresh_sections), fresh_base_url,
                settings.player_name_text, settings.banker_name_text
            )
            fresh_by_id = {item.game_id: item for item in fresh_games}
            for item in games:
                newer = fresh_by_id.get(item.game_id)
                if newer:
                    item.position = newer.position
                    item.round_number = newer.round_number or item.round_number
                    item.round_number_diagnostic = newer.round_number_diagnostic
                    item.time = newer.time or item.time
                    if newer.status_text:
                        item.status = newer.status
                        item.status_text = newer.status_text
                    item.player_score = newer.player_score or item.player_score
                    item.banker_score = newer.banker_score or item.banker_score
        now = asyncio.get_running_loop().time()
        deferred = {game_id for game_id, due in retry_after.items() if due > now}
        unavailable = processed_ids | deferred
        pending_targets = self.store.pending_prediction_targets()
        self.game_diagnostics = []
        for game in games:
            if game.game_id in pending_targets:
                reason = "Целевая раздача связана с ожидающим прогнозом — открываем для точной проверки карт."
            elif game.status == "Завершена":
                reason = "Игра помечена завершённой в списке — пропускаем, не открывая."
            elif game.game_id in processed_ids:
                reason = "ID уже сохранён как завершённый в истории — повторно не открываем."
            elif game.game_id in deferred:
                reason = "Повторная проверка отложена после временной ошибки или тайм-аута."
            else:
                reason = "Подходящая незавершённая игра."
            if not game.round_number:
                reason += f" {game.round_number_diagnostic}"
            self.game_diagnostics.append({
                "game_id": game.game_id,
                "url": game.url,
                "position": str(game.position + 1),
                "time": game.time or "не указан",
                "site_status": game.status,
                "score": f"{game.player_score or '—'} : {game.banker_score or '—'}",
                "reason": reason,
            })

        signature = tuple((game.game_id, game.status, game.player_score, game.banker_score) for game in games)
        if signature != self._last_no_game_signature:
            finished_count = sum(game.status == "Завершена" for game in games)
            self.event("INFO", f"В списке баккары найдено игр: {len(games)}; завершённых строк пропускаем: {finished_count}.")
            self._last_no_game_signature = signature

        game = choose_next_game(games, unavailable, inspect_ids=pending_targets)
        if game is None:
            source_id = getattr(self, "_active_chain_source_id", None)
            missed = next((item for item in games if item.game_id not in processed_ids
                           and item.game_id not in pending_targets
                           and (is_finished_status(item.status_text) or item.game_id in deferred)), None)
            if source_id and missed:
                self.store.record_unresolved_transition(
                    source_id, "Следующая игра была пропущена или отложена; активная цепочка прогноза прервана."
                )
                self._active_chain_source_id = None
                self.event("WARNING", "Цепочка прогноза прервана: между наблюдениями обнаружена пропущенная игра.")
            self.observation_status = "WAITING_FOR_GAME"
            self.observation_diagnostic = (
                "Подходящих новых игр пока нет. Обновляем список и ждём."
                if games else "Игровые строки баккары пока не найдены. Обновляем список и ждём."
            )
            await asyncio.sleep(max(settings.observation_poll_seconds, 0.5))
            return

        source_id = getattr(self, "_active_chain_source_id", None)
        if source_id:
            missed_before_target = next((item for item in games
                if item.position < game.position and item.game_id not in processed_ids
                and item.game_id not in pending_targets
                and (is_finished_status(item.status_text) or item.game_id in deferred)), None)
            if missed_before_target:
                self.store.record_unresolved_transition(
                    source_id, "Перед выбранной игрой обнаружена пропущенная раздача; прогноз не переносится."
                )
                self.event("WARNING", "Цепочка прогноза прервана: обнаружена завершённая игра, которую сканер пропустил.")
            else:
                transition = self.store.link_active_transition(source_id, game)
                if transition:
                    self.event("INFO" if transition["prediction_result"] == "PENDING" else "WARNING",
                               f"Прогноз связан с выбранной игрой {game.game_id}: {transition['prediction_result']}.")
                else:
                    self.store.record_unresolved_transition(
                        source_id, "Не удалось однозначно связать прогноз со следующей выбранной игрой."
                    )
                    self.event("WARNING", "Цепочка прогноза прервана: следующая игра не определена однозначно.")
            self._active_chain_source_id = None

        try:
            existing = self.store.get(game.game_id)
        except Exception:
            existing = None
            log.exception("Не удалось прочитать историю для игры %s.", game.game_id)
        previous_cards = [
            {**card, "position": card.get("position", index + 1)}
            for index, card in enumerate((existing or {}).get("cards", []))
        ]
        self.current_observation = {
            "game_id": game.game_id,
            "url": game.url,
            "position": game.position + 1,
            "round_number": game.round_number,
            "round_number_diagnostic": game.round_number_diagnostic,
            "time": game.time,
            "site_status": game.status,
            "status_text": game.status_text,
            "player_score": game.player_score,
            "banker_score": game.banker_score,
            "cards": previous_cards,
            "cards_count": len(previous_cards),
            "pending_card_slots": 0,
            "scan_result": "SCANNING",
            "finished_confirmed": False,
            "final_snapshot_reverified": None,
            "reason": "Открываем первую сверху незавершённую игру.",
            "diagnostics": None,
        }
        self.state_version = getattr(self, "state_version", 0) + 1
        self.observation_status = "WAITING_FOR_GAME"
        self.observation_diagnostic = (
            f"Выбрана игра ID {game.game_id}, раздача {game.round_number or 'не указана'}, "
            f"позиция {game.position + 1}; переходим по фактическому URL."
        )
        self.event(
            "INFO",
            f"Выбрана первая сверху незавершённая игра: ID {game.game_id}, "
            f"раздача {game.round_number or 'не указана'}, таймер {game.time or 'не указан'}.",
        )
        if not game.round_number:
            self.event("WARNING", f"Round number was not found for game {game.game_id}; saving it as empty.")
        await self._scan_selected_game(game, previous_cards, processed_ids, retry_after)

    async def _observe_iteration(self, processed_ids: set[str], retry_after: dict[str, float]) -> None:
        """Observe the immediate next cached round, else refresh the live list."""
        assert self.page is not None
        loop = asyncio.get_running_loop()
        # The live list already advertises future rounds with concrete IDs and
        # URLs. After N is saved, open that known N+1 directly instead of
        # navigating to the list, waiting for hydration, and opening N+1.
        # A missing, stale, or ambiguous next round falls back to the list.
        if not LEGACY_NEXT_GAME_MODE:
            deferred = {gid for gid, due in retry_after.items() if due > loop.time()}
            next_game = pop_prefetched_successor(
                getattr(self, "_prefetched_rounds", {}),
                getattr(self, "_last_selected_round_number", None),
                set(processed_ids) | deferred,
            )
            if next_game is not None:
                cached_at = getattr(self, "_prefetched_at", None)
                remaining = list_timer_seconds(next_game.time)
                stale_window = bool(
                    hasattr(self, "live_bets")
                    and self.live_bets.snapshot()["mode"] == "LIVE"
                    and (cached_at is None or remaining is None
                         or loop.time() - cached_at >= remaining)
                )
                self._stale_cached_game_id = next_game.game_id if stale_window else None
                self._game_timer_observed_at = cached_at
                self.event(
                    "INFO", f"Быстрый переход к раздаче №{next_game.round_number} "
                    f"по ранее подтверждённому URL (ID {next_game.game_id}); "
                    "без повторной загрузки списка."
                )
                if stale_window:
                    self.event("INFO", f"Раздача №{next_game.round_number}: таймер списка "
                               "устарел; URL используем только для перехода, "
                               "актуальность окна ставки проверим на странице.")
                try:
                    await self._begin_selected_game(next_game, processed_ids, retry_after,
                                                    selected_from_cache=True)
                finally:
                    self._stale_cached_game_id = None
                return
        # A queue can become stale while the chosen row starts or finishes.
        # Always rebuild from the live list on every selection pass.
        self._stale_cached_game_id = None
        self._queued_games = []
        all_games: list[Game] = []
        # Ignore old next-game links: only the numbered N-18 engine
        # calculates real forecast statuses after the 20-hand warm-up.
        pending_targets = (await asyncio.to_thread(self.store.pending_prediction_targets)
                           if LEGACY_NEXT_GAME_MODE else set())
        if not LEGACY_NEXT_GAME_MODE:
            self._active_chain_source_id = None
        for target_id in pending_targets & processed_ids:
            await asyncio.to_thread(self.store.refresh_prediction_target, target_id)
        if pending_targets & processed_ids:
            pending_targets = await asyncio.to_thread(self.store.pending_prediction_targets)
        self.observation_phase = "загрузка списка игр"
        list_started = loop.time()
        async with self.page_lock:
            if not await self._probe_observation_auth_locked():
                return
            # Stay on the already-open live list: navigating on each poll
            # restarts the site's loading skeleton and often prevents the
            # countdown/status widgets from finishing hydration.
            current_path = urlparse(self.page.url).path.rstrip("/")
            wanted_path = urlparse(settings.game_list_url).path.rstrip("/")
            if current_path != wanted_path:
                await self.page.goto(settings.game_list_url, wait_until="domcontentloaded", timeout=30_000)
            await self.page.locator("li.dashboard-champ-body").first.wait_for(timeout=6_000)
            try:
                await self.page.wait_for_function(
                    """() => {
                      const blocks = [...document.querySelectorAll(
                        '.dashboard-game-block.dashboard-game__block'
                      )];
                      if (!blocks.length) {
                        return document.querySelectorAll('.dashboard-game-block__link[href]').length > 0;
                      }
                      return blocks.some(block => {
                        const node = block.querySelector('.dashboard-game-info__additional-info');
                        return /^\\d+$/.test(node?.textContent?.trim() || '');
                      });
                    }""",
                    timeout=3_000,
                )
            except PlaywrightTimeoutError:
                pass
            all_games = await self._read_game_list_snapshot()
        for _attempt in range(3):
            if all(item.round_number for item in all_games):
                break
            await asyncio.sleep(min(max(settings.card_poll_seconds, 0.1), 0.25))
            async with self.page_lock:
                try:
                    fresh_games = await self._read_game_list_snapshot()
                except Exception:
                    fresh_games = []
            if fresh_games:
                all_games = fresh_games
        # Persist *all* numbered/listed games, not only successfully scanned
        # cards. UNKNOWN remains a real round occupying its N-18 position.
        await asyncio.to_thread(self.store.register_discovered_games, all_games)
        await asyncio.to_thread(self.store.update_game_list_metadata, all_games)
        still_missing = [item for item in all_games if not item.round_number]
        if still_missing:
            self.event("WARNING", f"Номер не найден в {len(still_missing)} строках списка после атомарных повторов; ID не подставляется.")
        self.event("INFO", f"Список игр прочитан за {(loop.time() - list_started) * 1000:.0f} мс; найдено строк: {len(all_games)}.")

        for item in all_games:
            self._set_lifecycle_state(item.game_id, "DISCOVERED",
                                      f"dom_position={item.position + 1} round_number={item.round_number or 'unknown'}")

        now = loop.time()
        deferred = {game_id for game_id, due in retry_after.items() if due > now}
        self.game_diagnostics = []
        for item in all_games:
            state = classify_game(item)
            if item.game_id in processed_ids:
                reason = "Окончательный набор уже сохранён; повторно не открываем."
            elif item.game_id in deferred:
                reason = "Повторная проверка отложена после временной ошибки или тайм-аута."
            elif not item.round_number:
                reason = "Номер игры неизвестен: не можем связать раздачу с циклом; повторим DOM."
            elif state == "FINISHED":
                reason = "Игра завершена, но карты не сохранены: проверим страницу для восстановления."
            elif state == "STARTED":
                reason = "Игра уже началась: откроем и проверим карты Игрока."
            elif state == "UPCOMING":
                reason = f"Игра ожидается, обратный отсчёт {item.time or 'не виден'}: откроем и проверим карты."
            else:
                reason = "Состояние UNKNOWN: URL и номер есть, откроем игру для чтения карт."
            if not item.round_number:
                reason += f" {item.round_number_diagnostic}"
            self.game_diagnostics.append({
                "game_id": item.game_id, "url": item.url, "position": str(item.position + 1),
                "round_number": item.round_number or None,
                "time": item.time or "не указан", "site_status": item.status,
                "status_text": item.status_text,
                "state": state, "timer_evidence": item.timer_evidence,
                "status_evidence": item.state_evidence,
                "is_countdown_to_start": item.is_countdown_to_start,
                "upcoming_by_sequence": item.upcoming_by_sequence,
                "score": f"{item.player_score or '—'} : {item.banker_score or '—'}", "reason": reason,
            })
            # UNKNOWN/STARTED is not evidence of a missing game. Keep its
            # incoming forecast pending until the actual Player cards are read.

        signature = tuple((item.game_id, classify_game(item), item.round_number,
                           item.player_score, item.banker_score, item.url) for item in all_games)
        if signature != getattr(self, "_last_no_game_signature", None):
            self.event("INFO", f"Сканирование списка: найдено {len(all_games)} игр.")
            self._log_game_list_snapshot(all_games)
            for item in all_games:
                state = classify_game(item)
                if state == "FINISHED":
                    summary = "завершена — попытаемся восстановить карты"
                elif state == "STARTED":
                    summary = "уже началась — читаем карты"
                elif state == "UPCOMING":
                    summary = f"ожидается, {item.time or 'без таймера'}"
                else:
                    summary = "UNKNOWN — не блокирует наблюдение, попробуем открыть игру"
                self.event("INFO", f"Раздача № {item.round_number or 'не указана'}: {summary}.")
            self._last_no_game_signature = signature

        choose_started = loop.time()
        excluded_ids = set(processed_ids) | deferred
        invalidated_ids: set[str] = set()
        game: Game | None = None
        while True:
            candidate = choose_observation_game(
                all_games, excluded_ids | invalidated_ids,
                after_round=getattr(self, "_last_selected_round_number", None),
                prefer_betting_window=(hasattr(self, "live_bets")
                                       and self.live_bets.snapshot()["mode"] == "LIVE"))
            if candidate is None:
                break
            async with self.page_lock:
                fresh_games = await self._read_game_list_snapshot()
            await asyncio.to_thread(self.store.register_discovered_games, fresh_games)
            await asyncio.to_thread(self.store.update_game_list_metadata, fresh_games)
            observed = next((item for item in fresh_games if item.game_id == candidate.game_id), None)
            if (observed is not None and observed.url == candidate.url
                    and observed.round_number == candidate.round_number
                    and observed.game_id == candidate.game_id):
                game = observed
                all_games = fresh_games
                break
            self.event(
                "WARNING",
                f"Раздача № {candidate.round_number or 'не указана'} изменилась перед открытием "
                f"(состояние {classify_game(observed) if observed else 'строка отсутствует'}); пропускаем и перечитываем список.",
            )
            invalidated_ids.add(candidate.game_id)
            all_games = fresh_games
            for target_id in pending_targets & invalidated_ids:
                await asyncio.to_thread(
                    self.store.break_incoming_transition, target_id,
                    "Целевая игра изменила состояние до открытия; прогнозная цепочка прервана.",
                )
        self.event("INFO", f"Проверка кандидата завершена за {(loop.time()-choose_started)*1000:.1f} мс.")
        # Use the most recent LIST snapshot (including the candidate reread)
        # for future direct hand-offs; never cache a guessed round or URL.
        self._prefetched_rounds = prefetched_round_urls(all_games)
        self._prefetched_at = loop.time()
        recovering_old_game = False
        if game is None and getattr(self, "_last_selected_round_number", None) is None:
            # Older URLs must never block the physical next round after a
            # selected game. Recover old pages only before the live observer
            # has established its first sequential round.
            archived = await asyncio.to_thread(self.store.recoverable_games)
            visible_ids = {item.game_id for item in all_games}
            game = next((item for item in archived
                         if item.game_id not in visible_ids
                         and item.game_id not in excluded_ids), None)
            if game:
                recovering_old_game = True
                self.event("INFO", f"Восстанавливаем карты раздачи № "
                           f"{game.round_number or game.game_id} по сохранённому URL.")
        if game is None:
            self._queued_games = []
            self.observation_status = "WAITING_FOR_GAME"
            self.observation_diagnostic = ("Все доступные раздачи обработаны или ожидают повторной проверки; продолжаем наблюдение."
                                           if all_games else "Игры ещё загружаются; продолжаем наблюдение.")
            if all_games and signature != getattr(self, "_last_no_game_wait_signature", None):
                self.event("INFO", "Нет новых доступных игр; продолжаем проверять список без остановки.")
                self._last_no_game_wait_signature = signature
            await asyncio.sleep(max(settings.observation_poll_seconds, 0.25))
            return
        # Historical recovery is not the following live round. Do not attach
        # it to the legacy next-game forecast chain.
        source_id = (None if recovering_old_game or not LEGACY_NEXT_GAME_MODE else
                     getattr(self, "_active_chain_source_id", None))
        if recovering_old_game:
            self._active_chain_source_id = None
        origin_source_id = source_id
        if source_id:
            source_record = await asyncio.to_thread(self.store.get, source_id)
            source_text = str((source_record or {}).get("round_number") or "")
            target_text = game.round_number.strip()
            source_round = int(source_text) if source_text.isdigit() else None
            target_round = int(target_text) if target_text.isdigit() else None
            if source_round is not None and target_round is not None and target_round > source_round + 1:
                expected = str(source_round + 1)
                await asyncio.to_thread(self.store.record_unresolved_transition, source_id,
                    f"Раздача № {expected} отсутствует среди UPCOMING-игр; цепочка прогноза закрыта.")
                self.event("WARNING", f"Пропуск № {expected}: нет доступной игры до начала; прогноз через неё не переносится.")
                self._active_chain_source_id = None
                source_id = None
            if source_id:
                transition = await asyncio.to_thread(self.store.link_active_transition, source_id, game)
                if transition:
                    self.event("INFO" if transition["prediction_result"] == "PENDING" else "WARNING",
                               f"Прогноз связан с раздачей № {game.round_number or game.game_id}: {transition['prediction_result']}.")
                else:
                    await asyncio.to_thread(self.store.record_unresolved_transition, source_id,
                        "Не удалось связать прогноз с подтверждённой следующей игрой.")
                    self.event("WARNING", "Цепочка прогноза прервана: следующая игра не связана однозначно.")
                self._active_chain_source_id = None

        if origin_source_id and origin_source_id != game.game_id:
            self._set_lifecycle_state(origin_source_id, "NEXT_GAME", f"target_game_id={game.game_id}")
        self._game_timer_observed_at = loop.time()
        await self._begin_selected_game(game, processed_ids, retry_after)


    async def _begin_selected_game(
        self, game: Game, processed_ids: set[str], retry_after: dict[str, float],
        *, selected_from_cache: bool = False,
    ) -> None:
        """Initialize exactly the same final-card scanner for slow/fast paths."""
        self._set_lifecycle_state(game.game_id, "SELECTED", f"dom_position={game.position + 1}")
        self.event("INFO", f"ROUND_SELECTED Раздача №{game.round_number or 'неизвестна'}, "
                   f"ID {game.game_id}: позиция {game.position + 1} в списке.")
        existing = await asyncio.to_thread(self.store.get, game.game_id)
        previous_cards = [{**card, "position": card.get("position", index + 1)}
                          for index, card in enumerate((existing or {}).get("cards", []))]
        self.current_observation = {
            "game_id": game.game_id, "url": game.url, "position": game.position + 1,
            "round_number": game.round_number, "round_number_diagnostic": game.round_number_diagnostic,
            "time": game.time, "site_status": game.status, "status_text": game.status_text,
            "player_score": game.player_score, "banker_score": game.banker_score,
            "cards": previous_cards, "cards_count": len(previous_cards), "pending_card_slots": 0,
            "lifecycle_state": "SELECTED",
            "scan_result": "SCANNING", "finished_confirmed": False, "player_hand_final": False,
            "final_snapshot_reverified": None, "reason": "Игра выбрана планировщиком; переходим по URL.",
            "diagnostics": None,
        }
        self.state_version = getattr(self, "state_version", 0) + 1
        self.observation_status = "WAITING_FOR_GAME"
        self.observation_diagnostic = f"Выбрана раздача № {game.round_number or 'не указана'} (ID {game.game_id})."
        self.event("INFO", (
            f"Раздача № {game.round_number or '—'} выбрана по сохранённому URL без списка."
            if selected_from_cache else
            f"Раздача № {game.round_number or '—'} выбрана после повторной проверки перед открытием."
        ))
        if not game.round_number:
            self.event("WARNING", f"Номер раздачи не найден для game_id={game.game_id}; ID не используется вместо номера.")
        if game.round_number.isdecimal():
            self._last_selected_round_number = int(game.round_number)
        await self._scan_selected_game(game, previous_cards, processed_ids, retry_after)

    async def _scan_selected_game_legacy(
        self,
        game: Game,
        previous_cards: list[dict[str, Any]],
        processed_ids: set[str],
        retry_after: dict[str, float],
    ) -> None:
        """Poll one game page until the exact finish text, timeout, access loss, or stop."""
        assert self.page is not None
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        timeout = max(settings.game_finish_timeout_seconds, 1)
        deadline = started_at + timeout
        poll_seconds = max(settings.observation_poll_seconds, 0.25)
        cards = previous_cards
        last_diagnostics: dict[str, Any] | None = None
        last_saved_signature: tuple[Any, ...] | None = None
        self.observation_phase = "переход к выбранной игре"

        try:
            # Persist metadata from the selected list row before page.goto replaces it.
            selection_saved = self._remember_game_scan(
                game, cards, "PARTIAL", "Selected from game list; round and URL saved before navigation.",
                "SCANNING", finished_confirmed=False,
            )
            if not selection_saved:
                raise RuntimeError("Selected game metadata was not persisted before navigation")
            async with self.page_lock:
                if not await self._probe_observation_auth_locked():
                    return
                await self.page.goto(game.url, wait_until="domcontentloaded", timeout=20_000)
                expected_path = urlparse(game.url).path.rstrip("/")
                actual_path = urlparse(self.page.url).path.rstrip("/")
                if actual_path != expected_path:
                    raise RuntimeError(f"После перехода открыт неожиданный URL: {self.page.url}")
                if not await self._probe_observation_auth_locked():
                    return

            self.event("INFO", f"Открыта страница игры {game.game_id}; ожидаем игровое поле и точный флаг завершения.")
            initial_wait = min(max(settings.game_page_wait_seconds, 0), max(deadline - loop.time(), 0))
            if initial_wait:
                await asyncio.sleep(initial_wait)
            while loop.time() < deadline:
                async with self.page_lock:
                    if not await self._probe_observation_auth_locked():
                        return
                    diagnostics = await self._inspect_game_dom(settings.player_name_text, settings.banker_name_text)
                    finish_seen = bool(diagnostics.get("finished"))
                    if finish_seen:
                        first_finish_text = diagnostics.get("finish_flag_text", "Игра завершена")
                        final_diagnostics = await self._inspect_game_dom(settings.player_name_text, settings.banker_name_text)
                        final_diagnostics["finish_flag_seen_on_final_read"] = bool(final_diagnostics.get("finished"))
                        final_diagnostics["finished"] = True
                        final_diagnostics["finish_flag_text"] = (
                            final_diagnostics.get("finish_flag_text") or first_finish_text
                        )
                        diagnostics = final_diagnostics

                last_diagnostics = diagnostics
                status_text = diagnostics.get("status_text", "")
                page_status = classify_game_status(status_text)
                if page_status != "Не удалось определить":
                    game.status = page_status
                    game.status_text = status_text
                if finish_seen:
                    game.status = "Завершена"

                observed_cards = diagnostics.get("cards", [])
                new_cards = merge_card_snapshots(cards, observed_cards)
                changed_cards = new_cards != cards
                if changed_cards:
                    old_by_position = {card.get("position", i + 1): card for i, card in enumerate(cards)}
                    for index, card in enumerate(new_cards):
                        position = card.get("position", index + 1)
                        if old_by_position.get(position) != card:
                            symbol = self._suit_symbol(card.get("suit", ""))
                            self.event("INFO", f"Карта на позиции {position}: {card.get('rank', '?')} {symbol}.")
                    cards = new_cards

                counts = diagnostics.get("counts", {})
                player_present = counts.get("player_fields", 0) > 0
                container_present = counts.get("player_cards_containers", 0) > 0
                box_count = counts.get("player_card_boxes", 0)
                pending = int(diagnostics.get("pending_card_slots", 0))
                scan_result, completeness = classify_player_scan(
                    player_field_present=player_present,
                    cards_container_present=container_present,
                    card_boxes_count=box_count,
                    cards_count=len(observed_cards),
                    pending_card_slots=pending,
                    finished=finish_seen,
                )
                final_reverified = bool(finish_seen and observed_cards and observed_cards == cards and pending == 0)
                cause = diagnostics.get("cause", "DOM-диагностика недоступна")
                if finish_seen:
                    if scan_result == "CARDS_CONFIRMED" and final_reverified:
                        reason = f"Точный флаг «Игра завершена» найден; финальные карты перечитаны и подтверждены. {cause}"
                    elif cards and not final_reverified:
                        reason = (
                            f"Флаг «Игра завершена» найден, но финальный DOM не подтвердил ранее считанный набор; "
                            f"сохранён последний подтверждённый снимок. {cause}"
                        )
                    else:
                        reason = f"Флаг «Игра завершена» найден, но карты не подтверждены в финальном DOM. {cause}"
                elif not player_present:
                    reason = f"Ожидаем игровое поле Игрока; {cause}"
                elif not container_present or box_count == 0:
                    reason = f"Ожидаем позиции карт в контейнере Игрока; {cause}"
                elif len(cards) == 2 and player_card_count(cards, diagnostics.get("banker_initial_ranks", [])) == 3:
                    reason = "По первым картам Игрока и Банкира обязательна третья карта Игрока; ожидаем её раскрытия."
                elif pending:
                    reason = f"Карты раскрываются: подтверждено {len(observed_cards)}, незаполненных/неподтверждённых позиций {pending}. {cause}"
                else:
                    reason = f"Карты Игрока обновлены ({len(observed_cards)}); ожидаем точный флаг завершения. {cause}"

                previous_current = self.current_observation or {}
                current = dict(previous_current)
                current.update({
                    "game_id": game.game_id,
                    "url": game.url,
                    "position": game.position + 1,
                    "round_number": game.round_number,
                    "round_number_diagnostic": game.round_number_diagnostic,
                    "time": game.time,
                    "site_status": game.status,
                    "status_text": game.status_text,
                    "player_score": game.player_score,
                    "banker_score": game.banker_score,
                    "cards": cards,
                    "cards_count": len(cards),
                    "pending_card_slots": pending,
                    "scan_result": scan_result,
                    "finished_confirmed": finish_seen,
                    "final_snapshot_reverified": final_reverified if finish_seen else None,
                    "reason": reason,
                    "diagnostics": diagnostics,
                })
                if current != previous_current:
                    self.state_version = getattr(self, "state_version", 0) + 1
                self.current_observation = current

                if finish_seen:
                    self.observation_status = "GAME_FINISHED"
                elif not player_present:
                    self.observation_status = "WAITING_FOR_GAME"
                elif not container_present or box_count == 0:
                    self.observation_status = "WAITING_FOR_CARDS"
                elif pending:
                    self.observation_status = "PARTIAL_CARDS"
                elif changed_cards:
                    self.observation_status = "CARDS_DETECTED"
                elif cards:
                    self.observation_status = "WAITING_FOR_FINISH"
                else:
                    self.observation_status = "WAITING_FOR_CARDS"
                self.observation_diagnostic = reason

                card_signature = tuple(
                    (item.get("position"), item.get("rank"), item.get("suit")) for item in cards
                )
                save_signature = (card_signature, pending, scan_result, game.status, finish_seen, reason)
                if save_signature != last_saved_signature:
                    saved = self._remember_game_scan(
                        game,
                        cards,
                        completeness,
                        reason,
                        scan_result,
                        pending,
                        finished_confirmed=finish_seen,
                        diagnostics=diagnostics,
                        final_snapshot_reverified=final_reverified if finish_seen else None,
                    )
                    if saved:
                        last_saved_signature = save_signature
                else:
                    saved = True

                if finish_seen:
                    if saved:
                        processed_ids.add(game.game_id)
                        retry_after.pop(game.game_id, None)
                        completed_record = self.store.get(game.game_id) or {}
                        self._active_chain_source_id = (
                            game.game_id if completed_record.get("calculation_status") == "complete"
                            and completed_record.get("finished_confirmed") else None
                        )
                        self.observation_status = "SAVED"
                        self._last_finalized_at = loop.time()
                        self.observation_diagnostic = (
                            f"Завершение игры подтверждено точным текстом; запись {game.game_id} сохранена в истории."
                            if scan_result == "CARDS_CONFIRMED" and final_reverified
                            else f"Игра завершена и записана как неполная: {game.game_id}. Причина сохранена в истории."
                        )
                        self.event("INFO", f"Обнаружен точный флаг «Игра завершена» для {game.game_id}.")
                        self.event("INFO", f"Результат раздачи {game.game_id} сохранён в истории.")
                        self.event("INFO", "Возвращаемся к списку, чтобы выбрать следующую игру.")
                        await asyncio.sleep(max(poll_seconds, 0.5))
                    else:
                        self._active_chain_source_id = None
                        retry_after[game.game_id] = loop.time() + max(settings.incomplete_retry_seconds, 5)
                        self.observation_status = "ERROR"
                        self.observation_diagnostic = "Флаг завершения найден, но подтверждения записи в истории нет; игра не отмечена обработанной."
                        self.event("ERROR", self.observation_diagnostic)
                    return

                await asyncio.sleep(poll_seconds)

            timeout_reason = (
                f"Точный флаг «Игра завершена» не появился за {timeout:g} секунд; "
                "сохранено только промежуточное наблюдение, переход к следующей игре выполнен по тайм-ауту."
            )
            diagnostics = last_diagnostics or {
                "url": game.url,
                "frame_count": 0,
                "iframe_count": 0,
                "frames": [],
                "counts": {},
                "cards": [],
                "pending_card_slots": 0,
                "finished": False,
                "status_text": "",
                "cause": "Страница не предоставила игровой DOM.",
                "dom_fragment": "",
            }
            counts = diagnostics.get("counts", {})
            observed_cards = diagnostics.get("cards", [])
            pending = int(diagnostics.get("pending_card_slots", 0))
            scan_result, completeness = classify_player_scan(
                player_field_present=counts.get("player_fields", 0) > 0,
                cards_container_present=counts.get("player_cards_containers", 0) > 0,
                card_boxes_count=counts.get("player_card_boxes", 0),
                cards_count=len(observed_cards),
                pending_card_slots=pending,
                finished=False,
            )
            reason = f"{timeout_reason} {diagnostics.get('cause', '')}"
            saved = self._remember_game_scan(
                game, cards, completeness, reason, scan_result, pending,
                finished_confirmed=False, diagnostics=diagnostics,
            )
            retry_after[game.game_id] = loop.time() + max(settings.incomplete_retry_seconds, 5)
            self.observation_status = "INCOMPLETE" if saved else "ERROR"
            self._active_chain_source_id = None
            self.observation_diagnostic = reason if saved else "Не удалось сохранить промежуточную запись после тайм-аута."
            self.event("WARNING", self.observation_diagnostic)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            reason = f"Не удалось завершить наблюдение игры {game.game_id}: {type(exc).__name__}. {str(exc)[:240]}"
            try:
                self._remember_game_scan(
                    game, cards, "PARTIAL", reason, "NAVIGATION_ERROR",
                    int((last_diagnostics or {}).get("pending_card_slots", 0)),
                    finished_confirmed=False, diagnostics=last_diagnostics,
                )
                self.store.break_incoming_transition(
                    game.game_id, "Navigation error; incoming forecast chain has been stopped."
                )
            finally:
                self._active_chain_source_id = None
                retry_after[game.game_id] = loop.time() + max(settings.incomplete_retry_seconds, 5)
                self.observation_status = "RECOVERING"
                self.observation_diagnostic = reason
                self.event("ERROR", reason)
                log.exception("Ошибка наблюдения игры %s (%s).", game.game_id, type(exc).__name__)
    async def _scan_selected_game(
        self,
        game: Game,
        previous_cards: list[dict[str, Any]],
        processed_ids: set[str],
        retry_after: dict[str, float],
    ) -> None:
        """Read cards frequently; finish on a stable three-card hand or a trusted two-card end signal."""
        assert self.page is not None
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        diagnostic_interval = min(max(settings.game_finish_timeout_seconds, 1),
                                  max(getattr(settings, "player_hand_timeout_seconds", 90), 1))
        next_diagnostic_at = started_at + diagnostic_interval
        poll_seconds = min(max(getattr(settings, "card_poll_seconds", 0.15), 0.1), 0.25)
        second_card_only = self._second_card_observation_active()
        engine = getattr(self, "cycle_engine", None)
        marker_session = bool(engine is not None and callable(getattr(engine, "get_strategy", None))
                              and engine.get_strategy().get("active") == STRATEGY_MARKERS)
        marker_probe_done = False
        if second_card_only:
            self.event("INFO", "SECOND_CARD_FAST_PATH: считаем только карты Игрока; "
                       "считывание Банкира, ожидание его результата и отдельная вкладка отключены.")
        cards = previous_cards
        last_diagnostics: dict[str, Any] | None = None
        last_saved_signature: tuple[Any, ...] | None = None
        first_card_at: dict[int, float] = {}
        component_logged = False
        previous_timer_seconds: int | None = None
        countdown_decreased = False
        countdown_zero_since: float | None = None
        countdown_zero_announced = False
        result_end_announced = False
        outcome_first_seen_at: float | None = None
        list_finished = game.status == "Завершена" or is_finished_status(game.status_text)
        # The outer list timer represents time UNTIL kickoff. The old fixed
        # 45-second deadline started on page opening and expired a few seconds
        # after cards appeared, before their final result was announced.
        scan_budget = scan_timeout_budget(game, settings.scan_incomplete_timeout_seconds)
        self.observation_phase = "переход к выбранной игре"

        try:
            selection_saved = await self._remember_game_scan(
                game, cards, "PARTIAL", "Метаданные раунда сохранены до навигации.",
                "SCANNING", finished_confirmed=False,
            )
            if not selection_saved:
                raise RuntimeError("Не удалось сохранить метаданные выбранной игры")

            self._set_lifecycle_state(game.game_id, "OPENING")
            navigation_started = loop.time()
            async with self.page_lock:
                if not await self._probe_observation_auth_locked():
                    return
                await self.page.goto(game.url, wait_until="domcontentloaded", timeout=20_000)
                expected_path = urlparse(game.url).path.rstrip("/")
                actual_path = urlparse(self.page.url).path.rstrip("/")
                if actual_path != expected_path:
                    raise RuntimeError(f"После перехода открыт неожиданный URL: {self.page.url}")
            page_ready_at = loop.time()
            self._set_lifecycle_state(game.game_id, "OBSERVING")
            last_finalized = getattr(self, "_last_finalized_at", None)
            if last_finalized is not None:
                self.event("INFO", f"Переход от ID {getattr(self, '_last_finalized_game_id', 'неизвестен')} "
                    f"до открытия раздачи №{game.round_number}, ID {game.game_id}: "
                    f"{(page_ready_at - last_finalized)*1000:.0f} мс.")
            self.event("INFO", f"Раздача №{game.round_number or game.game_id}, ID {game.game_id}: следующая игра открыта за {(page_ready_at-navigation_started)*1000:.0f} мс; начинаем опрос DOM без стартовой паузы.")
            self.event("INFO", f"NEXT_ROUND_OPENED Раздача №{game.round_number or game.game_id}, "
                       f"ID {game.game_id}: открыта за {(page_ready_at-navigation_started)*1000:.0f} мс.")

            if not marker_session:
                await self._live_before_cards(game)

            while True:
                if getattr(self, "authorization", "AUTHORIZED") == "AUTH_LOST":
                    self._active_chain_source_id = None
                    return
                async with self.page_lock:
                    diagnostics = await self._inspect_game_dom(
                        settings.player_name_text, settings.banker_name_text,
                        **({"player_only": True} if second_card_only else {}))
                    in_page_finished = bool(diagnostics.get("finished"))
                    if in_page_finished:
                        finish_text = diagnostics.get("finish_flag_text") or "Игра завершена"
                        result_visible = bool(diagnostics.get("baccarat_result_visible"))
                        first_read_cards = diagnostics.get("cards", [])
                        reread = await self._inspect_game_dom(
                            settings.player_name_text, settings.banker_name_text,
                            **({"player_only": True} if second_card_only else {}))
                        reread["finish_flag_seen_on_final_read"] = bool(reread.get("finished"))
                        reread["finished"] = True
                        reread["finish_flag_text"] = reread.get("finish_flag_text") or finish_text
                        # The Baccarat result banner may disappear during
                        # the second read. NEVER lose its terminal evidence.
                        reread["baccarat_result_visible"] = (
                            result_visible or bool(reread.get("baccarat_result_visible")))
                        reread["result_cards_first_read"] = first_read_cards
                        # Do not throw away REAL cards in the first DOM
                        # snapshot if Vue removes them for the result overlay
                        # between the two frame reads. Keep that atomic
                        # snapshot; never merge partially revealed ranks from
                        # different physical card sets.
                        second_cards = reread.get("cards", [])
                        if len(first_read_cards) > len(second_cards):
                            retained = {
                                "cards": first_read_cards,
                                "counts": diagnostics.get("counts", {}),
                                "pending_card_slots": diagnostics.get("pending_card_slots", 0),
                                "cause": diagnostics.get("cause", ""),
                                "card_slot_evidence": diagnostics.get("card_slot_evidence", []),
                            }
                            reread.update(retained)
                        diagnostics = reread
                finish_seen = in_page_finished or list_finished
                # A confirmed Baccarat result is an explicit end-of-round
                # signal. It must not wait for the timer to reach zero.
                if in_page_finished and outcome_first_seen_at is None:
                    # Both a Baccarat result and an explicit "Игра завершена"
                    # are reliable terminal evidence. Two-card hands with
                    # a decorative empty third slot must be allowed to
                    # finalize after a stable reread.
                    outcome_first_seen_at = loop.time()
                if outcome_first_seen_at is not None:
                    finish_seen = True
                if diagnostics.get("baccarat_result_visible") and not result_end_announced:
                    result_end_announced = True
                    self.event("INFO", f"Раздача № {game.round_number or game.game_id}: "
                               f"обнаружено «{diagnostics.get('finish_flag_text') or 'Победа'}» — "
                               "ожидаем и перепроверяем окончательные карты Игрока; "
                               "к следующей игре перейдём только после проверки.")
                timer_text = diagnostics.get("round_timer_text", "")
                timer_seconds = parse_round_timer(timer_text)
                if timer_seconds is not None:
                    if (previous_timer_seconds is not None and
                            timer_seconds < previous_timer_seconds and previous_timer_seconds > 0):
                        countdown_decreased = True
                    previous_timer_seconds = timer_seconds
                if timer_seconds == 0 and countdown_decreased:
                    if countdown_zero_since is None:
                        countdown_zero_since = loop.time()
                    if not countdown_zero_announced:
                        countdown_zero_announced = True
                        self.event("INFO", f"Таймер раздачи № {game.round_number or game.game_id} достиг 00:00; "
                                   "проверяем, появилась ли третья карта Игрока.")
                last_diagnostics = diagnostics
                status_text = diagnostics.get("status_text", "")
                page_status = classify_game_status(status_text)
                if page_status != "Не удалось определить":
                    game.status, game.status_text = page_status, status_text
                if finish_seen:
                    game.status = "Завершена"

                observed_cards = diagnostics.get("cards", [])
                merged = merge_card_snapshots(cards, observed_cards)
                changed_cards = merged != cards
                if changed_cards:
                    old_by_position = {card.get("position", index + 1): card for index, card in enumerate(cards)}
                    for index, card in enumerate(merged):
                        position = card.get("position", index + 1)
                        if old_by_position.get(position) != card:
                            self.event("INFO", f"Карта позиции {position}: {card.get('rank', '?')} {self._suit_symbol(card.get('suit', ''))}.")
                    cards = merged

                counts = diagnostics.get("counts", {})
                player_present = counts.get("player_fields", 0) > 0
                container_present = counts.get("player_cards_containers", 0) > 0
                box_count = int(counts.get("player_card_boxes", 0))
                pending = int(diagnostics.get("pending_card_slots", 0))
                if player_present and not component_logged:
                    component_logged = True
                    self.event("INFO", f"Игровой компонент доступен через {(loop.time()-page_ready_at)*1000:.0f} мс после DOMContentLoaded.")

                for card in observed_cards:
                    position = int(card.get("position", 0))
                    if position in (1, 2, 3) and position not in first_card_at:
                        first_card_at[position] = loop.time()
                        labels = {1: "Первая", 2: "Вторая", 3: "Третья"}
                        self.event("INFO", f"{labels[position]} карта обнаружена через {(first_card_at[position]-page_ready_at)*1000:.0f} мс после загрузки страницы.")

                exact_three = (len(observed_cards) == 3 and box_count == 3 and pending == 0
                               and [item.get("position") for item in observed_cards] == [1, 2, 3])
                confirmed_three = exact_three
                confirmed_two = False
                # The draw rule, using real initial ranks, determines whether
                # two Player cards are final. An empty third slot is only a
                # placeholder. Neither a result animation nor a timer is
                # needed; re-read the live DOM before persisting the hand.
                required_count = player_card_count(
                    observed_cards, diagnostics.get("banker_initial_ranks", []))
                # Player total 6-9 stands immediately. For Player total 0-5,
                # only the first two Banker ranks (natural 8/9) can tell us
                # that no third Player card will be dealt. Otherwise wait
                # for the third card or unequivocal terminal evidence.
                player_only_terminal_two = bool(
                    second_card_only and finish_seen and pending == 0
                    and len(observed_cards) == 2)
                rule_two = bool(
                    (required_count == 2 or player_only_terminal_two) and len(cards) == 2
                    and len(observed_cards) == 2
                    and [item.get("position") for item in observed_cards] == [1, 2]
                    and 2 <= box_count <= 3 and pending == box_count - 2
                )
                if rule_two:
                    async with self.page_lock:
                        final_read = await self._inspect_game_dom(
                            settings.player_name_text, settings.banker_name_text,
                            **({"player_only": True} if second_card_only else {}))
                    final_boxes = int(final_read.get("counts", {}).get("player_card_boxes", 0))
                    final_pending = int(final_read.get("pending_card_slots", 0))
                    confirmed_two = (
                        (player_card_count(
                            final_read.get("cards", []),
                            final_read.get("banker_initial_ranks", [])) == 2
                         or (player_only_terminal_two and final_pending == 0))
                        and 2 <= final_boxes <= 3
                        and final_pending == final_boxes - 2
                        and final_read.get("cards", []) == observed_cards
                    )
                    # Preserve a third card seen in this final read immediately.
                    # It may disappear before the next regular poll.
                    final_cards = final_read.get("cards", [])
                    if (len(final_cards) == 3 and final_boxes == 3 and final_pending == 0
                            and [c.get("position") for c in final_cards] == [1, 2, 3]):
                        observed_cards = final_cards
                        cards = [dict(c) for c in final_cards]
                        box_count, pending = 3, 0
                        confirmed_three = True
                        confirmed_two = False
                hand_final = bool(confirmed_three or confirmed_two)
                # A terminal blank slot is not an unconfirmed *card*. Once
                # two real positions were reverified, ignore only the empty
                # third placeholder in calculating the final Player hand.
                settled_pending = 0 if confirmed_two else pending
                if confirmed_two and not player_present:
                    # An ended screen hides the original Player component;
                    # confirmation relied on repeated actual card snapshots.
                    player_present, container_present, box_count = True, True, 2
                if confirmed_three:
                    # This one atomic frame snapshot contains all three positions;
                    # don't carry any older per-position values into the final record.
                    cards = [dict(item) for item in observed_cards]
                final_reverified = hand_final
                # The pre-deal 0:0 and a result caption alone are never an outcome.
                # Banker cards may still be drawing after the Player hand is final.
                outcome_snapshot = final_read if confirmed_two else diagnostics
                banker_cards = outcome_snapshot.get("banker_cards", [])
                scan_result, completeness = classify_player_scan(
                    player_field_present=player_present,
                    cards_container_present=container_present,
                    card_boxes_count=box_count,
                    cards_count=len(cards) if confirmed_two else len(observed_cards),
                    pending_card_slots=settled_pending,
                    finished=hand_final,
                )
                cause = diagnostics.get("cause", "DOM-диагностика недоступна")
                if confirmed_three:
                    reason = f"В одном атомарном DOM-снимке прочитаны три полные позиции Игрока; ждать завершения игры не требуется. {cause}"
                elif confirmed_two:
                    reason = f"Правило добора подтверждает две карты Игрока; набор независимо перечитан. {cause}"
                elif finish_seen and cards:
                    reason = f"Игра завершена, но окончательный набор карт не подтверждён; сохранён последний достоверный снимок. {cause}"
                elif finish_seen:
                    reason = f"Игра завершена, но достоверные карты Игрока не прочитаны. {cause}"
                elif not player_present:
                    reason = f"Ожидаем DOM игрового поля Игрока. {cause}"
                elif len(cards) == 2 and player_card_count(cards, diagnostics.get("banker_initial_ranks", [])) == 3:
                    reason = "По первым картам Игрока и Банкира обязательна третья карта Игрока; ожидаем её раскрытия."
                elif pending:
                    reason = f"Карты раскрываются: прочитано {len(observed_cards)}, неподтверждённых позиций {pending}. {cause}"
                else:
                    reason = f"Наблюдаем карты Игрока ({len(observed_cards)}); для двух карт ждём достоверный сигнал окончания набора. {cause}"

                previous_current = self.current_observation or {}
                current = dict(previous_current)
                current.update({
                    "game_id": game.game_id, "url": game.url, "position": game.position + 1,
                    "round_number": game.round_number, "round_number_diagnostic": game.round_number_diagnostic,
                    "time": game.time, "site_status": game.status, "status_text": game.status_text,
                    "player_score": game.player_score, "banker_score": game.banker_score,
                    "cards": cards, "cards_count": len(cards),
                    "pending_card_slots": settled_pending,
                    "raw_pending_card_slots": pending,
                    "round_timer_text": timer_text,
                    "round_timer_seconds": timer_seconds,
                    "scan_result": scan_result, "finished_confirmed": finish_seen,
                    "player_hand_final": hand_final,
                    "banker_cards": banker_cards,
                    "banker_hand_final": False,
                    "baccarat_outcome": "UNKNOWN",
                    "final_snapshot_reverified": final_reverified if hand_final else None,
                    "lifecycle_state": "CARDS_COMPLETE" if hand_final else "OBSERVING",
                    "reason": reason, "diagnostics": diagnostics,
                })
                if current != previous_current:
                    self.state_version = getattr(self, "state_version", 0) + 1
                self.current_observation = current
                if hand_final:
                    self._set_lifecycle_state(game.game_id, "CARDS_COMPLETE")
                self.observation_status = ("SAVING_RESULT" if hand_final else
                    "GAME_FINISHED" if finish_seen else
                    "WAITING_FOR_GAME" if not player_present else
                    "WAITING_FOR_CARDS" if not container_present or box_count == 0 else
                    "PARTIAL_CARDS" if pending else
                    "CARDS_DETECTED" if changed_cards else "WAITING_FOR_FINISH")
                self.observation_diagnostic = reason

                card_signature = tuple((item.get("position"), item.get("rank"), item.get("suit")) for item in cards)
                save_signature = (card_signature, settled_pending, scan_result, finish_seen, hand_final, reason)
                saved = True
                if save_signature != last_saved_signature:
                    persist_started = loop.time()
                    saved = await self._remember_game_scan(
                        game, cards, completeness, reason, scan_result, settled_pending,
                        finished_confirmed=finish_seen,
                        player_hand_final=hand_final,
                        diagnostics=diagnostics,
                        final_snapshot_reverified=final_reverified if hand_final else None,
                    )
                    if saved:
                        last_saved_signature = save_signature
                    self.event("INFO", f"Раздача №{game.round_number or game.game_id}, ID {game.game_id}: сохранение заняло {(loop.time()-persist_started)*1000:.0f} мс.")

                if (marker_session and not marker_probe_done and saved and not cards
                        and not finish_seen and classify_game(game) not in ("STARTED", "FINISHED")
                        and not diagnostics.get("banker_initial_ranks")
                        and not diagnostics.get("baccarat_result_visible")
                        and marker_predeal(diagnostics, game.url)):
                    # Explicit fresh observation, not an HTTP/UI polling side effect.
                    demo = await self._refresh_marker_virtual(current, predeal=True)
                    marker_probe_done = demo is not None
                    if demo and demo.get("game_id") == game.game_id and demo.get("result") == "PENDING":
                        self.event("INFO", f"MARKER_VIRTUAL_PENDING №{game.round_number}: один виртуальный тест 10 ₽.")

                if hand_final:
                    if saved:
                        if marker_session:
                            outcome = await self._complete_marker_hand(game, cards, outcome_snapshot)
                            if outcome:
                                self.event("INFO", f"MARKER_HAND №{game.round_number}: "
                                           f"{len(cards)}/{outcome['banker_final_count']}; "
                                           f"Игрок: {cards}; прочитанные карты Банкира: {outcome['banker_cards']}; "
                                           f"основание: {outcome['banker_count_evidence']}.")
                            else:
                                self.event("WARNING", f"MARKER_SOURCE_NOT_VERIFIED №{game.round_number}: "
                                           "Игрок сохранён, но количество карт Банкира не подтверждено.")
                            demo = await self._refresh_marker_virtual(dict(self.current_observation or {}))
                            if demo and demo.get("game_id") == game.game_id and demo.get("result") in ("WIN", "LOSE"):
                                self.event("INFO", f"MARKER_VIRTUAL_RESULT №{game.round_number}: {demo['result']}.")
                        else:
                            # Preserve the existing LIVE settlement and handoff for other strategies.
                            self._pending_live_settlement = asyncio.create_task(
                                self._live_after_cards(game, dict(self.current_observation or {})))
                        if marker_session:
                            pass  # Both hands were handled on the original page above.
                        elif second_card_only:
                            # For N-1 the final Player hand alone determines
                            # both the current WIN/LOSE and the next signal.
                            # Reuse the SAME page directly for N+1: creating
                            # an outcome-watcher tab delays the bet window.
                            self.event("INFO", f"SECOND_CARD_FAST_HANDOFF Раздача №{game.round_number}: "
                                       f"{len(cards)} карты Игрока подтверждены; "
                                       "без Банкира и без открытия дополнительной вкладки.")
                        elif confirmed_three:
                            await self._handoff_outcome_page(game, cards)
                        else:
                            outcome = await self._confirm_outcome_from_snapshot(
                                game, cards, outcome_snapshot, page=self.page)
                            if not outcome:
                                await self._handoff_outcome_page(game, cards)
                        processed_ids.add(game.game_id)
                        retry_after.pop(game.game_id, None)
                        self._set_lifecycle_state(game.game_id, "FINALIZED")
                        self.event("INFO", f"PLAYER_CARDS_FINAL Раздача №{game.round_number or game.game_id}, "
                                   f"ID {game.game_id}: {len(cards)} карты Игрока подтверждены и сохранены.")
                        if LEGACY_NEXT_GAME_MODE:
                            completed_record = await asyncio.to_thread(self.store.get, game.game_id) or {}
                            self._active_chain_source_id = (
                                game.game_id if completed_record.get("calculation_status") == "complete"
                                and completed_record.get("player_hand_final") else None
                            )
                        else:
                            self._active_chain_source_id = None
                        self.observation_status = "SAVED"
                        # Let the already known next URL open while the
                        # result and bet ledger settle in the background.
                        self.observation_diagnostic = (
                            f"Окончательные карты раздачи № {game.round_number or game.game_id} сохранены; переходим к следующей игре."
                            if hand_final else f"Игра завершена, но итог карт не подтверждён; запись сохранена без прогноза."
                        )
                        if hand_final:
                            last_card_time = max(first_card_at.values(), default=loop.time())
                            self.event("INFO", f"Набор Игрока в раздаче № {game.round_number or game.game_id} подтверждён за {(loop.time()-last_card_time)*1000:.0f} мс после последней карты; общий этап занял {(loop.time()-started_at)*1000:.0f} мс.")
                        else:
                            self.event("WARNING", f"Раздача № {game.round_number or game.game_id} завершилась без достоверного финального набора; WIN/LOSE не выводится.")
                        self._last_finalized_at = loop.time()
                        self._last_finalized_game_id = game.game_id
                        self.event("INFO", f"Раздача №{game.round_number or game.game_id}, ID {game.game_id}: переход начат через {(loop.time()-started_at)*1000:.0f} мс после начала чтения; от полного набора до перехода {(loop.time()-last_card_time)*1000:.0f} мс.")
                    else:
                        self._active_chain_source_id = None
                        retry_after[game.game_id] = loop.time() + max(settings.incomplete_retry_seconds, 5)
                        self.observation_status = "ERROR"
                        self.observation_diagnostic = "Снимок не сохранён; игра не отмечена обработанной."
                        self.event("ERROR", self.observation_diagnostic)
                    return

                # A broken/missing card DOM must never freeze the entire
                # observer. Record the incomplete attempt and continue to the
                # next readable round; this game remains recoverable on a later
                # list pass and does not contribute WIN/LOSE or warm-up progress.
                base_wait = (max(3.0, settings.finished_recovery_timeout_seconds)
                             if list_finished else max(5.0, scan_budget))
                # "Победа" / "Ничья" triggers a *post-result card capture*,
                # not an immediate timeout. Never shorten a live pre-start
                # countdown or discard the hand when DOM hydration is slow.
                max_wait = final_card_wait_budget(
                    base_wait,
                    first_card_elapsed=(
                        max(first_card_at.values()) - started_at
                        if first_card_at and not list_finished else None
                    ),
                    result_elapsed=(
                        outcome_first_seen_at - started_at
                        if outcome_first_seen_at is not None else None
                    ),
                    expired_without_player=(
                        bool(diagnostics.get("expired_screen")) and not player_present
                    ),
                )
                if loop.time() - started_at >= max_wait:
                    detail = (
                        f"Раздача № {game.round_number or game.game_id}: "
                        + ("сайт показал «Событие завершено» без доступного игрового поля; "
                           if diagnostics.get("expired_screen") and not player_present else
                           f"окончательные карты Игрока не подтверждены за {max_wait:g} с; ")
                        + "сохраняем фактические карты и номер как неполную запись, "
                          "продолжаем наблюдение следующей игры. Позже попробуем восстановить."
                    )
                    self._active_chain_source_id = None
                    retry_after[game.game_id] = loop.time() + max(
                        settings.incomplete_retry_seconds,
                        180 if list_finished else 15)
                    # Persist the incomplete result even if the page never
                    # exposed any cards; previous pre-navigation tests still
                    # expect no empty row before scanning actually times out.
                    await asyncio.to_thread(
                        self.store.upsert, game, cards, "PARTIAL", detail,
                        "SCAN_TIMEOUT", False, None,
                        int((last_diagnostics or {}).get("pending_card_slots", 0)), False,
                    )
                    await self._remember_game_scan(
                        game, cards, "PARTIAL", detail, "SCAN_TIMEOUT",
                        int((last_diagnostics or {}).get("pending_card_slots", 0)),
                        finished_confirmed=False,
                        diagnostics=last_diagnostics,
                    )
                    self.observation_status = "INCOMPLETE"
                    self.observation_diagnostic = detail
                    self.current_observation = {
                        **(self.current_observation or {}),
                        "scan_result": "SCAN_TIMEOUT", "reason": detail,
                    }
                    self.state_version = getattr(self, "state_version", 0) + 1
                    self.event("WARNING", detail)
                    return

                await asyncio.sleep(poll_seconds)
                if loop.time() >= next_diagnostic_at:
                    reason = (f"Ожидание финального набора длится более {diagnostic_interval:g} секунд; "
                              "раздача остаётся текущей, тайм-аут не завершает её и не запускает следующую.")
                    self.observation_status = "WAITING_FOR_FINISH" if cards else "WAITING_FOR_CARDS"
                    self.observation_diagnostic = reason
                    self.event("WARNING", reason)
                    next_diagnostic_at = loop.time() + diagnostic_interval
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            reason = f"Не удалось прочитать раздачу {game.game_id}: {type(exc).__name__}. {str(exc)[:200]}"
            try:
                await self._remember_game_scan(game, cards, "PARTIAL", reason, "NAVIGATION_ERROR",
                    int((last_diagnostics or {}).get("pending_card_slots", 0)),
                    finished_confirmed=False, diagnostics=last_diagnostics)
                await asyncio.to_thread(self.store.break_incoming_transition, game.game_id,
                                        "Ошибка чтения; входящий прогноз не объявляется LOSE.")
            finally:
                self._active_chain_source_id = None
                retry_after[game.game_id] = loop.time() + max(settings.incomplete_retry_seconds, 5)
                self.observation_status = "ERROR"
                self.observation_diagnostic = reason
                self.event("ERROR", reason)
                log.exception("Ошибка наблюдения игры %s (%s).", game.game_id, type(exc).__name__)

    @staticmethod
    def _suit_symbol(suit: str) -> str:
        return {"hearts": "♥", "diamonds": "♦", "clubs": "♣", "spades": "♠"}.get(suit, "?")

    async def _recover_to_game_list(self) -> None:
        if self.page is None or self.page.is_closed() or not authorization_allows_observation(self.authorization):
            return
        try:
            self.observation_phase = "переход к списку для восстановления"
            async with self.page_lock:
                await self.page.goto(settings.game_list_url, wait_until="domcontentloaded", timeout=30_000)
        except Exception as exc:
            log.exception("Не удалось вернуться к списку игр для восстановления (%s).", type(exc).__name__)

    async def _monitor_auth(self) -> None:
        while self.context is not None and self.page is not None:
            try:
                async with self.page_lock:
                    result, diagnostic = await self._is_authorized()
                previous = self.authorization
                self.authorization = result
                self.diagnostic = diagnostic
                if result == "AUTHORIZED":
                    self.status = "AUTHORIZED"
                    if previous != "AUTHORIZED":
                        self.event("INFO", "Авторизация подтверждена.")
                elif result == "TEMPORARILY_UNCONFIRMED":
                    self.status = "AUTH_TEMPORARY"
                    if previous != "TEMPORARILY_UNCONFIRMED":
                        self.event("WARNING", "Признак входа временно недоступен. Повторяем проверку на этой странице.")
                elif result == "ACCESS_DENIED":
                    self.status = "ACCESS_DENIED"
                    self.observation_status = "ACCESS_DENIED"
                    self.observation_diagnostic = ("Сайт показывает «Доступ запрещён». "
                        "Сбор карт приостановлен до возвращения разрешённого доступа.")
                    if previous != result:
                        self.event("ERROR", self.observation_diagnostic)
                elif result == "AUTH_LOST":
                    self.status = "AUTH_LOST"
                    if previous != "AUTH_LOST":
                        self.event("WARNING", "Сайт показал страницу входа. Проверьте авторизацию в окне браузера.")
                else:
                    self.status = "AUTH_CHECK_ERROR"
                    if previous != "AUTH_CHECK_ERROR":
                        self.event("WARNING", "Проверка авторизации временно завершилась ошибкой. Повторяем проверку.")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                previous = self.authorization
                self.authorization = "AUTH_CHECK_ERROR"
                self.status = "AUTH_CHECK_ERROR"
                self.diagnostic = "Не удалось проверить состояние авторизации. Проверка будет повторена."
                if previous != "AUTH_CHECK_ERROR":
                    self.event("WARNING", self.diagnostic)
                log.exception("Ошибка проверки авторизации (%s).", type(exc).__name__)
            await asyncio.sleep(max(settings.auth_poll_seconds, 0.5))

    async def _is_authorized(self) -> tuple[str, str]:
        if self.page is None or self.page.is_closed():
            return "CHECK_ERROR", "Страница браузера временно недоступна. Повторяем проверку."
        # Independent copy of new_bot's manual-login check. Its authenticated
        # balance header renders an exact RUB currency marker; the selector
        # fallbacks support the current and legacy site layouts.
        selectors = tuple(dict.fromkeys(
            selector for selector in (settings.currency_selector, *settings.currency_selector_fallbacks)
            if selector
        ))
        if not selectors or not settings.currency_text:
            return "CHECK_ERROR", "В настройках не указан признак авторизации."
        login_surface = await self.page.evaluate("""() => {
          const path = location.pathname.toLowerCase();
          if (/(?:^|\\/)(?:login|signin|sign-in|auth)(?:\\/|$)/i.test(path)) return true;
          const visible = element => !!(element.offsetWidth || element.offsetHeight || element.getClientRects().length);
          const passwordVisible = [...document.querySelectorAll('input[type="password"]')].some(visible);
          if (!passwordVisible) return false;
          const actions = [...document.querySelectorAll('button, a, [role="button"], input[type="submit"]')]
            .filter(visible).map(element => (element.innerText || element.value || '').toLowerCase());
          return actions.some(text => /войти|вход|log\\s*in|sign\\s*in/.test(text));
        }""")
        if classify_auth_probe(balance_marker=False, login_surface=login_surface) == "AUTH_LOST":
            return "AUTH_LOST", "На странице отображается форма входа. Требуется ручная проверка авторизации."
        # A site-level geographic/legal access rejection is not an ambiguous
        # login marker and must not trigger retries that reload protected pages.
        try:
            denied = await self.page.evaluate("""() => {
                const body = (document.body?.innerText || '').slice(0, 6000);
                return /доступ\\s+запрещ[её]н|access\\s+denied/i.test(body);
            }""")
        except Exception:
            denied = False
        if denied:
            return "ACCESS_DENIED", ("Букмекер сообщил «Доступ запрещён». "
                                     "Сканирование недоступно, пока сайт не разрешит доступ.")
        currency_pattern = re.compile(
            rf"(?<![A-Za-zА-Яа-я0-9]){re.escape(settings.currency_text)}(?![A-Za-zА-Яа-я0-9])"
        )
        for selector in selectors:
            candidates = self.page.locator(selector)
            for index in range(await candidates.count()):
                candidate = candidates.nth(index)
                try:
                    text = await candidate.inner_text()
                except Exception:
                    text = await candidate.text_content()
                if text and currency_pattern.search(text.strip()):
                    result = classify_auth_probe(balance_marker=True, login_surface=False)
                    return result, "Авторизация подтверждена по индикатору валюты баланса."
                try:
                    if await candidate.get_by_text(settings.currency_text, exact=True).count():
                        result = classify_auth_probe(balance_marker=True, login_surface=False)
                        return result, "Авторизация подтверждена по индикатору валюты баланса."
                except Exception:
                    pass
        # Missing balance/profile markup can be transient during rendering or
        # navigation. Only an explicit login surface proves the session ended.
        result = classify_auth_probe(balance_marker=False, login_surface=False)
        return result, "Признак авторизации временно не найден. Повторяем проверку."

    def snapshot(self) -> dict[str, Any]:
        version = getattr(self, "state_version", 0)
        current = None
        events: list[dict[str, str]] = []
        games: list[dict[str, str]] = []
        history: list[dict[str, Any]] = []
        statistics: dict[str, Any] = {}
        for _ in range(3):
            version = getattr(self, "state_version", 0)
            current = dict(self.current_observation) if self.current_observation else None
            if current and current.get("game_id"):
                persisted = self.store.get(str(current["game_id"]))
                if persisted:
                    for key in ("calculated_suit", "calculation_status", "prediction_for_next_round",
                                "predicted_suit", "prediction_result", "prediction_reason",
                                "incoming_prediction", "outgoing_prediction",
                                "outgoing_target_game_id", "outgoing_target_round_number",
                                "outgoing_prediction_result", "outgoing_prediction_reason"):
                        if key in persisted:
                            current[key] = persisted[key]
                else:
                    current.update(self.store.incoming_prediction_for(str(current["game_id"])))
            events = list(self.events)
            games = [dict(item) for item in self.game_diagnostics]
            history = self.store.history()
            statistics = self.store.statistics()
            if version == getattr(self, "state_version", 0):
                break
        return {"state_epoch": getattr(self, "state_epoch", ""), "state_version": version,
                "backend": "OK", "browser": self.status,
                "authorization": self.authorization, "diagnostic": self.diagnostic, "events": events,
                "observation": {"status": self.observation_status, "current": current,
                "diagnostic": self.observation_diagnostic, "games": games,
                "history": history, "statistics": statistics}}


browser_service = BrowserService()

