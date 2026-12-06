import sqlite3
import unittest
from app.marker_demo import marker_predeal, update_marker_demo


class MarkerDemoTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE live_control(id INTEGER PRIMARY KEY, mode TEXT)")
        self.db.execute("INSERT INTO live_control VALUES(1,'DEMO')")
        self.p = dict(target_game_id="g12", target_round_number=12, source_game_id="g11",
                      sources_json="[10,11]", predicted_suit="spades", result="PENDING", mode="LIVE")
        self.observed = {"g12": dict(cards_json="[]", player_hand_final=0, finished_at=None)}

    def run_update(self, *, predeal=True, sid=1, forecasts=None, current=None):
        return update_marker_demo(self.db, sid, [self.p] if forecasts is None else forecasts,
                                  self.observed, current or {"game_id": "g12"}, "2026-12-06T12:00:00Z", predeal=predeal)

    def test_exactly_once_and_win(self):
        self.assertEqual(self.run_update()["result"], "PENDING")
        self.assertEqual(self.run_update()["amount"], 10)
        self.p.update(result="WIN", actual_cards_json="[]")
        self.assertEqual(self.run_update(predeal=False)["net"], 9)
        self.p.update(result="LOSE")
        self.assertEqual(self.run_update()["result"], "WIN")
        self.assertEqual(self.db.execute("SELECT count(*) FROM marker_virtual_tests").fetchone()[0], 1)

    def test_loss(self):
        self.run_update()
        self.p.update(result="LOSE")
        self.assertEqual(self.run_update(predeal=False)["net"], -10)

    def test_no_signal_then_signal(self):
        self.assertEqual(self.run_update(forecasts=[])["result"], "WAITING")
        self.assertEqual(self.run_update()["result"], "PENDING")

    def test_no_ui_poll_or_late_record(self):
        self.assertEqual(self.run_update(predeal=False)["result"], "WAITING")
        self.observed["g12"]["cards_json"] = '[{"rank":"A"}]'
        self.assertEqual(self.run_update()["result"], "WAITING")

    def test_live_mode_never_arms(self):
        self.db.execute("UPDATE live_control SET mode='LIVE'")
        self.assertEqual(self.run_update()["result"], "WAITING")

    def test_unknown_does_not_settle(self):
        self.run_update()
        self.p.update(result="UNKNOWN")
        self.assertEqual(self.run_update(predeal=False)["result"], "PENDING")

    def test_exact_page_and_empty_cards(self):
        url = "https://example.test/baccarat/12"
        s = dict(url=url, counts=dict(player_fields=1, player_cards_containers=1, player_card_boxes=2),
                 player_score_text="0", banker_score_text="0", cards=[], banker_cards=[])
        self.assertTrue(marker_predeal(s, url))
        self.assertFalse(marker_predeal(s, url + "3"))
        self.assertFalse(marker_predeal(dict(s, banker_cards=[{}]), url))
        self.assertFalse(marker_predeal(dict(s, finished=True), url))


if __name__ == "__main__":
    unittest.main()
