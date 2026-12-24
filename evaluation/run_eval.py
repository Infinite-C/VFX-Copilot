"""Batch evaluation runner for VFX Copilot.

Strictly isolated from cases/answers/: only reads cases/inputs/<split>/tasks.json
and executes each question in a fresh session without passing task IDs or ordering
to the planner/engine. Outputs predictions compatible with:
    python cases/vfx_tools.py dev artifacts/dev_predictions.json
    python cases/vfx_tools.py holdout artifacts/holdout_predictions.json
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import platform as py_platform
import random
import statistics
import sys
import time
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.app import __version__ as APP_VERSION
from backend.app.engine import RunEngine, TERMINAL_STATES
from backend.app.observability import AuditLogger
from backend.app.schemas import RunCreateRequest
from backend.app.snapshot_adapter import JsonSnapshotRepository


def _read_tasks(split: str) -> list[dict[str, Any]]:
    tasks_path = PROJECT_ROOT / "cases" / "inputs" / split / "tasks.json"
    return json.loads(tasks_path.read_text(encoding="utf-8-sig"))


async def _wait_run(engine: RunEngine, run_id: str, timeout_s: float = 30.0) -> Any:
    deadline = time.perf_counter() + timeout_s
    while time.perf_counter() < deadline:
        st = engine.get_run(run_id)
        if st.state in TERMINAL_STATES:
            return st
        await asyncio.sleep(0.005)
    raise TimeoutError(f"Run {run_id} timed out after {timeout_s}s")


async def run_split_evaluation(
    split: str,
    mode: str,
    seed: int = 2026,
    out_predictions_path: Path | None = None,
) -> dict[str, Any]:
    artifacts_dir = PROJECT_ROOT / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)

    repo = JsonSnapshotRepository(split=split)
    eval_log_path = artifacts_dir / "logs" / f"eval_{split}_{mode}.jsonl"
    engine = RunEngine(repo=repo, audit_logger=AuditLogger(log_path=eval_log_path))
    health = engine.health_status()

    if mode == "llm" and not health["llm_configured"]:
        report = {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "app_version": APP_VERSION,
            "split": split,
            "mode": mode,
            "status": "skipped_unconfigured",
            "reason": "未检测到 VFX_LLM_API_KEY 或 OPENAI_API_KEY 环境变量，遵循不伪造模型分数的原则跳过在线模型计分。",
            "environment": {
                "python": sys.version.split()[0],
                "os": py_platform.platform(),
                "policy_digest": health["policy_digest"],
            },
        }
        detail_path = artifacts_dir / f"{split}_{mode}_detailed_report.json"
        detail_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return report

    raw_tasks = _read_tasks(split)
    # Shuffle execution order and reset session per task so no task ordering or cross-task state leaks
    indexed_tasks = list(enumerate(raw_tasks))
    rng = random.Random(seed)
    rng.shuffle(indexed_tasks)

    predictions_by_id: dict[str, dict[str, Any]] = {}
    detailed_rows: dict[str, dict[str, Any]] = {}
    latencies_ms: list[float] = []

    for exec_idx, (_, task) in enumerate(indexed_tasks, start=1):
        task_id = task["id"]
        bundle_id = task["bundle"]
        question = task["question"]

        # Fresh session_id and opaque request_id without task_id!
        opaque_session = f"eval-sess-{split}-{mode}-{exec_idx:03d}"
        opaque_req = f"eval-req-{split}-{mode}-{exec_idx:03d}-{int(time.time() * 1000) % 100000}"

        t0 = time.perf_counter()
        accepted = await engine.submit_run(
            RunCreateRequest(
                request_id=opaque_req,
                session_id=opaque_session,
                bundle=bundle_id,
                platform=None,
                question=question,
                action=None,
                texture=None,
                mode=mode,  # type: ignore[arg-type]
            )
        )
        final_status = await _wait_run(engine, accepted.run_id)
        wall_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        latencies_ms.append(wall_ms)

        # Map internal clarification actions to grading contract actions; failures count in denominator
        pred_action = final_status.action or "failed"
        pred_items = list(dict.fromkeys(final_status.items))

        predictions_by_id[task_id] = {
            "id": task_id,
            "action": pred_action,
            "items": pred_items,
        }
        detailed_rows[task_id] = {
            "id": task_id,
            "execution_order": exec_idx,
            "bundle": bundle_id,
            "question": question,
            "predicted_action": pred_action,
            "predicted_items": pred_items,
            "state": final_status.state,
            "platform": final_status.platform,
            "evidence_count": len(final_status.evidence),
            "summary": final_status.summary,
            "wall_ms": wall_ms,
            "timings_ms": final_status.timings_ms,
            "error": final_status.error.model_dump() if final_status.error else None,
        }
        engine.sessions.clear(opaque_session)

    # Restore canonical task ID order for output files
    ordered_predictions = [predictions_by_id[t["id"]] for t in raw_tasks]
    ordered_details = [detailed_rows[t["id"]] for t in raw_tasks]

    pred_file = out_predictions_path or (artifacts_dir / f"{split}_predictions.json")
    pred_file.write_text(
        json.dumps(ordered_predictions, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    mode_pred_file = artifacts_dir / f"{split}_{mode}_predictions.json"
    mode_pred_file.write_text(
        json.dumps(ordered_predictions, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    sorted_lat = sorted(latencies_ms)
    p95_idx = min(len(sorted_lat) - 1, max(0, int(len(sorted_lat) * 0.95) - 1))
    report = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "app_version": APP_VERSION,
        "split": split,
        "mode": mode,
        "status": "completed",
        "shuffle_seed": seed,
        "task_count": len(raw_tasks),
        "predictions_file": str(pred_file.relative_to(PROJECT_ROOT)),
        "environment": {
            "python": sys.version.split()[0],
            "os": py_platform.platform(),
            "policy_digest": health["policy_digest"],
            "llm_configured": health["llm_configured"],
            "llm_model": health["llm_model"],
        },
        "latency_ms": {
            "min": round(min(sorted_lat), 3) if sorted_lat else 0.0,
            "median": round(statistics.median(sorted_lat), 3) if sorted_lat else 0.0,
            "mean": round(statistics.mean(sorted_lat), 3) if sorted_lat else 0.0,
            "p95": round(sorted_lat[p95_idx], 3) if sorted_lat else 0.0,
            "max": round(max(sorted_lat), 3) if sorted_lat else 0.0,
        },
        "details": ordered_details,
    }
    detail_path = artifacts_dir / f"{split}_{mode}_detailed_report.json"
    detail_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Run isolated VFX Copilot evaluation.")
    parser.add_argument("split", choices=["dev", "holdout"], help="Dataset split to run")
    parser.add_argument("--mode", choices=["offline", "llm"], default="offline")
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument("--out", type=str, default=None)
    args = parser.parse_args()

    out_path = Path(args.out).resolve() if args.out else None
    result = asyncio.run(
        run_split_evaluation(split=args.split, mode=args.mode, seed=args.seed, out_predictions_path=out_path)
    )
    summary_view = {k: v for k, v in result.items() if k != "details"}
    print(json.dumps(summary_view, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
