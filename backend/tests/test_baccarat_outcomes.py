"""Card-derived Baccarat outcomes and the independent Banker observer."""
import asyncio
import sqlite3
from collections import deque

import pytest

from app.browser import BrowserService
from app.cycle18 import Cycle18Engine, STRATEGY_53
from app.draw_rules import resolved_baccarat_outcome
from app.observation import Game, ObservationStore
from playwright.async_api import async_playwright


def hand(*ranks):
    suits = ("hearts", "clubs", "diamonds")
    return [{"position": i + 1, "rank": rank, "suit": suits[i]}
            for i, rank in enumerate(ranks)]



def test_chromium_banker_dom_three_cards_ignores_hidden_suit_faces():
    """Actual Playwright DOM pass: three Banker cards and an invisible old suit."""
    async def run():
        service = object.__new__(BrowserService)
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            page = await browser.new_page()
            service.page = page
            try:
                await page.set_content("""
                    <style>
                    .baccarat-player,.baccarat-player__card-box,
                    .baccarat-player__cards {display:block}
                    .hidden {display:none}
                    </style>
                    <div class="baccarat-player">
                      <span class="baccarat-player__name">Игрок</span>
                      <ul class="baccarat-player__cards">
                        <li class="baccarat-player__card-box suit-hearts"><span class="baccarat-card__rank">A</span></li>
                        <li class="baccarat-player__card-box suit-clubs"><span class="baccarat-card__rank">A</span></li>
                        <li class="baccarat-player__card-box suit-diamonds"><span class="baccarat-card__rank">5</span></li>
                      </ul>
                    </div>
                    <div class="baccarat-player">
                      <span class="baccarat-player__name">Банкир</span>
                      <ul class="baccarat-player__cards">
                        <li class="baccarat-player__card-box">
                          <span class="hidden">♠</span>
                          <span class="baccarat-card__rank">A</span>
                          <span class="baccarat-card__suit">♥</span>
                        </li>
                        <li class="baccarat-player__card-box suit-clubs"><span class="baccarat-card__rank">A</span></li>
                        <li class="baccarat-player__card-box suit-diamonds"><span class="baccarat-card__rank">5</span></li>
                      </ul>
                    </div>
                    <span class="baccarat-panel__caption">Ничья</span>
                """)
                snapshot = await service._inspect_game_dom("Игрок", "Банкир")
                expected_player = [
                    {"position": 1, "rank": "A", "suit": "hearts"},
                    {"position": 2, "rank": "A", "suit": "clubs"},
                    {"position": 3, "rank": "5", "suit": "diamonds"},
                ]
                assert snapshot["cards"] == expected_player
                assert snapshot["banker_cards"] == expected_player
                assert snapshot["banker_card_boxes"] == 3
                assert snapshot["banker_pending_card_slots"] == 0
                assert resolved_baccarat_outcome(snapshot["cards"], snapshot["banker_cards"])[0] == "DRAW"
            finally:
                await browser.close()
    asyncio.run(run())



def test_chromium_reads_banker_only_terminal_dom_after_player_hidden():
    """The 53% outcome observer must still parse Banker when Player is gone."""
    async def run():
        service = object.__new__(BrowserService)
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            page = await browser.new_page()
            service.page = page
            try:
                await page.set_content("""
                    <style>.baccarat-player,.baccarat-player__cards,
                    .baccarat-player__card-box {display:block}</style>
                    <div class="baccarat-player">
                      <span class="baccarat-player__name">Банкир</span>
                      <ul class="baccarat-player__cards">
                        <li class="baccarat-player__card-box suit-hearts"><span class="baccarat-card__rank">A</span></li>
                        <li class="baccarat-player__card-box suit-clubs"><span class="baccarat-card__rank">A</span></li>
                        <li class="baccarat-player__card-box suit-diamonds"><span class="baccarat-card__rank">5</span></li>
                      </ul>
                    </div>
                    <span class="baccarat-panel__caption">Ничья</span>
                """)
                result = await service._inspect_game_dom("Игрок", "Банкир")
                assert result["cards"] == []
                assert result["banker_cards"] == hand("A", "A", "5")
                assert result["banker_card_boxes"] == 3
                assert result["finished"] is True
            finally:
                await browser.close()

    asyncio.run(run())


