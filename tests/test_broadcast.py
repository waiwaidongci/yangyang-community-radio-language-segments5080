"""Three-station simulcast rosters, Pareto tradeoffs and idempotent reservations."""
import json
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import broadcast, workflow
from service.errors import ServiceError

STATIONS = ("jia-fm", "yi-fm", "bing-fm")


def piece(station, index, language, sessions=None):
    return {"piece": f"{station}-{index:02d}", "language": language,
            "sessions": list(range(1, 13)) if sessions is None else sessions}


def station(station, languages, sessions_by_piece=None):
    return {"station": station, "pieces": [
        piece(station, index, language,
              None if sessions_by_piece is None else sessions_by_piece[index])
        for index, language in enumerate(languages)]}


def roster_payload(roster, stations):
    return {"roster": roster, "stations": stations}


def uniform(roster="weekend-roster"):
    return roster_payload(roster, [station(name, ["zh"] * 12) for name in STATIONS])


def distinct(roster="weekend-roster"):
    pattern = ["zh", "es", "en"] * 4
    return roster_payload(roster, [station(name, pattern) for name in STATIONS])


class SchedulerTests(unittest.TestCase):
    def test_uniform_languages_save_a_booth_every_session(self):
        points = broadcast.plan(broadcast._intake(uniform())[2])
        self.assertEqual([(p[0], p[1]) for p in points], [(12, 0)])

    def test_distinct_languages_offer_an_all_special_frontier_point(self):
        points = broadcast.plan(broadcast._intake(distinct())[2])
        metrics = [(p[0], p[1]) for p in points]
        self.assertIn((0, 12), metrics)
        # Saved booths and specials trade off: booths descend as specials ascend.
        for earlier, later in zip(metrics, metrics[1:]):
            self.assertGreater(earlier[0], later[0])
            self.assertLess(earlier[1], later[1])

    def test_every_schedule_uses_each_piece_once_in_a_playable_session(self):
        payload = distinct()
        points = broadcast.plan(broadcast._intake(payload)[2])
        stations = payload["stations"]
        for saved_booths, specials, matrix in points:
            for station_index in range(3):
                self.assertEqual(sorted(matrix[station_index]), list(range(12)))
            for session in range(12):
                for station_index in range(3):
                    chosen = stations[station_index]["pieces"][matrix[station_index][session]]
                    self.assertIn(session + 1, chosen["sessions"])

    def test_session_cannot_save_a_booth_and_open_a_special_together(self):
        points = broadcast.plan(broadcast._intake(distinct())[2])
        for saved_booths, specials, _ in points:
            self.assertLessEqual(saved_booths + specials, 12)

    def test_infeasible_session_windows_are_rejected_without_state(self):
        broken = [[1], [1]] + [[session] for session in range(3, 13)]
        payload = roster_payload("broken", [
            station("jia-fm", ["zh"] * 12, broken),
            station("yi-fm", ["en"] * 12),
            station("bing-fm", ["fr"] * 12),
        ])
        self.assertEqual(broadcast.plan(broadcast._intake(payload)[2]), [])

    def test_pinned_pieces_keep_the_unique_layout_feasible(self):
        pinned = [[session] for session in range(1, 13)]
        payload = roster_payload("pinned", [
            station(name, ["zh", "es", "en"] * 4, pinned) for name in STATIONS])
        points = broadcast.plan(broadcast._intake(payload)[2])
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0][2][0], list(range(12)))


class RosterApplicationTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "broadcast.sqlite3"
        self.app = Application(self.db, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)

    def call(self, action, data, request_id=None):
        return self.app.dispatch(action, data, request_id)[0]

    def test_plan_persists_options_and_books_chosen_resources(self):
        planned = self.call("plan-simulcast-roster", distinct())
        self.assertTrue(planned["feasible"])
        self.assertEqual(planned["sessions"], 12)
        option = planned["options"][-1]  # most specials, fewest saved booths
        booked = self.call("book-simulcast-resources", {
            "roster": planned["roster"], "booking": "duty-desk-1",
            "option_digest": option["digest"]})
        self.assertFalse(booked["replayed"])
        self.assertEqual(booked["specials"], option["specials"])
        # Two booth seats normally, one when 甲 and 乙 share a language.
        self.assertEqual(booked["booth_seats"], 24 - option["saved_booths"])
        self.assertEqual(len(booked["booths"]), 12)
        special_sessions = set(booked["specials_list"])
        saved_sessions = {row["session"] for row in booked["booths"] if row["seats"] == 1}
        # A special session can never also be a saved-booth session.
        self.assertFalse(special_sessions & saved_sessions)
        view = self.call("read-simulcast-roster", {"roster": planned["roster"]})
        self.assertTrue(view["booked"])
        self.assertEqual(view["booking"]["receipt"], booked["receipt"])

    def test_infeasible_roster_persists_nothing(self):
        broken = [[1], [1]] + [[session] for session in range(3, 13)]
        payload = roster_payload("broken", [
            station("jia-fm", ["zh"] * 12, broken),
            station("yi-fm", ["en"] * 12),
            station("bing-fm", ["fr"] * 12),
        ])
        with self.assertRaises(ServiceError) as caught:
            self.call("plan-simulcast-roster", payload)
        self.assertEqual(caught.exception.code, "roster_infeasible")
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM broadcast_rosters").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM broadcast_pieces").fetchone()[0], 0)

    def test_duplicate_roster_identifier_conflicts(self):
        self.call("plan-simulcast-roster", uniform())
        with self.assertRaises(ServiceError) as caught:
            self.call("plan-simulcast-roster", uniform())
        self.assertEqual(caught.exception.code, "roster_exists")

    def test_booking_unknown_option_is_rejected(self):
        planned = self.call("plan-simulcast-roster", uniform())
        with self.assertRaises(ServiceError) as caught:
            self.call("book-simulcast-resources", {
                "roster": planned["roster"], "booking": "duty-desk-1",
                "option_digest": "f" * 32})
        self.assertEqual(caught.exception.code, "option_unknown")
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM broadcast_reservations").fetchone()[0], 0)

    def test_rebook_with_another_option_conflicts(self):
        planned = self.call("plan-simulcast-roster", distinct())
        first, second = planned["options"][0], planned["options"][-1]
        self.call("book-simulcast-resources", {
            "roster": planned["roster"], "booking": "desk-a", "option_digest": first["digest"]})
        with self.assertRaises(ServiceError) as caught:
            self.call("book-simulcast-resources", {
                "roster": planned["roster"], "booking": "desk-b", "option_digest": second["digest"]})
        self.assertEqual(caught.exception.code, "reservation_conflict")

    def test_validation_rejects_wrong_station_and_piece_counts(self):
        bad = {"roster": "bad", "stations": [station("jia-fm", ["zh"] * 12)]}
        with self.assertRaises(ServiceError) as caught:
            self.call("plan-simulcast-roster", bad)
        self.assertEqual(caught.exception.status, 422)
        short = roster_payload("short", [
            station(name, ["zh"] * 11) for name in STATIONS])
        with self.assertRaises(ServiceError):
            self.call("plan-simulcast-roster", short)


class ConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "broadcast.sqlite3"
        self.app = Application(self.db, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)

    def test_four_concurrent_clerk_retry_books_only_one_reservation(self):
        planned = self.app.dispatch("plan-simulcast-roster", distinct())[0]
        option = planned["options"][0]
        body = {"roster": planned["roster"], "booking": "shared-booking",
                "option_digest": option["digest"]}

        def attempt(_):
            return self.app.dispatch("book-simulcast-resources", body, "booking-key-1")

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(attempt, range(16)))
        applied = [response for response, replayed in results if not replayed]
        replays = [response for response, replayed in results if replayed]
        self.assertEqual(len(applied), 1)
        self.assertEqual(len(replays), 15)
        receipts = {response["receipt"] for response, _ in results}
        self.assertEqual(len(receipts), 1)
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM broadcast_reservations").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM service_receipt").fetchone()[0], 1)

    def test_read_back_is_a_primary_key_lookup_under_120_ms(self):
        planned = self.app.dispatch("plan-simulcast-roster", distinct())[0]
        body = {"roster": planned["roster"]}
        # Warm the connection path and SQLite cache.
        for _ in range(10):
            self.app.dispatch("read-simulcast-roster", body)
        samples = []
        for _ in range(60):
            start = time.perf_counter()
            self.app.dispatch("read-simulcast-roster", body)
            samples.append((time.perf_counter() - start) * 1000)
        p95 = statistics.quantiles(samples, n=20)[18]  # 95th percentile
        self.assertLess(p95, 120.0, f"p95 read latency was {p95:.1f} ms")


if __name__ == "__main__":
    unittest.main()
