"""Stage-level latency profiler and synthetic graph scaling bottleneck benchmark.

Separately times:
1. Snapshot & policy file I/O + structural validation (cold disk read vs metadata cache)
2. Offline NLU intent planning
3. Graph reachability + per-(issue, deliver_fx) BFS shortest-path evidence generation
4. JSONL audit log append

Also benchmarks scaling on a larger synthetic studio-style manifest (120 FX, 240 materials,
400 textures, 60 blocking textures) to isolate the dominant algorithmic bottleneck and
provide a concrete, verifiable next-round experiment.
"""
from __future__ import annotations

import asyncio
from collections import deque
import json
from pathlib import Path
import statistics
import sys
import tempfile
import time
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.app.cache import ReadOnlyToolCache
from backend.app.domain import audit_items, build_issue_evidence
from backend.app.engine import RunEngine, TERMINAL_STATES
from backend.app.observability import AuditLogger
from backend.app.schemas import RunCreateRequest
from backend.app.snapshot_adapter import JsonSnapshotRepository


def build_large_synthetic_bundle(
    num_fx: int = 120,
    num_materials: int = 240,
    num_textures: int = 400,
    num_oversize: int = 60,
) -> dict[str, Any]:
    deliver = [f"FX_Bench_{i:03d}" for i in range(num_fx)]
    assets: dict[str, Any] = {}
    for i, fx in enumerate(deliver):
        m1 = f"M_Shared_{i % 30:03d}"
        m2 = f"M_Spec_{(i * 7) % num_materials:03d}"
        assets[fx] = {"refs": [m1, m2]}
    for m in range(num_materials):
        t1 = f"T_Tex_{m % num_textures:03d}"
        t2 = f"T_Tex_{(m * 13 + 5) % num_textures:03d}"
        assets[f"M_Shared_{m:03d}" if m < 30 else f"M_Spec_{m:03d}"] = {"refs": [t1, t2]}
        if m < 30:
            assets[f"M_Spec_{m:03d}"] = {"refs": [t1]}
    for t in range(num_textures):
        size = 4096 if t < num_oversize else 1024
        assets[f"T_Tex_{t:03d}"] = {"refs": [], "width": size, "height": size}

    snap = {"deliver": deliver, "assets": assets}
    return {"display_name": "大规模合成压测包", "previous": snap, "current": snap}


def single_pass_multi_target_paths(
    snapshot: dict[str, Any], targets: set[str]
) -> dict[str, list[list[str]]]:
    """Candidate optimization for next-round experiment:
    Runs one BFS per deliver root (|Deliver| passes total) instead of
    |Issues| * |Deliver| separate BFS calls.
    """
    by_target: dict[str, list[list[str]]] = {t: [] for t in targets}
    assets = snapshot["assets"]
    for root in sorted(snapshot["deliver"]):
        if root not in assets:
            continue
        parent: dict[str, str | None] = {root: None}
        queue: deque[str] = deque([root])
        remaining = set(targets)
        while queue and remaining:
            cur = queue.popleft()
            node_obj = assets.get(cur)
            if node_obj is None:
                continue
            for nxt in sorted(set(node_obj.get("refs", []))):
                if nxt not in parent:
                    parent[nxt] = cur
                    if nxt in remaining:
                        remaining.discard(nxt)
                    if nxt in assets:
                        queue.append(nxt)
        for t in targets:
            if t in parent:
                chain: list[str] = []
                cur_node: str | None = t
                while cur_node is not None:
                    chain.append(cur_node)
                    cur_node = parent[cur_node]
                chain.reverse()
                by_target[t].append(chain)
    return by_target