@pytest.mark.parametrize("player,banker,outcome,scores", [
    (hand("9", "9"), hand("K", "6"), "PLAYER", (8, 6)),
    (hand("3", "4"), hand("2", "3", "A"), "PLAYER", (7, 6)),
    (hand("2", "3", "4"), hand("2", "5"), "PLAYER", (9, 7)),
    (hand("A", "A", "5"), hand("A", "A", "5"), "DRAW", (7, 7)),
    (hand("4", "K"), hand("8", "K"), "BANKER", (4, 8)),
])

def test_complete_card_sets_resolve_all_outcomes(player, banker, outcome, scores):
    assert resolved_baccarat_outcome(player, banker) == (outcome, *scores)


def test_missing_required_card_or_suit_is_unknown():
    player = hand("2", "3", "4")
    banker = hand("A", "A", "3")
    assert resolved_baccarat_outcome(player[:2], banker[:2]) is None
    assert resolved_baccarat_outcome(player, banker[:2]) is None
    assert resolved_baccarat_outcome(player, [{**banker[0], "suit": ""}, *banker[1:]]) is None
    assert resolved_baccarat_outcome(player, [banker[1], banker[0], banker[2]]) is None
    assert resolved_baccarat_outcome([], []) is None  # pre-deal 0:0


def test_outcome_is_stored_on_exact_verified_game_and_survives_restart(tmp_path):
    path = tmp_path / "history.sqlite3"
    store = ObservationStore(path)
    game = Game("real-id", "https://example.test/real-id", "", "1000", "Идёт", 0)
    player, banker = hand("A", "A", "5"), hand("A", "A", "5")
    store.upsert(game, player, "CONFIRMED", "final Player", "CARDS_CONFIRMED",
                 player_hand_final=True, final_snapshot_reverified=True)
    assert store.confirm_baccarat_outcome("real-id", "1001", player, banker) is None
    assert store.confirm_baccarat_outcome("real-id", "1000", hand("2", "3", "4"), banker) is None
    assert store.get("real-id")["baccarat_outcome"] == "UNKNOWN"
    assert store.confirm_baccarat_outcome("real-id", "1000", player, banker)["baccarat_outcome"] == "DRAW"
    assert store.confirm_baccarat_outcome("real-id", "1000", player, banker)["baccarat_outcome"] == "DRAW"
    saved = ObservationStore(path).get("real-id")
    assert saved["banker_cards"] == banker
    assert saved["banker_hand_final"] is True
    assert saved["baccarat_outcome"] == "DRAW"
    assert saved["player_score"] == "7" and saved["banker_score"] == "7"
    assert saved["outcome_confirmed_at"]
    assert len(ObservationStore(path).history()) == 1
    corrected_player = hand("A", "A", "6")
    store.upsert(game, corrected_player, "CONFIRMED", "corrected Player", "CARDS_CONFIRMED",
                 player_hand_final=True, final_snapshot_reverified=True)
    corrected = store.get("real-id")
    assert corrected["baccarat_outcome"] == "UNKNOWN"
    assert corrected["banker_hand_final"] is False
    assert corrected["banker_cards"] == []


def test_reconfirmation_repairs_incomplete_outcome_metadata(tmp_path):
    path = tmp_path / "history.sqlite3"
    store = ObservationStore(path)
    game = Game("hand-42", "https://example.test/hand-42", "", "42", "Завершена", 0)
    player, banker = hand("9", "9"), hand("K", "6")
    store.upsert(game, player, "CONFIRMED", "final Player", "CARDS_CONFIRMED",
                 player_hand_final=True, final_snapshot_reverified=True)
    assert store.confirm_baccarat_outcome(game.game_id, game.round_number, player, banker)
    with sqlite3.connect(path) as db:
        db.execute("""UPDATE observations SET banker_hand_final=0, banker_score='',
            outcome_confirmed_at=NULL WHERE game_id=?""", (game.game_id,))
    assert store.confirm_baccarat_outcome(game.game_id, game.round_number, player, banker)
    saved = ObservationStore(path).get(game.game_id)
    assert saved["banker_hand_final"] is True
    assert saved["banker_score"] == "6"
    assert saved["outcome_confirmed_at"]


