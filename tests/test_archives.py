"""Inquiry ledger, paper-roll pulls and desk replay rules."""
from domain import archives, seed
from runtime.errors import BusinessError
from tests.fixtures import CampusTests

JIA, YI = "ROLL-JIA", "ROLL-YI"
DESK, SHIFT = "NORTH-DESK", "AFTERNOON"


class ArchiveTests(CampusTests):
    def setUp(self):
        super().setUp()
        self.campus = seed.CAMPUS
        self.at = seed.NOW

    def roll(self, code=JIA, capacity=8, expires=None):
        return archives.register_roll(self.conn, {
            "roll": code, "campus": self.campus, "capacity": capacity,
            "expires_at": self.at + 86400 if expires is None else expires,
        })

    def inquiry(self, key, outcome, **extra):
        body = {"inquiry": key, "campus": self.campus, "desk": DESK, "outcome": outcome,
                "at": self.at - 100}
        body.update(extra)
        return archives.register_inquiry(self.conn, body)

    def test_answered_keeps_original_first_passage_and_no_route_stays_empty(self):
        self.inquiry("Q1", "answered", first_passage="RAMP")
        self.inquiry("Q2", "no_route")
        located = archives.lookup_inquiry(self.conn, {"inquiry": "Q1"})
        self.assertEqual((located["first_passage"], located["status"]), ("RAMP", "original_answer"))
        empty = archives.lookup_inquiry(self.conn, {"inquiry": "Q2"})
        self.assertIsNone(empty["first_passage"])
        self.assertEqual(empty["status"], "no_route_on_record")

    def test_answered_inquiry_cannot_be_registered_without_passage_evidence(self):
        with self.assertRaisesRegex(BusinessError, "originally recommended"):
            self.inquiry("Q3", "answered")
        with self.assertRaisesRegex(BusinessError, "Inquiry was not registered"):
            archives.lookup_inquiry(self.conn, {"inquiry": "Q3"})

    def test_pending_inquiry_must_carry_a_registered_roll(self):
        with self.assertRaisesRegex(BusinessError, "Archive roll was not registered"):
            self.inquiry("Q4", "pending", roll="ROLL-GHOST")
        self.roll()
        with self.assertRaisesRegex(BusinessError, "pending"):
            self.inquiry("Q4", "pending")

    def test_roll_choice_prefers_more_clearable_cases_then_later_deadline(self):
        self.roll(JIA, capacity=8)
        self.roll(YI, capacity=1, expires=self.at + 3600)
        for index in range(3):
            self.inquiry(f"J{index}", "pending", roll=JIA)
        self.inquiry("Y1", "pending", roll=YI)
        pull = archives.pull_roll(self.conn, {"campus": self.campus, "desk": DESK,
                                              "shift": SHIFT, "at": self.at})
        self.assertEqual(pull["pull"], JIA)
        self.assertEqual(pull["verifiable"], 3)
        self.assertEqual(pull["rejected_rolls"],
                         [{"roll": YI, "verifiable": 1, "expires_at": self.at + 3600,
                           "rejected": "fewer_pending_cases"}])

    def test_late_paper_record_resolves_only_cases_inside_the_pulled_roll(self):
        self.roll(JIA)
        self.roll(YI, expires=self.at + 3600)
        self.inquiry("J1", "pending", roll=JIA)
        self.inquiry("Y1", "pending", roll=YI)
        archives.pull_roll(self.conn, {"campus": self.campus, "desk": DESK,
                                       "shift": SHIFT, "at": self.at})
        with self.assertRaisesRegex(BusinessError, "does not hold"):
            archives.record_paper_answer(self.conn, {"inquiry": "Y1", "shift": SHIFT,
                                                      "first_passage": "RAMP", "at": self.at + 5})
        answered = archives.record_paper_answer(self.conn, {
            "inquiry": "J1", "shift": SHIFT, "first_passage": "ENTRY", "at": self.at + 5})
        self.assertEqual(answered["first_passage"], "ENTRY")
        replay = archives.replay_desk(self.conn, {"campus": self.campus, "desk": DESK,
                                                  "shift": SHIFT})
        by_key = {item["inquiry"]: item for item in replay["results"]}
        self.assertEqual(by_key["J1"]["status"], "original_answer")
        self.assertEqual(by_key["Y1"]["status"], "still_pending")
        self.assertEqual((replay["answered"], replay["no_route"], replay["pending"]), (1, 0, 1))

    def test_expired_roll_cannot_be_pulled_even_when_it_has_pending_cases(self):
        self.roll(YI, capacity=1, expires=self.at - 1)
        self.inquiry("Y1", "pending", roll=YI)
        with self.assertRaisesRegex(BusinessError, "No retained roll"):
            archives.pull_roll(self.conn, {"campus": self.campus, "desk": DESK,
                                           "shift": SHIFT, "at": self.at})

    def test_roll_with_no_waiting_cases_is_ignored_by_the_shift_choice(self):
        self.roll(JIA)
        self.roll(YI, expires=self.at + 3600)
        self.inquiry("J1", "pending", roll=JIA)
        pull = archives.pull_roll(self.conn, {"campus": self.campus, "desk": DESK,
                                              "shift": SHIFT, "at": self.at})
        self.assertEqual(pull["pull"], JIA)
        self.assertEqual(pull["rejected_rolls"], [])

    def test_paper_answer_requires_an_existing_shift_pull(self):
        self.roll(JIA)
        self.inquiry("J1", "pending", roll=JIA)
        with self.assertRaisesRegex(BusinessError, "has not pulled a roll"):
            archives.record_paper_answer(self.conn, {"inquiry": "J1", "shift": SHIFT,
                                                      "first_passage": "RAMP", "at": self.at})

    def test_already_answered_inquiry_refuses_a_second_paper_answer(self):
        self.roll(JIA)
        self.inquiry("J1", "pending", roll=JIA)
        archives.pull_roll(self.conn, {"campus": self.campus, "desk": DESK,
                                       "shift": SHIFT, "at": self.at})
        archives.record_paper_answer(self.conn, {"inquiry": "J1", "shift": SHIFT,
                                                  "first_passage": "RAMP", "at": self.at})
        with self.assertRaisesRegex(BusinessError, "waits for a paper record"):
            archives.record_paper_answer(self.conn, {"inquiry": "J1", "shift": SHIFT,
                                                      "first_passage": "ENTRY", "at": self.at + 1})

    def test_capacity_caps_verifiable_count_even_when_more_cases_wait(self):
        self.roll(YI, capacity=1, expires=self.at + 3600)
        for index in range(2):
            self.inquiry(f"Y{index}", "pending", roll=YI)
        status = archives.roll_status(self.conn, {"campus": self.campus})
        self.assertEqual(status["rolls"][0]["verifiable_now"], 1)
        pull = archives.pull_roll(self.conn, {"campus": self.campus, "desk": DESK,
                                              "shift": SHIFT, "at": self.at})
        self.assertEqual(pull["verifiable"], 1)

    def test_equal_verifiable_counts_break_toward_the_later_return_deadline(self):
        self.roll(JIA, capacity=1, expires=self.at + 3600)
        self.roll(YI, capacity=1, expires=self.at + 7200)
        self.inquiry("J1", "pending", roll=JIA)
        self.inquiry("Y1", "pending", roll=YI)
        pull = archives.pull_roll(self.conn, {"campus": self.campus, "desk": DESK,
                                              "shift": SHIFT, "at": self.at})
        self.assertEqual(pull["pull"], YI)
        self.assertEqual(pull["rejected_rolls"][0]["rejected"], "earlier_return_deadline")