async def run_benchmarks() -> dict[str, Any]:
    artifacts_dir = PROJECT_ROOT / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as tmp:
        log_path = Path(tmp) / "bench_runs.jsonl"
        repo = JsonSnapshotRepository(split="dev")
        engine_uncached = RunEngine(
            repo=repo,
            cache=ReadOnlyToolCache(max_entries=0),
            audit_logger=AuditLogger(log_path=log_path),
        )
        engine_cached = RunEngine(
            repo=repo,
            cache=ReadOnlyToolCache(max_entries=256),
            audit_logger=AuditLogger(log_path=log_path),
        )

        # 1. Measure end-to-end & stage breakdown on dev Ember across 50 runs (cold tool cache vs warm tool cache)
        uncached_totals: list[float] = []
        snap_prep_samples: list[float] = []
        plan_samples: list[float] = []
        tool_samples: list[float] = []

        for i in range(50):
            acc = await engine_uncached.submit_run(
                RunCreateRequest(
                    request_id=f"bench-cold-{i}",
                    session_id=f"bench-sess-{i}",
                    bundle="Ember",
                    platform="mobile",
                    question="这版手游包有什么问题？只看这次新增的。",
                    mode="offline",
                )
            )
            while True:
                st = engine_uncached.get_run(acc.run_id)
                if st.state in TERMINAL_STATES:
                    break
                await asyncio.sleep(0.001)
            snap_prep_samples.append(st.timings_ms.get("snapshot_prepare_ms", 0.0))
            plan_samples.append(st.timings_ms.get("plan_ms", 0.0))
            tool_samples.append(st.timings_ms.get("tool_ms", 0.0))
            uncached_totals.append(st.timings_ms.get("total_ms", 0.0))

        cached_totals: list[float] = []
        cached_tool_samples: list[float] = []
        for i in range(50):
            acc = await engine_cached.submit_run(
                RunCreateRequest(
                    request_id=f"bench-warm-{i}",
                    session_id=f"bench-warm-sess-{i}",
                    bundle="Ember",
                    platform="mobile",
                    question="这版手游包有什么问题？只看这次新增的。",
                    mode="offline",
                )
            )
            while True:
                st = engine_cached.get_run(acc.run_id)
                if st.state in TERMINAL_STATES:
                    break
                await asyncio.sleep(0.001)
            if i > 0:
                cached_tool_samples.append(st.timings_ms.get("tool_ms", 0.0))
                cached_totals.append(st.timings_ms.get("total_ms", 0.0))

    # 2. Measure scaling on large synthetic studio manifest (120 FX, 240 Mat, 400 Tex, 60 oversize blockers)
    policy = JsonSnapshotRepository(split="dev").load_policy().data
    large_bundle = build_large_synthetic_bundle()
    t_a0 = time.perf_counter()
    large_items = audit_items(large_bundle["current"], "mobile", policy)
    audit_only_ms = (time.perf_counter() - t_a0) * 1000.0

    current_bfs_samples: list[float] = []
    for _ in range(10):
        t0 = time.perf_counter()
        ev = build_issue_evidence(large_bundle, large_items, "mobile", policy)
        current_bfs_samples.append((time.perf_counter() - t0) * 1000.0)

    target_ids = {item.split(":", 1)[1] for item in large_items}
    single_pass_samples: list[float] = []
    for _ in range(10):
        t0 = time.perf_counter()
        fast_map = single_pass_multi_target_paths(large_bundle["current"], target_ids)
        single_pass_samples.append((time.perf_counter() - t0) * 1000.0)

    # Verify exact path equivalence between current per-(issue, root) BFS and single-pass multi-target BFS
    paths_identical = all(
        ev_row["paths"] == fast_map[ev_row["asset_id"]]
        for ev_row in ev
    )

    mean_snap = statistics.mean(snap_prep_samples)
    mean_plan = statistics.mean(plan_samples)
    mean_tool = statistics.mean(tool_samples)
    mean_total = statistics.mean(uncached_totals)

    result = {
        "small_bundle_stage_breakdown_50_runs_ms": {
            "snapshot_disk_read_and_validate_mean_ms": round(mean_snap, 3),
            "snapshot_share_of_total_pct": round((mean_snap / mean_total) * 100.0, 1) if mean_total else 0.0,
            "offline_planner_mean_ms": round(mean_plan, 3),
            "graph_tool_uncached_mean_ms": round(mean_tool, 3),
            "graph_tool_cached_mean_ms": round(statistics.mean(cached_tool_samples), 3),
            "total_run_uncached_mean_ms": round(mean_total, 3),
            "total_run_cached_mean_ms": round(statistics.mean(cached_totals), 3),
        },
        "large_graph_scaling_120fx_240mat_400tex_60issues": {
            "issue_count": len(large_items),
            "audit_reachability_only_ms": round(audit_only_ms, 3),
            "current_per_issue_per_root_bfs_median_ms": round(statistics.median(current_bfs_samples), 3),
            "candidate_single_pass_per_root_bfs_median_ms": round(statistics.median(single_pass_samples), 3),
            "speedup_factor": round(
                statistics.median(current_bfs_samples) / max(0.001, statistics.median(single_pass_samples)),
                2,
            ),
            "exact_shortest_path_equivalence": paths_identical,
        },
    }

    out_file = artifacts_dir / "perf_benchmark.json"
    out_file.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


if __name__ == "__main__":
    out = asyncio.run(run_benchmarks())
    print(json.dumps(out, ensure_ascii=False, indent=2))