def test_strategy_53_waits_for_persisted_banker_outcome_then_survives_restart(tmp_path):
    path = tmp_path / "cycle.sqlite3"
    store = ObservationStore(path)
    engine = Cycle18Engine(path)
    engine.save_strategy(STRATEGY_53)
    engine.start_session()
    banker = hand("9", "K")  # natural 9: two Player cards are final
    for number in range(1, 41):
        game = Game(f"game-{number}", f"https://example.test/game-{number}",
                    "", str(number), "Завершена", number)
        player = hand("A", "4") if number == 40 else hand("2", "4")
        store.upsert(game, player, "CONFIRMED", "final Player", "CARDS_CONFIRMED",
                     player_hand_final=True, final_snapshot_reverified=True)
        if 37 <= number <= 39:
            assert store.confirm_baccarat_outcome(game.game_id, str(number), player, banker)
    current = {"game_id": "game-41", "round_number": "41"}
    waiting = engine.refresh(current)["live_preview"][0]
    assert waiting["available"] is False
    assert waiting["provisional_suit"] == "clubs"
    assert waiting["unverified_outcome_round_numbers"] == [40]
    assert engine.refresh(current)["recent"] == []
    assert store.confirm_baccarat_outcome("game-40", "40", hand("A", "4"), banker)
    restarted = Cycle18Engine(path)
    ready = restarted.refresh(current)["live_preview"][0]
    assert ready["available"] is True
    assert ready["predicted_suit"] == "clubs"
    assert ObservationStore(path).get("game-40")["baccarat_outcome"] == "BANKER"


def test_banker_outcome_requires_exact_original_player_cards(tmp_path):
    async def run():
        service = object.__new__(BrowserService)
        service.store = ObservationStore(tmp_path / "player-identity.sqlite3")
        service.events = deque(maxlen=10)
        service.state_version = 0
        service.current_observation = {}
        service._outcome_conflicts = set()
        game = Game("hand-50", "https://example.test/hand-50", "", "50", "Идёт", 0)
        player = hand("2", "3", "4")
        banker = hand("A", "A", "3")
        service.store.upsert(game, player, "CONFIRMED", "final Player", "CARDS_CONFIRMED",
                             player_hand_final=True, final_snapshot_reverified=True)
        for wrong in ([], hand("2", "3"), hand("2", "3", "5")):
            result = await service._confirm_outcome_from_snapshot(
                game, player, {"url": game.url, "cards": wrong, "banker_cards": banker})
            assert result is None
            assert service.store.get(game.game_id)["baccarat_outcome"] == "UNKNOWN"
        valid = await service._confirm_outcome_from_snapshot(
            game, player, {"url": game.url, "cards": player, "banker_cards": banker})
        assert valid["baccarat_outcome"] == "PLAYER"

    asyncio.run(run())



def test_banker_only_terminal_snapshot_accepted_after_original_player_seen(tmp_path):
    """DOM hides Player after it was confirmed; late Banker result is still usable."""
    async def run():
        class Page:
            url = "https://example.test/hand-600"
            closed = False
            def is_closed(self):
                return self.closed
            async def close(self):
                self.closed = True
        game = Game("hand-600", Page.url, "", "600", "Идёт", 0)
        player = hand("2", "3", "4")
        banker = hand("A", "A", "3")
        service = object.__new__(BrowserService)
        service.store = ObservationStore(tmp_path / "hidden-player.sqlite3")
        service.store.upsert(game, player, "CONFIRMED", "Player final", "CARDS_CONFIRMED",
                             player_hand_final=True, final_snapshot_reverified=True)
        service.events = deque(maxlen=20)
        service.state_version = 0
        service.current_observation = {"game_id": game.game_id}
        service._outcome_conflicts = set()
        service._outcome_watchers = {}
        page = Page()
        seen = 0

        async def inspect(_player, _banker, *, page):
            nonlocal seen
            seen += 1
            if seen == 1:
                return {"url": game.url, "cards": player, "banker_cards": [], "finished": False}
            return {"url": game.url, "cards": [], "banker_cards": banker,
                    "finished": True, "finish_flag_text": "Победа"}

        service._inspect_game_dom = inspect
        await asyncio.wait_for(service._watch_outcome(game, player, page), 3)
        saved = service.store.get(game.game_id)
        assert saved["baccarat_outcome"] == "PLAYER"
        assert saved["banker_cards"] == banker
        assert saved["banker_hand_final"] is True
        assert seen >= 2 and page.closed

    asyncio.run(run())


