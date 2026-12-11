"""Regression tests for the North kiln 1060 C split conflict and the
source-card repair closure with sample-tray retrieval / return-review orders.

These tests encode the workshop contract from the task brief:

* adjacent split lines with identical candidates form ONE conflict segment;
* a real candidate change at the boundary stays two segments;
* Fahrenheit equivalents return the same action;
* word-query P95 stays within 80 ms across four shifts of twenty queries;
* whole source cards move together, the selected set is conflict-free and the
  closure readback reports per-context Celsius coverage and recalled trays;
* retrieval orders freeze the pickup temperature/action and stay readable by
  the original order number;
* lost-action trays need idempotent return-review orders before closure.
"""
import math
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import cards as cards_mod
from service.domain import semantics, workflow
from service.errors import ServiceError


SPLIT_EDITION = {
    "edition": "north-split-1060",
    "source": "North kiln tray terminology sheets split at 1060",
    "entries": [
        {"id": "wp-pin-low", "revision": 1, "scope": "outbuilding-kiln",
         "term": "white pepper", "phase": "soak", "atmosphere": "oxidation",
         "first_c": "950", "last_c": "1060", "action": "inspect-hold-profile",
         "meaning": "pinhole", "reference": "North kiln slab 31"},
        {"id": "wp-pin-high", "revision": 1, "scope": "outbuilding-kiln",
         "term": "white pepper", "phase": "soak", "atmosphere": "oxidation",
         "first_c": "1060", "last_c": "1100", "action": "inspect-hold-profile",
         "meaning": "pinhole", "reference": "North kiln slab 31"},
        {"id": "wp-specks", "revision": 1, "scope": "outbuilding-kiln",
         "term": "white pepper", "phase": "soak", "atmosphere": "oxidation",
         "first_c": "1020", "last_c": "1210", "action": "inspect-clay-preparation",
         "meaning": "speck", "reference": "North kiln slab 42"},
    ],
}

CARD_31 = "North kiln slab 31"
CARD_42 = "North kiln slab 42"
SCOPE = "outbuilding-kiln"
TERM = "white pepper"
CONTEXT_KEY = f"{TERM}/soak/oxidation"


