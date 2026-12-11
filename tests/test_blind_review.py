"""Blind paired-comparison staging: exact statistics, planning and staging."""
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import blind_review
from service.domain.workflow import ACTIONS, configure
from service.errors import ServiceError


def entrant(identity, kind="entry", ports=None):
    return {"id": identity, "kind": kind, "scale": 250, "material": "resin",
            "ports": ports or {"north": "wall", "east": "ridge", "south": "wall", "west": "wall"}}


LEFT = {"cell": "left", "x": 1, "y": 1, "kind": "entry", "fixed_ports": {"west": "wall"}}
RIGHT = {"cell": "right", "x": 2, "y": 1, "kind": "entry", "fixed_ports": {"east": "wall"}}
LAYOUT = {"layout": "bench", "cells": [LEFT, RIGHT]}


class Statistics(unittest.TestCase):
    def test_effective_resistance_matches_series_and_parallel(self):
        nodes = ["a", "b", "c"]
        self.assertEqual(blind_review.resistance(nodes, {("a", "b"): 1, ("b", "c"): 1}, "a", "c"), 2)
        self.assertEqual(blind_review.resistance(nodes, {("a", "b"): 2}, "a", "b"), Fraction(1, 2))

    def test_worst_bound_scans_one_absence_and_detects_bridges(self):
        nodes = ["a", "b", "c"]
        bridge = {("a", "b"): 1, ("b", "c"): 1}
        self.assertIsNone(blind_review.worst_bound(nodes, bridge, "a", "c"))
        ring = {("a", "b"): 1, ("b", "c"): 1, ("c", "a"): 1}
        self.assertEqual(blind_review.worst_bound(nodes, ring, "a", "b"), 2)
        self.assertTrue(blind_review.two_edge_connected(nodes, ring))

    def test_blue_recovers_contrast_and_order_follows_first_minus_second(self):
        nodes = ["a", "b", "c"]
        readings = [("a", "b", 3), ("a", "c", 1), ("b", "c", -2)]
        self.assertEqual(blind_review.estimate(nodes, readings, "a", "b"), 3)
        self.assertEqual(blind_review.estimate(nodes, readings, "b", "a"), -3)
        self.assertEqual(blind_review.estimate(nodes, readings, "c", "b"), 2)