def test_banker_only_snapshot_without_prior_player_identity_is_not_trusted(tmp_path):
    async def run():
        service = object.__new__(BrowserService)
        service.store = ObservationStore(tmp_path / "unverified-page.sqlite3")
        service.events = deque(maxlen=10)
        service.state_version = 0
        service.current_observation = None
        game = Game("hand-601", "https://example.test/hand-601", "", "601", "Идёт", 0)
        player = hand("2", "3", "4")
        banker = hand("A", "A", "3")
        service.store.upsert(game, player, "CONFIRMED", "Player final", "CARDS_CONFIRMED",
                             player_hand_final=True, final_snapshot_reverified=True)
        result = await service._confirm_outcome_from_snapshot(
            game, player, {"url": game.url, "cards": [], "banker_cards": banker,
                           "finished": True}, allow_missing_player=False)
        assert result is None
        assert service.store.get(game.game_id)["baccarat_outcome"] == "UNKNOWN"

    asyncio.run(run())



def test_banker_dom_available_immediately_after_player_disappears_at_handoff(tmp_path):
    """There may be no Player node left on the first outcome-watcher poll."""
    async def run():
        class Page:
            def __init__(self, url):
                self.url = url
                self.closed = False
            def is_closed(self):
                return self.closed
            async def close(self):
                self.closed = True
            async def bring_to_front(self):
                pass

        class Context:
            async def new_page(self):
                return Page("about:blank")

        game = Game("hand-650", "https://example.test/hand-650", "", "650", "Идёт", 0)
        player = hand("2", "3", "4")
        banker = hand("A", "A", "3")
        service = object.__new__(BrowserService)
        service.store = ObservationStore(tmp_path / "early-disappear.sqlite3")
        service.store.upsert(game, player, "CONFIRMED", "Final Player", "CARDS_CONFIRMED",
                             player_hand_final=True, final_snapshot_reverified=True)
        old = Page(game.url)
        service.page = old
        service.context = Context()
        service.page_lock = asyncio.Lock()
        service.events = deque(maxlen=20)
        service.state_version = 0
        service.current_observation = {"game_id": game.game_id}
        service._outcome_watchers = {}
        service._opening_primary_page = False

        async def inspect(_player, _banker, *, page):
            assert page is old
            return {"url": game.url, "cards": [], "banker_cards": banker,
                    "finished": True, "finish_flag_text": "Победа"}

        service._inspect_game_dom = inspect
        await service._handoff_outcome_page(game, player)
        task = service._outcome_watchers[game.game_id][1]
        await asyncio.wait_for(task, timeout=2)
        saved = service.store.get(game.game_id)
        assert saved["baccarat_outcome"] == "PLAYER"
        assert saved["banker_cards"] == banker

    asyncio.run(run())


