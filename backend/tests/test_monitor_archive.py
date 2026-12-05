import json
from contextlib import closing
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path

from app.monitor_archive import initialize_archive_indexes, read_archive


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'observations.sqlite3'
        self.origin = datetime(2026, 11, 1, 0, tzinfo=timezone.utc)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('''CREATE TABLE observations (
                game_id TEXT PRIMARY KEY, round_number TEXT, discovered_at TEXT,
                observed_at TEXT, finished_at TEXT, cards_json TEXT, completeness TEXT,
                calculation_status TEXT, final_snapshot_reverified INTEGER, player_hand_final INTEGER)''')
        initialize_archive_indexes(self.path)

    def tearDown(self):
        self.temp.cleanup()

    def add(self, idx, n, suits, *, valid=True, minute=None, finished=True, reverse=False):
        at = (self.origin + timedelta(minutes=idx if minute is None else minute)).isoformat()
        cards = [{'position': i+1, 'rank': '7', 'suit': s} for i, s in enumerate(suits)]
        if reverse:
            cards.reverse()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('INSERT OR REPLACE INTO observations VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (str(700000000+idx), str(n), at, at, at if finished else None,
                        json.dumps(cards), 'CONFIRMED' if valid else 'PARTIAL',
                        'complete' if valid else 'incomplete', int(valid), int(valid)))

    def test_second_not_first_or_third_and_redraw_is_not_duplicate(self):
        self.add(0, 100, '♥♦♠', reverse=True)
        self.add(1, 101, '♣♦', finished=False)
        self.add(1, 101, '♣♦', finished=False)
        r = read_archive(self.path)
        self.assertEqual((r['confirmed_games'], r['wins'], r['losses']), (2,1,0))
        self.assertEqual(r['recent'][0]['predicted_suit'], '♦')

    def test_14_losses_then_win_count(self):
        self.add(0, 1, '♥♥')
        for i in range(1, 15):
            self.add(i, i+1, '♦♦' if i%2 else '♥♥')
        self.add(15, 16, '♥♠')
        r = read_archive(self.path)
        self.assertEqual((r['losses'],r['wins'],r['max_lose_streak'],r['current_lose_streak']), (14,1,14,0))
        self.assertEqual(r['histogram'], [{'length':14,'count':1,'closed_by_win':1,'interrupted':0,'open':0}])

    def test_gap_and_future_slot(self):
        self.add(0, 100, '♥♥')
        self.add(1, 101, '♦♦')
        self.add(2, 102, [], valid=False, finished=False)
        r=read_archive(self.path)
        self.assertEqual(r['current_lose_streak'],1)
        self.add(3, 103, '♥♥')
        self.add(4, 104, '♣♣')
        r=read_archive(self.path)
        self.assertEqual((r['gap_count'],r['losses'],r['max_lose_streak'],r['current_lose_streak']), (1,2,1,1))
        self.assertEqual(r['histogram'][0]['interrupted'],1)
        self.assertEqual(r['histogram'][0]['open'],1)

    def test_rollover_and_long_downtime(self):
        self.add(0, 1439, '♥♥')
        self.add(1, 1440, '♦♦')
        self.add(2, 1, '♣♣')
        self.add(3, 2, '♠♠', minute=1443)  # same consecutive number, wrong day
        r=read_archive(self.path)
        self.assertEqual((r['losses'],r['gap_count'],r['max_lose_streak'],r['current_lose_streak']), (2,1,2,0))

    def test_multiday_archive_pagination_and_restart(self):
        # More than three days, and more than 100 rows. All game numbers recur.
        with closing(sqlite3.connect(self.path)) as db, db:
            rows=[]
            for i in range(5000):
                at=(self.origin+timedelta(minutes=i)).isoformat()
                suits='♥♥' if i%2 else '♦♦'
                raw=json.dumps([{'position':j+1,'rank':'7','suit':s} for j,s in enumerate(suits)])
                rows.append((str(700000000+i),str(i%1440+1),at,at,at,raw,'CONFIRMED','complete',1,1))
            db.executemany('INSERT INTO observations VALUES(?,?,?,?,?,?,?,?,?,?)',rows)
        a=read_archive(self.path)
        b=read_archive(self.path,limit=100,offset=100)
        c=read_archive(self.path,limit=100,offset=4990)
        self.assertEqual((a['confirmed_games'],a['checked_count'],a['max_lose_streak']),(5000,4999,4999))
        self.assertEqual(len(a['recent']),100)
        self.assertEqual(b['recent'][0]['game_id'],'700004899')
        self.assertEqual(len(c['recent']),10)
        self.assertEqual(read_archive(self.path)['histogram'],a['histogram'])
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM observations').fetchone()[0],5000)

    def test_invalid_card_does_not_count_as_loss(self):
        self.add(0, 1, '♥♥')
        self.add(1, 2, '??')
        self.add(2, 3, '♦♦')
        r=read_archive(self.path)
        self.assertEqual((r['confirmed_games'],r['checked_count'],r['gap_count']), (2,0,1))


if __name__ == '__main__':
    unittest.main()