class Staging(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / "review.sqlite3", configure, ACTIONS)
        self.tiles = [entrant(name) for name in ("amber", "birch", "cedar", "dune")]

    def open(self, parties, needs=2, layouts=None, **extra):
        payload = {"sheet_id": "S1", "tiles": self.tiles,
                   "appearances": {tile["id"]: needs for tile in self.tiles},
                   "layouts": layouts or [LAYOUT],
                   "parties": parties} | extra
        return self.app.dispatch("open-blind-review", payload)[0]

    def test_every_session_is_two_distinct_fitting_tiles_with_exact_counts(self):
        sheet = self.open([{"name": "teaching", "pair": ["amber", "birch"], "cap": 2},
                           {"name": "studio", "pair": ["amber", "cedar"], "cap": 2}])
        counts = {tile["id"]: 0 for tile in self.tiles}
        for session in sheet["sessions"]:
            self.assertNotEqual(session["first"], session["second"])
            counts[session["first"]] += 1
            counts[session["second"]] += 1
            self.assertEqual(session["first_seams"][1], session["second_seams"][3])
        self.assertEqual(counts, {tile["id"]: 2 for tile in self.tiles})
        self.assertEqual(len(sheet["sessions"]), 4)
        self.assertEqual(sheet["status"], "ready")

    def test_example_reports_tight_bounds_and_an_unmet_cap(self):
        sheet = self.open([{"name": "teaching", "pair": ["amber", "birch"], "cap": 2},
                           {"name": "studio", "pair": ["amber", "cedar"], "cap": 2}])
        claims = {party["name"]: party for party in sheet["promised"]["parties"]}
        # The four-session cycle has two Pareto-optimal labelings: (3, 2) and
        # (2, 3).  Either way one party is exactly at its cap, the other is one
        # squared point over, and no sheet can improve one without hurting the
        # other.
        bounds = sorted(claims[name]["bound"]["num"] for name in claims)
        excess = sorted(claims[name]["excess"]["num"] for name in claims)
        self.assertEqual(bounds, [2, 3])
        self.assertEqual(excess, [0, 1])
        self.maxDiff = None
        for name in claims:
            self.assertEqual(claims[name]["within_cap"], claims[name]["bound"]["num"] <= 2)
        self.assertFalse(sheet["promised"]["feasible"])

    def test_an_unestimable_layout_is_refused(self):
        with self.assertRaises(ServiceError) as failed:
            self.open([{"name": "teaching", "pair": ["amber", "birch"], "cap": 2}], needs=1)
        self.assertEqual(failed.exception.code, "staging_unavailable")

    def test_loan_receipt_records_order_and_replays(self):
        self.open([{"name": "teaching", "pair": ["amber", "birch"]}])
        loan = self.app.dispatch("checkout-blind-review",
                                 {"sheet_id": "S1", "receipt": "R1", "session": "S1",
                                  "reader": "ruth", "at": 100})[0]
        self.assertEqual(loan["order"], [loan["first"], loan["second"]])
        self.assertEqual(self.app.dispatch("checkout-blind-review",
                                           {"sheet_id": "S1", "receipt": "R1", "session": "S1",
                                            "reader": "ruth", "at": 100})[0], loan)
        with self.assertRaises(ServiceError) as failed:
            self.app.dispatch("checkout-blind-review",
                              {"sheet_id": "S1", "receipt": "R1", "session": "S2",
                               "reader": "ruth", "at": 100})
        self.assertEqual(failed.exception.code, "loan_conflict")

    def test_scores_are_idempotent_by_receipt_and_conflicts_are_visible(self):
        self.open([{"name": "teaching", "pair": ["amber", "birch"]}])
        for number in range(1, 5):
            self.app.dispatch("checkout-blind-review",
                              {"sheet_id": "S1", "receipt": f"R{number}", "session": f"S{number}",
                               "at": 100})
        scored = self.app.dispatch("score-blind-review", {"receipt": "R1", "score": 2})[0]
        self.assertEqual(scored["reading"], {"first": scored["first"], "second": scored["second"], "score": 2})
        self.assertEqual(self.app.dispatch("score-blind-review", {"receipt": "R1", "score": 2})[0], scored)
        with self.assertRaises(ServiceError) as failed:
            self.app.dispatch("score-blind-review", {"receipt": "R1", "score": -1})
        self.assertEqual(failed.exception.code, "score_conflict")

    def test_late_reading_is_filed_against_the_actual_loan(self):
        sheet = self.open([{"name": "teaching", "pair": ["amber", "birch"]}])
        issued = sheet["sessions"][0]
        self.app.dispatch("checkout-blind-review",
                          {"sheet_id": "S1", "receipt": "R1", "session": issued["session"], "at": 100})
        late = self.app.dispatch("score-blind-review", {"receipt": "R1", "score": 5, "at": 500})[0]
        self.assertEqual(late["first"], issued["first"])
        self.assertEqual(late["second"], issued["second"])

    def test_empty_seat_still_leaves_every_pair_estimable(self):
        sheet = self.open([{"name": "teaching", "pair": ["amber", "birch"]}])
        for session in sheet["sessions"][1:]:
            self.app.dispatch("checkout-blind-review",
                              {"sheet_id": "S1", "receipt": "R" + session["session"],
                               "session": session["session"], "at": 100})
            self.app.dispatch("score-blind-review", {"receipt": "R" + session["session"], "score": 1})
        closing = self.app.dispatch("report-blind-review", {"sheet_id": "S1"})[0]
        self.assertTrue(all(not item["missing"] for item in closing["contrasts"]))
        for party in closing["parties"]:
            self.assertFalse(party["missing"])
            self.assertIsNotNone(party["difference"])

    def test_missing_contrast_is_marked_for_one_party_only(self):
        # Six appearances each make two disjoint triangles (two-edge-connected
        # already), so we can hold exactly one triangle and still keep its
        # three tiles mutually estimable.
        sheet = self.open([{"name": "teaching", "pair": ["amber", "birch"]},
                           {"name": "studio", "pair": ["amber", "cedar"]}], needs=3)
        held = {session["session"]: session for session in sheet["sessions"]}
        # Hold only sessions among amber/birch/dune: teaching's amber-birch
        # contrast stays estimable, while cedar is isolated for studio.
        group = ("amber", "birch", "dune")
        first_triangle = [session for session in sheet["sessions"]
                          if session["first"] in group and session["second"] in group]
        self.assertEqual({frozenset((session["first"], session["second"]))
                          for session in first_triangle},
                         {frozenset(("amber", "birch")), frozenset(("amber", "dune")),
                          frozenset(("birch", "dune"))})
        for session in first_triangle:
            self.app.dispatch("checkout-blind-review",
                              {"sheet_id": "S1", "receipt": "R" + session["session"],
                               "session": session["session"], "at": 100})
            self.app.dispatch("score-blind-review",
                              {"receipt": "R" + session["session"], "score": 1})
        closing = self.app.dispatch("report-blind-review", {"sheet_id": "S1"})[0]
        parties = {party["name"]: party for party in closing["parties"]}
        self.assertFalse(parties["teaching"]["missing"])
        self.assertTrue(parties["studio"]["missing"])
        self.assertEqual(closing["calibration"]["variance"], 1)


    def test_sealed_tile_is_swapped_out_of_unclaimed_sessions(self):
        tiles = [entrant(name) for name in ("amber", "birch", "cedar", "dune", "elm")]
        sheet = self.app.dispatch("open-blind-review",
                                  {"sheet_id": "S1", "tiles": tiles,
                                   "appearances": {tile["id"]: 2 for tile in tiles},
                                   "layouts": [LAYOUT],
                                   "parties": [{"name": "teaching", "pair": ["amber", "birch"], "cap": 2},
                                               {"name": "studio", "pair": ["amber", "cedar"], "cap": 2}]})[0]
        app = self.app
        app.dispatch("checkout-blind-review",
                     {"sheet_id": "S1", "receipt": "R1", "session": "S1", "at": 100})
        stamped = app.dispatch("seal-blind-review-tile", {"sheet_id": "S1", "tile": "elm", "at": 110})[0]
        self.assertEqual(stamped["status"], "ready")
        pairs = {frozenset((item["first"], item["second"])) for item in stamped["sessions"]}
        self.assertNotIn("elm", {tile for pair in pairs for tile in pair})
        promised = {party["name"]: party["bound"] for party in stamped["promised"]["parties"]}
        bounds = {party["name"]: party["bound"] for party in stamped["bounds"]["parties"]}
        for name in promised:
            self.assertLessEqual(blind_review.exact(bounds[name], "bound"),
                                 blind_review.exact(promised[name], "bound"))

    def test_unavoidable_seal_pauses_remaining_seats(self):
        app = self.app
        pair = [entrant("amber"), entrant("birch")]
        app.dispatch("open-blind-review",
                     {"sheet_id": "S1", "tiles": pair,
                      "appearances": {"amber": 2, "birch": 2},
                      "layouts": [LAYOUT],
                      "parties": [{"name": "teaching", "pair": ["amber", "birch"], "cap": 2}]})
        app.dispatch("checkout-blind-review",
                     {"sheet_id": "S1", "receipt": "R1", "session": "S1", "at": 100})
        paused = app.dispatch("seal-blind-review-tile", {"sheet_id": "S1", "tile": "amber", "at": 110})[0]
        self.assertEqual(paused["status"], "paused")
        with self.assertRaises(ServiceError) as failed:
            app.dispatch("checkout-blind-review",
                         {"sheet_id": "S1", "receipt": "R2", "session": "S2", "at": 120})
        self.assertIn(failed.exception.code, {"staging_paused", "session_unknown"})
        app.dispatch("score-blind-review", {"receipt": "R1", "score": 2})
        closing = app.dispatch("report-blind-review", {"sheet_id": "S1"})[0]
        self.assertEqual(closing["issued_sessions"], 1)
        self.assertEqual(closing["scored_sessions"], 1)


    def test_concurrent_conflicting_scores_keep_exactly_one(self):
        from concurrent.futures import ThreadPoolExecutor
        app = self.app
        app.dispatch("open-blind-review",
                     {"sheet_id": "S1", "tiles": self.tiles,
                      "appearances": {tile["id"]: 2 for tile in self.tiles},
                      "layouts": [LAYOUT],
                      "parties": [{"name": "teaching", "pair": ["amber", "birch"]}]})
        app.dispatch("checkout-blind-review",
                     {"sheet_id": "S1", "receipt": "R1", "session": "S1", "at": 100})

        def attempt(score):
            try:
                return app.dispatch("score-blind-review", {"receipt": "R1", "score": score})[0]["score"]
            except ServiceError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(attempt, [2, -3, 4, -5, 6, 7, 8, 9]))
        accepted = [value for value in results if isinstance(value, int)]
        self.assertEqual(len(accepted), 1)
        self.assertEqual(set(results) - set(accepted), {"score_conflict"})
        closing = app.dispatch("report-blind-review", {"sheet_id": "S1"})[0]
        self.assertEqual(closing["scored_sessions"], 1)


    def test_parallel_read_back_is_well_under_100ms(self):
        import time
        from concurrent.futures import ThreadPoolExecutor
        from service.domain.workflow import READ_ACTIONS
        app = Application(self.app.storage.path, configure, ACTIONS, (), READ_ACTIONS)
        app.dispatch("open-blind-review",
                     {"sheet_id": "S1", "tiles": self.tiles,
                      "appearances": {tile["id"]: 2 for tile in self.tiles},
                      "layouts": [LAYOUT],
                      "parties": [{"name": "teaching", "pair": ["amber", "birch"], "cap": 2},
                                  {"name": "studio", "pair": ["amber", "cedar"], "cap": 2}]})

        def timed(_):
            start = time.perf_counter()
            result = app.dispatch("read-blind-review", {"sheet_id": "S1"})[0]
            elapsed = (time.perf_counter() - start) * 1000
            return elapsed, result

        with ThreadPoolExecutor(max_workers=20) as pool:
            runs = list(pool.map(timed, range(20)))
        self.assertLessEqual(sum(elapsed < 100 for elapsed, _ in runs), 20)
        self.assertGreaterEqual(sum(elapsed < 100 for elapsed, _ in runs), 19)
        self.assertEqual(runs[0][1]["sessions"], runs[-1][1]["sessions"])
        self.assertEqual(runs[0][1]["promised"], runs[-1][1]["promised"])


if __name__ == "__main__":
    unittest.main()