def test_old_page_captures_late_banker_card_without_holding_next_page(tmp_path):
    async def run():
        class Page:
            def __init__(self, url):
                self.url = url
                self.closed = False
            def is_closed(self):
                return self.closed
            async def close(self):
                self.closed = True
            async def bring_to_front(self):
                pass

        class Context:
            async def new_page(self):
                return Page("about:blank")

        game = Game("hand-1000", "https://example.test/hand-1000", "", "1000", "Идёт", 0)
        player = hand("2", "3", "4")
        service = object.__new__(BrowserService)
        service.store = ObservationStore(tmp_path / "watch.sqlite3")
        service.store.upsert(game, player, "CONFIRMED", "final Player", "CARDS_CONFIRMED",
                             player_hand_final=True, final_snapshot_reverified=True)
        old = Page(game.url)
        service.page = old
        service.context = Context()
        service.page_lock = asyncio.Lock()
        service.events = deque(maxlen=20)
        service.state_version = 0
        service.current_observation = {"game_id": game.game_id}
        service._outcome_watchers = {}
        service._opening_primary_page = False
        reads = 0

        async def inspect(_player, _banker, *, page):
            nonlocal reads
            assert page is old
            reads += 1
            return {"url": game.url, "cards": player,
                    "banker_cards": hand("A", "A") if reads == 1 else hand("A", "A", "3")}

        service._inspect_game_dom = inspect
        await service._handoff_outcome_page(game, player)
        assert service.page is not old
        assert service.page.url == "about:blank"
        watcher = service._outcome_watchers[game.game_id][1]
        await asyncio.wait_for(watcher, 2)
        assert reads >= 2 and old.closed
        assert service.store.get(game.game_id)["baccarat_outcome"] == "PLAYER"
        assert service.store.get(game.game_id)["banker_cards"] == hand("A", "A", "3")

    asyncio.run(run())


def test_marker_banker_partial_snapshot_and_confirmed_final(tmp_path):
    store = ObservationStore(tmp_path / "marker-banker.sqlite3")
    game = Game("marker-1039", "https://example.test/1039", "", "1039", "Завершена", 0)
    player = hand("10", "6")
    banker = hand("A", "2", "7")
    store.upsert(game, player, "CONFIRMED", finished_confirmed=True,
                 final_snapshot_reverified=True, player_hand_final=True)
    assert store.record_banker_snapshot(game.game_id, game.round_number, player, banker[:2])
    partial = store.get(game.game_id)
    assert partial["banker_cards"] == banker[:2]
    assert not partial["banker_hand_final"]
    assert store.history()[0]["banker_cards"] == banker[:2]
    assert store.confirm_baccarat_outcome(game.game_id, game.round_number, player, banker)
    assert not store.record_banker_snapshot(game.game_id, game.round_number, player, banker[:1])
    final = store.get(game.game_id)
    assert final["banker_hand_final"] and final["banker_cards"] == banker


def test_chromium_banker_suit_aria_title_and_alt():
    async def run():
        service = object.__new__(BrowserService)
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            page = await browser.new_page()
            service.page = page
            try:
                await page.set_content("""
                    <style>.baccarat-player__card-box {display:block;min-height:20px}</style>
                    <div class="baccarat-player">
                      <span class="baccarat-player__name">Банкир</span>
                      <div class="baccarat-player__cards">
                        <div class="baccarat-player__card-box" data-rank="A" aria-label="hearts">A</div>
                        <div class="baccarat-player__card-box" title="clubs"><span>2</span></div>
                        <div class="baccarat-player__card-box"><span>7</span><img alt="diamonds" width="12" height="12"></div>
                      </div>
                    </div>
                """)
                snap = await service._inspect_game_dom("Игрок", "Банкир")
                assert snap["banker_cards"] == hand("A", "2", "7")
                assert snap["banker_pending_card_slots"] == 0
            finally:
                await browser.close()
    asyncio.run(run())


