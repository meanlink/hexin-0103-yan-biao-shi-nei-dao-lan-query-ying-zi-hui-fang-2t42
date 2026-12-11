"""Threaded roll pulls, idempotency, role gates and the 1200-inquiry replay budget."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from domain import seed
from domain.seed import CAMPUS, NOW
from runtime.dispatch import invoke
from runtime.errors import BusinessError
from runtime.storage import connect

JIA, YI = "ROLL-JIA", "ROLL-YI"
DESK, SHIFT = "NORTH-DESK", "AFTERNOON"
REPLAY_BUDGET_MS = 500
INQUIRY_VOLUME = 1200


class ArchiveDispatchTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.database = Path(folder) / "desk.sqlite3"
        with connect(self.database) as conn:
            seed.seed(conn)
            conn.commit()

    def call(self, command, body, role="operator", key=None):
        return invoke(command, body, role, path=self.database, request_key=key)

    def register_rolls(self):
        self.call("register-archive-roll", {"roll": JIA, "campus": CAMPUS, "capacity": 8,
                                            "expires_at": NOW + 86400})
        self.call("register-archive-roll", {"roll": YI, "campus": CAMPUS, "capacity": 1,
                                            "expires_at": NOW + 3600})

    def pending(self, key, roll):
        return self.call("register-desk-inquiry",
                         {"inquiry": key, "campus": CAMPUS, "desk": DESK, "outcome": "pending",
                          "roll": roll, "at": NOW - 100})

    def pull(self, at=NOW):
        return self.call("pull-shift-roll", {"campus": CAMPUS, "desk": DESK,
                                             "shift": SHIFT, "at": at})

    def test_two_guards_pulling_together_consume_only_one_slot(self):
        self.register_rolls()
        self.pending("J1", JIA)
        self.pending("Y1", YI)

        def attempt(post):
            try:
                return self.pull(), None
            except BusinessError as error:
                return None, error.status

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(attempt, (1, 2)))
        pulls = [item[0] for item in outcomes if item[0]]
        refused = [item[1] for item in outcomes if item[1]]
        self.assertEqual(len(pulls), 1)
        self.assertEqual(pulls[0]["pull"], JIA)
        self.assertEqual(refused, [409])
        with self.assertRaisesRegex(BusinessError, "already holds one roll"):
            self.pull()
        stored = connect(self.database).execute("SELECT count(*) FROM roll_pulls").fetchone()[0]
        self.assertEqual(stored, 1)

    def test_repeated_pull_with_same_idempotency_key_replays_the_receipt(self):
        self.register_rolls()
        self.pending("J1", JIA)
        body = {"campus": CAMPUS, "desk": DESK, "shift": SHIFT, "at": NOW}
        first = self.call("pull-shift-roll", body, key="DESK-RECEIPT")
        second = self.call("pull-shift-roll", body, key="DESK-RECEIPT")
        self.assertEqual(first, second)
        with self.assertRaisesRegex(BusinessError, "different body"):
            self.call("pull-shift-roll", {**body, "at": NOW + 1}, key="DESK-RECEIPT")

    def test_viewer_can_replay_but_cannot_register_or_pull(self):
        self.register_rolls()
        with self.assertRaises(BusinessError) as denied:
            self.call("register-desk-inquiry",
                      {"inquiry": "Q1", "campus": CAMPUS, "desk": DESK, "outcome": "no_route",
                       "at": NOW}, role="viewer")
        self.assertEqual(denied.exception.status, 403)
        with self.assertRaises(BusinessError) as denied:
            self.call("pull-shift-roll", {"campus": CAMPUS, "desk": DESK, "shift": SHIFT,
                                          "at": NOW}, role="viewer")
        self.assertEqual(denied.exception.status, 403)
        replay = self.call("replay-desk", {"campus": CAMPUS, "desk": DESK}, role="viewer")
        self.assertEqual(replay["total"], 0)

    def test_late_paper_registration_then_replay_finds_the_original_answer(self):
        self.register_rolls()
        for index in range(3):
            self.pending(f"J{index}", JIA)
        self.pending("Y1", YI)
        self.call("register-desk-inquiry",
                  {"inquiry": "N1", "campus": CAMPUS, "desk": DESK, "outcome": "no_route",
                   "at": NOW - 90})
        self.pull()
        self.call("record-paper-answer", {"inquiry": "J1", "shift": SHIFT,
                                          "first_passage": "RAMP", "at": NOW + 40})
        replay = self.call("replay-desk", {"campus": CAMPUS, "desk": DESK, "shift": SHIFT})
        self.assertEqual((replay["answered"], replay["no_route"], replay["pending"]), (1, 1, 3))
        located = self.call("lookup-desk-inquiry", {"inquiry": "J1", "shift": SHIFT})
        self.assertEqual(located["first_passage"], "RAMP")
        self.assertEqual(located["status"], "original_answer")
        still = self.call("lookup-desk-inquiry", {"inquiry": "Y1", "shift": SHIFT})
        self.assertEqual(still["status"], "still_pending")
        self.assertEqual(replay["pull"]["roll"], JIA)

    def test_full_period_replay_of_1200_inquiries_finishes_inside_500ms(self):
        self.register_rolls()
        batch = [
            {"inquiry": f"Q-{index:04d}", "campus": CAMPUS, "desk": DESK,
             "outcome": "answered", "first_passage": "RAMP", "at": NOW - INQUIRY_VOLUME + index}
            if index % 3 == 0
            else {"inquiry": f"Q-{index:04d}", "campus": CAMPUS, "desk": DESK,
                  "outcome": "no_route", "at": NOW - INQUIRY_VOLUME + index}
            for index in range(INQUIRY_VOLUME)
        ]
        with connect(self.database) as conn:
            conn.executemany(
                "INSERT INTO inquiry_ledger VALUES(?,?,?,?,?,?,?,?)",
                [(row["inquiry"], row["campus"], row["desk"], row["outcome"],
                  row.get("first_passage"), None, row["at"], None) for row in batch],
            )
            conn.commit()
        started = time.perf_counter()
        replay = self.call("replay-desk", {"campus": CAMPUS, "desk": DESK, "shift": None},
                           role="viewer")
        elapsed_ms = (time.perf_counter() - started) * 1000
        self.assertEqual(replay["total"], INQUIRY_VOLUME)
        self.assertEqual(replay["answered"] + replay["no_route"], INQUIRY_VOLUME)
        self.assertLess(elapsed_ms, REPLAY_BUDGET_MS)


if __name__ == "__main__":
    unittest.main()
