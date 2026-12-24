"""Regression checks for the sample inputs, graph operations and offline grader."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "cases"))
from vfx_tools import audit, delta, grade, impact, read


def sample(bundle):
    return read(ROOT / "cases" / "inputs" / "dev" / (bundle + ".json"))


def small_graph(width=2048, height=1024):
    return {"deliver": ["FX_A", "FX_B"], "assets": {
        "FX_A": {"refs": ["M_A", "M_A"]},
        "FX_B": {"refs": ["M_A"]},
        "M_A": {"refs": ["FX_A", "T_Main"]},
        "T_Main": {"refs": [], "width": width, "height": height},
        "T_Unused": {"refs": [], "width": 8192, "height": 8192},
    }}


class ResourceChecks(unittest.TestCase):
    def test_ember_mobile(self):
        self.assertEqual(audit(sample("Ember")["current"], "mobile"),
                         ["missing:T_Ember_Core", "oversize:T_Ember_Trail"])

    def test_platform_change(self):
        self.assertEqual(audit(sample("Ember")["current"], "pc"),
                         ["missing:T_Ember_Core"])

    def test_missing_target_still_has_consumers(self):
        self.assertEqual(impact(sample("Ember")["current"], "T_Ember_Core"),
                         ["FX_Ember_Burst", "FX_Ember_Loop"])

    def test_unchanged_issue_excluded_from_delta(self):
        bundle = sample("Frost")
        self.assertTrue(audit(bundle["current"], "mobile"))
        self.assertEqual(delta(bundle, "mobile"), [])

    def test_no_unreferenced_or_false_positive_at_threshold(self):
        self.assertEqual(audit(small_graph(), "mobile"), [])
        self.assertEqual(impact(small_graph(), "T_Unused"), [])

    def test_height_can_exceed_threshold(self):
        self.assertEqual(audit(small_graph(32, 2049), "mobile"), ["oversize:T_Main"])

    def test_width_can_exceed_pc_threshold(self):
        self.assertEqual(audit(small_graph(4097, 8), "pc"), ["oversize:T_Main"])

    def test_cycles_and_shared_node(self):
        graph = small_graph()
        del graph["assets"]["T_Main"]
        self.assertEqual(impact(graph, "T_Main"), ["FX_A", "FX_B"])
        self.assertEqual(audit(graph, "mobile"), ["missing:T_Main"])

    def test_different_problem_on_same_id(self):
        old = small_graph(width=4096)
        new = small_graph()
        del new["assets"]["T_Main"]
        self.assertEqual(delta({"previous": old, "current": new}, "mobile"), ["missing:T_Main"])

    def test_unused_asset_in_real_fixture(self):
        self.assertEqual(audit(sample("Ripple")["current"], "mobile"), [])


class GraderChecks(unittest.TestCase):
    def test_partial_submission(self):
        out = grade("dev", read(ROOT / "cases" / "example.json"))
        self.assertEqual((out["correct"], out["total"], len(out["missing"])), (1, 16, 15))

    def test_duplicate_ids_rejected(self):
        row = read(ROOT / "cases" / "example.json")[0]
        with self.assertRaises(ValueError):
            grade("dev", [row, row])

    def test_repeated_item_is_incorrect(self):
        row = read(ROOT / "cases" / "example.json")[0]
        row["items"].append(row["items"][0])
        self.assertEqual(grade("dev", [row])["failed"], ["D01"])

    def test_unknown_task_rejected(self):
        with self.assertRaises(ValueError):
            grade("dev", [{"id": "unknown", "action": "audit", "items": []}])


if __name__ == "__main__":
    unittest.main()