def test_marker_1039_1040_1041_persisted_both_hands_and_virtual_loss(tmp_path):
    """Regression fixture: same hand sizes as reported, not a reconstruction of live cards."""
    from app.cycle18 import STRATEGY_MARKERS
    store = ObservationStore(tmp_path / "marker-sequence.sqlite3")
    engine = Cycle18Engine(store.path)
    engine.save_strategy(STRATEGY_MARKERS)
    engine.start_session()
    with sqlite3.connect(store.path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS live_control(id INTEGER PRIMARY KEY, mode TEXT)")
        db.execute("INSERT OR REPLACE INTO live_control(id,mode) VALUES(1,'DEMO')")

    def complete(n, player, banker):
        game = Game(f"g{n}", f"https://example.test/{n}", "", str(n), "Завершена", n)
        store.upsert(game, player, "CONFIRMED", finished_confirmed=True,
                     final_snapshot_reverified=True, player_hand_final=True)
        assert store.confirm_baccarat_outcome(game.game_id, str(n), player, banker)
        return game

    complete(1039, hand("10", "6"), hand("A", "2", "7"))
    second = hand("K", "3", "9")
    second[1]["suit"] = "hearts"
    complete(1040, second, hand("2", "2"))
    target = Game("g1041", "https://example.test/1041", "", "1041", "Не началась", 1041)
    store.upsert(target, [], "PARTIAL", "", "SCANNING")
    forecast = engine.refresh({"game_id": "g1041", "round_number": "1041"}, marker_predeal=True)
    assert forecast["current"]["predicted_suit"] == "hearts"
    assert forecast["current"]["source_round_numbers"] == [1039, 1040]
    assert forecast["marker_demo"]["result"] == "PENDING"
    player = hand("J", "8")
    player[0]["suit"] = "spades"
    complete(1041, player, hand("3", "4"))
    result = engine.refresh()
    assert result["marker_demo"]["result"] == "LOSE"
    assert result["marker_demo"]["net"] == -10
    assert result["statistics"]["losses"] == 1


def test_marker_count_without_third_banker_face(tmp_path):
    from app.cycle18 import STRATEGY_MARKERS
    store = ObservationStore(tmp_path / "count-only.sqlite3")
    engine = Cycle18Engine(store.path)
    engine.save_strategy(STRATEGY_MARKERS)
    engine.start_session()
    first = Game("count-10", "https://example.test/10", "", "10", "Завершена", 10)
    player = hand("10", "6")
    banker = hand("A", "2")
    store.upsert(first, player, "CONFIRMED", finished_confirmed=True,
                 final_snapshot_reverified=True, player_hand_final=True)
    assert store.record_banker_snapshot(first.game_id, first.round_number, player, banker)
    assert store.confirm_banker_count(first.game_id, first.round_number, player, ["A"]) is None
    result = store.confirm_banker_count(first.game_id, first.round_number, player, ["A", "2"],
                                        banker_turn_seen=True)
    assert result["banker_final_count"] == 3
    assert result["banker_count_evidence"] == "DRAW_RULE+BANKER_TURN"
    assert result["banker_cards"] == banker
    assert not result["banker_hand_final"]
    saved = store.get(first.game_id)
    assert saved["banker_final_count"] == 3 and not saved["banker_hand_final"]
    assert store.history()[0]["banker_final_count"] == 3
    second = Game("count-11", "https://example.test/11", "", "11", "Завершена", 11)
    second_player = hand("K", "3", "9")
    store.upsert(second, second_player, "CONFIRMED", finished_confirmed=True,
                 final_snapshot_reverified=True, player_hand_final=True)
    assert store.confirm_banker_count(second.game_id, second.round_number, second_player,
                                      ["2", "2"])["banker_final_count"] == 2
    target = Game("count-12", "https://example.test/12", "", "12", "Не началась", 12)
    store.upsert(target, [], "PARTIAL", "", "SCANNING")
    state = engine.refresh({"game_id": target.game_id, "round_number": "12"})
    assert state["current"]["predicted_suit"] == "clubs"
    assert state["current"]["source_round_numbers"] == [10, 11]


def test_banker_turn_does_not_override_natural_or_missing_ranks(tmp_path):
    store = ObservationStore(tmp_path / "count-natural.sqlite3")
    game = Game("natural", "https://example.test/20", "", "20", "Завершена", 20)
    player = hand("4", "4")
    store.upsert(game, player, "CONFIRMED", finished_confirmed=True,
                 final_snapshot_reverified=True, player_hand_final=True)
    assert store.confirm_banker_count(game.game_id, "20", player, ["A"], banker_turn_seen=True) is None
    result = store.confirm_banker_count(game.game_id, "20", player, ["A", "2"], banker_turn_seen=True)
    assert result["banker_final_count"] == 2
    assert result["banker_count_evidence"] == "DRAW_RULE"