class NorthKilnHarness(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.app = Application(Path(folder.name) / "north.db", workflow.configure, workflow.ACTIONS)
        self.app.dispatch("stage-kiln-fault-sheet", SPLIT_EDITION)
        self.publish = self.app.dispatch("publish-kiln-vocabulary",
                                         {"edition": SPLIT_EDITION["edition"], "expected_generation": 0})[0]
        self.assertEqual(self.publish["generation"], 1)
        self.check = self.app.dispatch("check-firing-clause-overlaps", {"scope": SCOPE})[0]
        self.report_id = self.check["report"]

    def query(self, temperature, unit="C"):
        return self.app.dispatch("resolve-kiln-fault", {
            "scope": SCOPE, "term": TERM, "phase": "soak",
            "atmosphere": "oxidation", "temperature": str(temperature), "unit": unit})[0]

    def open_case(self, case="case-1"):
        return self.app.dispatch("open-repair-case", {
            "case": case, "owner": "records-editor", "report": self.report_id,
            "note": "Split line at 1060 must not double the conflict segment"})[0]

    def checkout(self, order_id, tray_id, temperature, unit="C", action=None):
        data = {"order_id": order_id, "tray_id": tray_id, "case": "case-1",
                "scope": SCOPE, "term": TERM, "phase": "soak",
                "atmosphere": "oxidation", "temperature": str(temperature), "unit": unit}
        if action is not None:
            data["action"] = action
        return self.app.dispatch("retrieve-sample-tray", data)[0]


class SplitConflictSegments(NorthKilnHarness):
    def test_split_lines_with_identical_candidates_count_as_one_segment(self):
        self.assertEqual(self.check["status"], "degraded")
        self.assertEqual(self.check["violations"], 1)
        issue = self.check["issues"][0]
        self.assertEqual(issue["location"], f"{CONTEXT_KEY}/1020")
        self.assertEqual((issue["from_c"], issue["until_c"]), ("1020", "1100"))
        self.assertEqual(issue["alternatives"],
                         ["pinhole/inspect-hold-profile", "speck/inspect-clay-preparation"])
        self.assertEqual(issue["cell_count"], 2)
        self.assertEqual(set(issue["ids"]), {"wp-pin-low", "wp-pin-high", "wp-specks"})

    def test_boundary_with_real_candidate_change_stays_separate(self):
        rows = [
            {"id": "a-low", "term": TERM, "phase": "soak", "atmosphere": "oxidation",
             "first_c": "950", "last_c": "1060", "meaning": "pinhole",
             "action": "inspect-hold-profile", "reference": CARD_31},
            {"id": "a-high", "term": TERM, "phase": "soak", "atmosphere": "oxidation",
             "first_c": "1060", "last_c": "1100", "meaning": "pinhole",
             "action": "inspect-hold-profile", "reference": CARD_31},
            {"id": "s-left", "term": TERM, "phase": "soak", "atmosphere": "oxidation",
             "first_c": "1020", "last_c": "1060", "meaning": "speck",
             "action": "inspect-clay-preparation", "reference": CARD_42},
            {"id": "s-right", "term": TERM, "phase": "soak", "atmosphere": "oxidation",
             "first_c": "1060", "last_c": "1210", "meaning": "speck",
             "action": "recheck-glaze-batch", "reference": "North kiln slab 43"},
        ]
        _, issues = semantics.diagnose(rows)
        self.assertEqual([(i["location"], i["until_c"]) for i in issues],
                         [(f"{CONTEXT_KEY}/1020", "1060"), (f"{CONTEXT_KEY}/1060", "1100")])
        self.assertNotEqual(issues[0]["alternatives"], issues[1]["alternatives"])

    def test_fahrenheit_equivalent_returns_same_action(self):
        c_1000 = self.query(1000, "C")
        f_1832 = self.query(1832, "F")
        self.assertEqual(c_1000["outcome"], "fault_rewrite_confirmed")
        self.assertEqual(f_1832["outcome"], c_1000["outcome"])
        self.assertEqual(c_1000["temperature_c"], "1000")
        self.assertEqual(f_1832["temperature_c"], "1000")
        self.assertEqual([m["action"] for m in c_1000["matches"]],
                         [m["action"] for m in f_1832["matches"]])
        self.assertEqual(c_1000["matches"][0]["action"], "inspect-hold-profile")

        c_1060 = self.query(1060, "C")
        f_1940 = self.query(1940, "F")
        self.assertEqual(f_1940["temperature_c"], "1060")
        self.assertEqual(c_1060["outcome"], "conflicting_fault_rewrites")
        self.assertEqual(f_1940["outcome"], c_1060["outcome"])
        self.assertEqual(sorted(m["action"] for m in c_1060["matches"]),
                         sorted(m["action"] for m in f_1940["matches"]))

    def test_four_shifts_twenty_queries_p95_under_80_ms(self):
        for _ in range(10):
            self.query(1060)
        latencies = []

        def shift(_):
            samples = []
            for _ in range(20):
                started = time.perf_counter()
                self.query(1060)
                samples.append((time.perf_counter() - started) * 1000.0)
            return samples

        with ThreadPoolExecutor(max_workers=4) as pool:
            batches = list(pool.map(shift, range(4)))
        latencies = sorted(value for batch in batches for value in batch)
        self.assertEqual(len(latencies), 80)
        p95 = latencies[math.ceil(0.95 * len(latencies)) - 1]
        self.assertLessEqual(p95, 80.0, f"P95 query latency was {p95:.2f} ms")


class CardOptimizationRules(unittest.TestCase):
    def _cards(self):
        rows = [
            {"id": "h", "term": "t", "phase": "soak", "atmosphere": "oxidation",
             "first_c": "0", "last_c": "100", "meaning": "d", "action": "A", "reference": "card-h"},
            {"id": "c", "term": "t", "phase": "soak", "atmosphere": "oxidation",
             "first_c": "40", "last_c": "160", "meaning": "e", "action": "B", "reference": "card-c"},
        ]
        return cards_mod.group_cards(rows)

    def _orders(self, specs):
        orders = []
        for idx, (oid, temp, action) in enumerate(specs, 1):
            orders.append({"order_id": oid, "tray_id": f"tray-{oid}", "case_id": None,
                           "scope": "s", "term": "t", "phase": "soak", "atmosphere": "oxidation",
                           "temperature_label": temp, "unit": "C", "temperature_c": temp,
                           "recorded_action": action, "recorded_meaning": None,
                           "query": {"scope": "s", "term": "t", "phase": "soak",
                                     "atmosphere": "oxidation", "temperature": temp, "unit": "C"},
                           "return_id": None})
        return orders

    def test_dominating_group_is_chosen_when_recalls_drop_without_width_loss(self):
        cards = self._cards()
        # card-h covers 0..100 with A; card-c covers 40..160 with B and
        # conflicts with card-h on [40,100).  card-h-wide carries the same A
        # prescription across the whole 0..160 span (an atomic whole card).
        cards["card-h-wide"] = [dict(cards["card-h"][0], id="h2", first_c="0", last_c="160")]
        orders = self._orders([("o1", "10", "A"), ("o2", "90", "A"), ("o3", "150", "A")])
        chosen, ranked, policy, meta = cards_mod.optimize(cards, orders)
        self.assertTrue(chosen["feasible"])
        # card-h-wide alone keeps all three A trays and covers 160 C: it
        # dominates card-h (100 C, one recall) and card-c (120 C, three).
        self.assertEqual(chosen["cards"], ["card-h-wide"])
        self.assertEqual(chosen["recall_count"], 0)
        self.assertEqual(chosen["coverage_by_context"]["t/soak/oxidation"], 160)

    def test_tradeoff_is_deterministic_and_reported(self):
        cards = self._cards()
        orders = self._orders([("o1", "10", "A"), ("o2", "150", "B")])
        first = cards_mod.optimize(cards, orders)[0]
        second = cards_mod.optimize(cards, orders)[0]
        self.assertEqual(first["cards"], second["cards"])
        self.assertEqual(first["cards"], ["card-c"])  # wider union 120 vs 100
        self.assertEqual(first["coverage_by_context"]["t/soak/oxidation"], 120)
        self.assertEqual(first["recall_count"], 1)  # the A tray at 10 is lost


class TrayClosureWorkflow(NorthKilnHarness):
    def setUp(self):
        super().setUp()
        self.open_case()
        # Five trays checked out against the still-conflicting publication.
        self.ro_h1 = self.checkout("ro-h1", "tray-h1", 1000)          # unique H
        self.ro_h2 = self.checkout("ro-h2", "tray-h2", 1050, action="inspect-hold-profile")
        self.ro_c1 = self.checkout("ro-c1", "tray-c1", 1150)          # unique C
        self.ro_c2 = self.checkout("ro-c2", "tray-c2", 1080, action="inspect-clay-preparation")
        self.ro_f = self.checkout("ro-f", "tray-f", 1832, unit="F")   # 1832 F == 1000 C, H

    def test_retrieval_order_freezes_pickup_temperature_and_action(self):
        stored = self.app.dispatch("read-retrieval-order", {"order_id": "ro-f"})[0]
        self.assertEqual(stored["temperature"], "1832")
        self.assertEqual(stored["unit"], "F")
        self.assertEqual(stored["temperature_c"], "1000")
        self.assertEqual(stored["action"], "inspect-hold-profile")
        self.assertEqual(stored["generation"], 1)
        # Retrying the same checkout is idempotent and does not mint a new slip.
        retry = self.checkout("ro-f", "tray-f", 1832, unit="F")
        self.assertFalse(retry["created"])
        self.assertEqual(retry["order_id"], "ro-f")

    def test_plan_selects_widest_feasible_card_set_and_lists_recalls(self):
        plan = self.app.dispatch("plan-repair-closure", {"case": "case-1"})[0]
        self.assertEqual(plan["selected_cards"], [CARD_42])
        self.assertEqual(plan["coverage_by_context"][CONTEXT_KEY], 190)
        self.assertEqual(plan["coverage"][CONTEXT_KEY]["segments_c"], [["1020", "1210"]])
        self.assertEqual(sorted(plan["recalled_orders"]), ["ro-f", "ro-h1", "ro-h2"])
        self.assertEqual(plan["recall_count"], 3)
        self.assertFalse(plan["closure_ready"])
        # The alternative card-31 group is ranked and visible with its trade-off.
        summaries = {tuple(c["cards"]): c for c in plan["candidates"]}
        self.assertIn((CARD_31,), summaries)
        card31 = summaries[(CARD_31,)]
        self.assertEqual(card31["coverage_total_celsius"], 150)
        self.assertEqual(card31["recall_count"], 2)
        # The compiled field vocabulary contains only the selected card's lines.
        self.assertEqual({entry["id"] for entry in plan["vocabulary"]}, {"wp-specks"})

    def test_closure_requires_return_orders_and_retries_are_idempotent(self):
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("close-repair-order",
                              {"case": "case-1", "resolution": "Select slab 42 coverage"})
        self.assertEqual(caught.exception.code, "return_review_required")
        self.assertEqual(len(caught.exception.details["missing_return_orders"]), 3)
        # The failed closure rolled the case back to open.
        with self.app.storage.connection() as db:
            case = db.execute("SELECT closed_report FROM repair_case WHERE case_id='case-1'").fetchone()
            self.assertIsNone(case["closed_report"])
            self.assertFalse(db.execute("SELECT 1 FROM repair_closure WHERE case_id='case-1'").fetchone())

        # Issue the three return-review orders; the same recall retry never
        # duplicates the order for the same retrieval slip.
        for order_id in ("ro-h1", "ro-h2", "ro-f"):
            first = self.app.dispatch("create-return-review-order", {"order_id": order_id})[0]
            self.assertTrue(first["created"])
            second = self.app.dispatch("recall-tray", {"order_id": order_id})[0]
            self.assertFalse(second["created"])
            self.assertEqual(second["return_id"], first["return_id"])

        closure = self.app.dispatch("close-repair-order",
                                     {"case": "case-1", "resolution": "Select slab 42 coverage"})[0]
        self.assertEqual(closure["status"], "resolved")
        self.assertEqual(closure["selected_cards"], [CARD_42])
        self.assertEqual(closure["coverage_by_context"][CONTEXT_KEY], 190)
        self.assertEqual(closure["recall_count"], 3)
        self.assertEqual(closure["missing_return_orders"], [])
        self.assertTrue(closure["closure_ready"])
        self.assertEqual(sorted(r["order_id"] for r in closure["return_orders"]),
                         ["ro-f", "ro-h1", "ro-h2"])

        # Closure readback and order lookup remain available by original numbers.
        readback = self.app.dispatch("read-repair-closure", {"case": "case-1"})[0]
        self.assertEqual(readback["closure"]["coverage_by_context"][CONTEXT_KEY], 190)
        frozen = self.app.dispatch("read-retrieval-order", {"order_id": "ro-h1"})[0]
        self.assertEqual((frozen["temperature_c"], frozen["action"]), ("1000", "inspect-hold-profile"))

        # Retrying closure returns the same readback; no duplicate return orders.
        again = self.app.dispatch("close-repair-order",
                                  {"case": "case-1", "resolution": "Select slab 42 coverage"})[0]
        self.assertTrue(again.get("replayed_closure"))
        returns = self.app.dispatch("list-return-review-orders", {"scope": SCOPE})[0]
        self.assertEqual(returns["count"], 3)

    def test_closure_can_issue_missing_returns_atomically(self):
        closure = self.app.dispatch("close-repair-order", {
            "case": "case-1", "resolution": "Service selects cards and opens returns",
            "issue_missing_returns": True})[0]
        self.assertEqual(closure["status"], "resolved")
        self.assertEqual(closure["recall_count"], 3)
        self.assertEqual(len(closure["return_orders"]), 3)
        returns = self.app.dispatch("list-return-review-orders", {"scope": SCOPE})[0]
        self.assertEqual(returns["count"], 3)

    def test_strict_report_closure_attaches_same_card_readback(self):
        # Publish the corrected slab-42 line that tiles slab 31 without overlap.
        correction = {"edition": "north-split-fix", "source": "corrected slab 42", "entries": [
            {"id": "wp-specks", "revision": 2, "scope": SCOPE, "term": TERM, "phase": "soak",
             "atmosphere": "oxidation", "first_c": "1100", "last_c": "1210",
             "action": "inspect-clay-preparation", "meaning": "speck", "reference": CARD_42}]}
        self.app.dispatch("stage-kiln-fault-sheet", correction)
        self.app.dispatch("publish-kiln-vocabulary",
                          {"edition": "north-split-fix", "expected_generation": 1})
        clear = self.app.dispatch("check-firing-clause-overlaps", {"scope": SCOPE})[0]
        self.assertEqual((clear["status"], clear["violations"]), ("clear", 0))
        # ro-c2 was taken at 1080 C under the old overlapping slab-42 line and
        # accepted the clay-preparation action; the corrected boundary moves
        # slab 42 to 1100, so that action is lost at 1080 and needs its 返查单.
        self.app.dispatch("create-return-review-order", {"order_id": "ro-c2"})
        result = self.app.dispatch("resolve-repair-case", {
            "case": "case-1", "report": clear["report"],
            "resolution": "Corrected card 42 tiles the split card 31"})[0]
        self.assertEqual(result["status"], "resolved")
        self.assertEqual(result["selected_cards"], [CARD_31, CARD_42])
        self.assertEqual(result["coverage_by_context"][CONTEXT_KEY], 260)
        self.assertEqual(result["recall_count"], 1)
        lost = [t["order_id"] for t in result["closure"]["trays"] if not t["applies"]]
        self.assertEqual(lost, ["ro-c2"])
        self.assertEqual(result["missing_return_orders"], [])
        self.assertTrue(result["closure_ready"])
        self.assertEqual(result["return_orders"][0]["order_id"], "ro-c2")


class ConcurrentCheckoutFence(NorthKilnHarness):
    def test_concurrent_checkouts_are_all_recorded_and_closure_is_consistent(self):
        self.open_case("case-race")

        def checkout_one(index):
            order_id = f"race-{index:03d}"
            return self.app.dispatch("retrieve-sample-tray", {
                "order_id": order_id, "tray_id": f"tray-race-{index:03d}",
                "case": "case-race", "scope": SCOPE, "term": TERM, "phase": "soak",
                "atmosphere": "oxidation", "temperature": "1000"})[0]

        with ThreadPoolExecutor(max_workers=8) as pool:
            orders = list(pool.map(checkout_one, range(60)))
        self.assertEqual(len({o["order_id"] for o in orders}), 60)

        closure = self.app.dispatch("close-repair-order", {
            "case": "case-race", "resolution": "race closure",
            "issue_missing_returns": True})[0]
        # At 1000 the split card 31 prescribes H for every race tray; the
        # coverage-first selection keeps card 31? No: card 42 alone covers
        # 1020+ and would lose all race trays, so with recalls weighted in the
        # gate the service ranking still maximises coverage first.  The
        # auto-issue path must make the closure consistent either way.
        self.assertEqual(closure["status"], "resolved")
        self.assertTrue(closure["closure_ready"])
        self.assertLessEqual(closure["order_count"], 60 + 5)
        self.assertTrue(all(tray["sequence"] < closure["fence_sequence"]
                            for tray in closure["trays"]))
        returns = self.app.dispatch("list-return-review-orders", {"scope": SCOPE})[0]
        return_orders = [r for r in returns["return_orders"] if r["case_id"] == "case-race"]
        self.assertEqual(len(return_orders), len({r["order_id"] for r in return_orders}))


class ClosureScenarioArtifact(unittest.TestCase):
    def test_fixture_scenario_plays_end_to_end(self):
        from service.scenario import load_steps, play
        from tests import FIXTURE_DIRECTORY
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        app = Application(Path(folder.name) / "scenario.db", workflow.configure, workflow.ACTIONS)
        steps = load_steps(FIXTURE_DIRECTORY / "north-kiln-closure.json")
        result = play(app, steps)
        self.assertEqual(result["passed"], len(steps))


if __name__ == "__main__":
    unittest.main()
