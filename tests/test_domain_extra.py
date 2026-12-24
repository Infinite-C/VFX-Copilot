"""Independent domain, path-finding, validation, and policy/version tests on synthetic temporary graphs."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from backend.app.domain import (
    audit_items,
    build_impact_evidence,
    build_issue_evidence,
    delta_items,
    explain_path,
    impact_items,
    verify_path,
)
from backend.app.snapshot_adapter import (
    BundleNotFoundError,
    JsonSnapshotRepository,
    SnapshotValidationError,
    validate_bundle,
    validate_snapshot,
)


def make_custom_policy(mobile_limit: int = 1024, pc_limit: int = 2048) -> dict:
    return {
        "limits_px": {"mobile": mobile_limit, "pc": pc_limit},
        "terms": {"手游": "mobile", "桌面": "pc", "主贴图": "Primary"},
    }


def make_synthetic_graph() -> dict:
    """Builds a temporary synthetic VFX dependency graph with:
    - Mutual cycle: FX_Alpha -> M_Shared -> M_Sub -> M_Shared
    - Duplicate refs: FX_Alpha -> [M_Shared, M_Shared, M_Tie_B, M_Tie_A]
    - Shortest-path tie: FX_Alpha -> M_Tie_B -> T_Tie and FX_Alpha -> M_Tie_A -> T_Tie
    - Exact boundary texture: T_Boundary (1024 x 1024)
    - Oversize texture on mobile only: T_Mid (512 x 2048)
    - Missing leaf texture: T_Broken (referenced by M_Sub, absent from assets)
    - Unreferenced orphan chain: FX_NotDelivered -> M_Orphan -> T_HugeOrphan (8192 x 8192)
    """
    return {
        "deliver": ["FX_Alpha", "FX_Beta"],
        "assets": {
            "FX_Alpha": {"refs": ["M_Shared", "M_Shared", "M_Tie_B", "M_Tie_A"]},
            "FX_Beta": {"refs": ["M_Shared"]},
            "M_Shared": {"refs": ["M_Sub", "T_Boundary"]},
            "M_Sub": {"refs": ["M_Shared", "T_Mid", "T_Broken"]},
            "M_Tie_B": {"refs": ["T_Tie"]},
            "M_Tie_A": {"refs": ["T_Tie"]},
            "T_Boundary": {"refs": [], "width": 1024, "height": 1024},
            "T_Mid": {"refs": [], "width": 512, "height": 2048},
            "T_Tie": {"refs": [], "width": 256, "height": 256},
            "FX_NotDelivered": {"refs": ["M_Orphan"]},
            "M_Orphan": {"refs": ["T_HugeOrphan", "T_MissingOrphan"]},
            "T_HugeOrphan": {"refs": [], "width": 8192, "height": 8192},
        },
    }


class SyntheticDomainGraphTests(unittest.TestCase):
    def test_cycles_shared_duplicate_boundary_and_unreferenced(self) -> None:
        snap = make_synthetic_graph()
        policy = make_custom_policy(mobile_limit=1024, pc_limit=2048)

        # Mobile (limit=1024): T_Boundary (1024) passes; T_Mid (2048) oversize; T_Broken missing; orphans ignored
        self.assertEqual(
            audit_items(snap, "mobile", policy),
            ["missing:T_Broken", "oversize:T_Mid"],
        )
        # PC (limit=2048): T_Mid (2048) equals threshold -> passes; only T_Broken remains
        self.assertEqual(
            audit_items(snap, "pc", policy),
            ["missing:T_Broken"],
        )
        # Shared material cycle does not prevent both FX_Alpha and FX_Beta from seeing T_Broken
        self.assertEqual(impact_items(snap, "T_Broken"), ["FX_Alpha", "FX_Beta"])
        self.assertEqual(impact_items(snap, "T_HugeOrphan"), [])

    def test_shortest_path_tie_breaking_and_edge_verification(self) -> None:
        snap = make_synthetic_graph()
        # M_Tie_A < M_Tie_B lexicographically even though M_Tie_B appeared earlier in refs
        path = explain_path(snap, "FX_Alpha", "T_Tie")
        self.assertEqual(path, ["FX_Alpha", "M_Tie_A", "T_Tie"])
        assert path is not None
        self.assertTrue(verify_path(snap, path))

        # Missing target remains final node and still passes edge verification
        broken_path = explain_path(snap, "FX_Beta", "T_Broken")
        self.assertEqual(broken_path, ["FX_Beta", "M_Shared", "M_Sub", "T_Broken"])
        assert broken_path is not None
        self.assertTrue(verify_path(snap, broken_path))

    def test_policy_and_version_evolution_delta(self) -> None:
        prev_snap = make_synthetic_graph()
        curr_snap = make_synthetic_graph()
        # Fix T_Broken in current, keep T_Mid unchanged, enlarge T_Tie from 256 to 4096
        curr_snap["assets"]["T_Broken"] = {"refs": [], "width": 512, "height": 512}
        curr_snap["assets"]["T_Tie"] = {"refs": [], "width": 4096, "height": 512}

        bundle = {"display_name": "合成测试包", "previous": prev_snap, "current": curr_snap}
        policy_v1 = make_custom_policy(mobile_limit=1024, pc_limit=2048)
        # T_Mid was already oversize on mobile in previous, T_Broken was fixed, only T_Tie is new
        self.assertEqual(delta_items(bundle, "mobile", policy_v1), ["oversize:T_Tie"])

        # Under a stricter policy (mobile=512), T_Broken (512) passes, T_Boundary (1024) existed in both, T_Tie is new
        policy_v2 = make_custom_policy(mobile_limit=512, pc_limit=4096)
        self.assertEqual(delta_items(bundle, "mobile", policy_v2), ["oversize:T_Tie"])
        # Under PC=4096 in policy_v2, 4096 == threshold -> 0 blockers!
        self.assertEqual(audit_items(curr_snap, "pc", policy_v2), [])

    def test_evidence_generation_for_missing_oversize_and_unused_impact(self) -> None:
        snap = make_synthetic_graph()
        bundle = {"display_name": "合成测试包", "previous": snap, "current": snap}
        policy = make_custom_policy(mobile_limit=1024, pc_limit=2048)
        items = audit_items(snap, "mobile", policy)
        ev = build_issue_evidence(bundle, items, "mobile", policy)
        self.assertEqual(len(ev), 2)
        self.assertEqual(ev[0]["item"], "missing:T_Broken")
        self.assertEqual(len(ev[0]["paths"]), 2)
        self.assertEqual(ev[1]["item"], "oversize:T_Mid")
        self.assertEqual(ev[1]["limit_px"], 1024)

        unused_ev = build_impact_evidence(bundle, "T_HugeOrphan", [])
        self.assertEqual(unused_ev[0]["affected_count"], 0)
        self.assertEqual(unused_ev[0]["paths"], [])

    def test_corrupt_snapshots_rejected_before_zero_issue_false_negative(self) -> None:
        with self.assertRaises(SnapshotValidationError):
            validate_snapshot({"deliver": ["FX_1"]})  # missing assets

        with self.assertRaises(SnapshotValidationError):
            validate_snapshot(
                {
                    "deliver": ["FX_1"],
                    "assets": {"FX_1": {"refs": ["T_Bad"]}, "T_Bad": {"refs": [], "width": 0, "height": 512}},
                }
            )

        with self.assertRaises(SnapshotValidationError):
            validate_snapshot(
                {
                    "deliver": ["FX_1"],
                    "assets": {"FX_1": {"refs": ["T_Bad"]}, "T_Bad": {"refs": [], "width": -64, "height": 512}},
                }
            )

        with self.assertRaises(SnapshotValidationError):
            validate_snapshot(
                {
                    "deliver": ["FX_1"],
                    "assets": {"FX_1": {"refs": ["T_NoDim"]}, "T_NoDim": {"refs": []}},
                }
            )

        with self.assertRaises(SnapshotValidationError):
            validate_bundle({"display_name": "", "previous": make_synthetic_graph(), "current": make_synthetic_graph()})

    def test_temp_repository_isolation_and_traversal_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "dev").mkdir()
            (root / "policy.json").write_text(json.dumps(make_custom_policy()), encoding="utf-8")
            bundle_obj = {
                "display_name": "临时烟花",
                "previous": make_synthetic_graph(),
                "current": make_synthetic_graph(),
            }
            (root / "dev" / "Spark.json").write_text(json.dumps(bundle_obj), encoding="utf-8")
            (root / "dev" / "tasks.json").write_text("[]", encoding="utf-8")

            repo = JsonSnapshotRepository(inputs_root=root, split="dev")
            listed = repo.list_bundles()
            self.assertEqual([b["id"] for b in listed], ["Spark"])

            with self.assertRaises(SnapshotValidationError):
                repo.load_bundle("../policy")
            with self.assertRaises(BundleNotFoundError):
                repo.load_bundle("UnknownBundle")


if __name__ == "__main__":
    unittest.main()
