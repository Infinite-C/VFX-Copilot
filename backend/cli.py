"""Universal command-line interface for AI Agent Skills, UE5 hooks, and CI pipelines.

Examples:
  python -m backend.cli audit Ember --platform mobile
  python -m backend.cli audit path/to/ue5_snapshot.json --platform pc
  python -m backend.cli delta path/to/curr.json --previous path/to/prev.json --platform mobile
  python -m backend.cli impact Ember --texture T_Ember_Core
  python -m backend.cli inspect-textures path/to/textures_dir --platform mobile
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any

from .app.domain import (
    audit_items,
    build_impact_evidence,
    build_issue_evidence,
    delta_items,
    impact_items,
)
from .app.local_scanner import inspect_local_textures, resolve_target_to_bundle
from .app.report import render_markdown_report
from .app.schemas import RunStatusResponse, ToolCallRecord
from .app.snapshot_adapter import (
    DEFAULT_CASES_INPUTS,
    JsonSnapshotRepository,
    SnapshotError,
    validate_policy,
)


def _load_policy(policy_path: str | None) -> dict[str, Any]:
    if policy_path:
        raw = json.loads(Path(policy_path).read_text(encoding="utf-8-sig"))
        return validate_policy(raw)
    return JsonSnapshotRepository(inputs_root=DEFAULT_CASES_INPUTS).load_policy().data


def execute_cli_action(
    *,
    command: str,
    target: str,
    platform: str | None = None,
    previous: str | None = None,
    texture: str | None = None,
    policy_path: str | None = None,
) -> dict[str, Any]:
    """Core structured executor shared by both CLI and MCP server tools."""
    policy = _load_policy(policy_path)

    if command == "inspect-textures":
        rows = inspect_local_textures(Path(target), platform=platform, policy=policy)
        if platform is None and any(r.get("platform_dependent") for r in rows):
            action = "ask_platform"
            note = (
                f"发现尺寸介于移动端({policy['limits_px']['mobile']}px)与PC({policy['limits_px']['pc']}px)阈值之间的贴图，"
                "请先向用户确认目标平台（mobile 或 pc）。"
            )
        else:
            action = "inspect_textures"
            note = f"已读取 {len(rows)} 张本地贴图文件头像素尺寸。"
        return {
            "action": action,
            "target": target,
            "platform": platform,
            "count": len(rows),
            "textures": rows,
            "summary": note,
        }

    bundle = resolve_target_to_bundle(target, previous_target=previous)

    if command == "impact":
        if not texture:
            raise SnapshotError("impact requires --texture <asset_id>.")
        fx_list = impact_items(bundle.data["current"], texture)
        evidence = build_impact_evidence(bundle.data, texture, fx_list)
        return {
            "action": "impact",
            "bundle": bundle.bundle_id,
            "display_name": bundle.display_name,
            "texture": texture,
            "items": fx_list,
            "evidence": evidence,
            "summary": (
                f"共 {len(fx_list)} 个交付特效直接或间接依赖 {texture}。"
                if fx_list
                else f"当前交付特效（deliver）中无任何特效引用 {texture}。"
            ),
        }

    if command in ("audit", "delta"):
        if platform is None:
            if command == "delta":
                mob = delta_items(bundle.data, "mobile", policy)
                pc = delta_items(bundle.data, "pc", policy)
            else:
                mob = audit_items(bundle.data["current"], "mobile", policy)
                pc = audit_items(bundle.data["current"], "pc", policy)

            if mob != pc:
                return {
                    "action": "ask_platform",
                    "bundle": bundle.bundle_id,
                    "display_name": bundle.display_name,
                    "platform": None,
                    "items": [],
                    "mobile_preview_items": mob,
                    "pc_preview_items": pc,
                    "summary": (
                        f"未指定目标平台，且移动端（≤{policy['limits_px']['mobile']}px）与 "
                        f"PC（≤{policy['limits_px']['pc']}px）判定结论不同，请先确认目标平台。"
                    ),
                }
            platform = "mobile"

        if command == "delta":
            items = delta_items(bundle.data, platform, policy)
            evidence = build_issue_evidence(bundle.data, items, platform, policy, is_delta=True)
        else:
            items = audit_items(bundle.data["current"], platform, policy)
            evidence = build_issue_evidence(bundle.data, items, platform, policy, is_delta=False)

        return {
            "action": command,
            "bundle": bundle.bundle_id,
            "display_name": bundle.display_name,
            "platform": platform,
            "limit_px": policy["limits_px"][platform],
            "items": items,
            "evidence": evidence,
            "summary": f"{bundle.display_name} ({platform}, ≤{policy['limits_px'][platform]}px) {command} 完成：{len(items)} 个阻断项。",
            "bundle_digest": bundle.bundle_digest,
        }

    raise SnapshotError(f"Unsupported command: {command}")


def format_as_markdown(result: dict[str, Any], policy: dict[str, Any]) -> str:
    action = result.get("action")
    if action not in ("audit", "delta", "impact"):
        return f"## {action}\n\n{result.get('summary', '')}\n"

    now_iso = datetime.now(timezone.utc).isoformat()
    run_resp = RunStatusResponse(
        run_id="cli-run",
        request_id="cli-req",
        session_id="cli-session",
        state="completed",
        stage="completed",
        action=action,  # type: ignore[arg-type]
        bundle=result["bundle"],
        bundle_display_name=result.get("display_name"),
        platform=result.get("platform"),
        target_texture=result.get("texture"),
        items=result.get("items", []),
        evidence=result.get("evidence", []),
        summary=result.get("summary", ""),
        mode="offline",
        tool_calls=[
            ToolCallRecord(
                tool=action,
                args={"bundle": result["bundle"], "platform": result.get("platform"), "texture": result.get("texture")},
                duration_ms=0.0,
                item_count=len(result.get("items", [])),
            )
        ],
        created_at=now_iso,
        finished_at=now_iso,
    )
    return render_markdown_report(run_resp, policy=policy, bundle_digest=result.get("bundle_digest", "local0000000"))


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]

    parser = argparse.ArgumentParser(
        prog="python -m backend.cli",
        description="VFX Copilot read-only asset inspection CLI for AI Agents, UE5 scripts, and CI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_audit = sub.add_parser("audit", help="Audit all reachable delivery blockers in a bundle, UE5 JSON, or folder")
    p_audit.add_argument("target", help="Registered bundle ID, snapshot/bundle JSON path, or texture directory")
    p_audit.add_argument("--platform", choices=["mobile", "pc"], default=None)
    p_audit.add_argument("--policy", default=None, help="Optional custom policy.json path")
    p_audit.add_argument("--format", choices=["json", "markdown"], default="json")
    p_audit.add_argument("--out", default=None, help="Optional output file path")

    p_delta = sub.add_parser("delta", help="Report only newly introduced blockers relative to previous snapshot")
    p_delta.add_argument("target", help="Bundle ID, current UE5 snapshot JSON, or current folder")
    p_delta.add_argument("--previous", default=None, help="Previous snapshot JSON or folder (when target is single-version)")
    p_delta.add_argument("--platform", choices=["mobile", "pc"], default=None)
    p_delta.add_argument("--policy", default=None)
    p_delta.add_argument("--format", choices=["json", "markdown"], default="json")
    p_delta.add_argument("--out", default=None)

    p_impact = sub.add_parser("impact", help="Find all delivery FX referencing a given texture (even if missing)")
    p_impact.add_argument("target", help="Bundle ID, snapshot JSON, or folder")
    p_impact.add_argument("--texture", required=True, help="Target texture ID (e.g. T_Ember_Core)")
    p_impact.add_argument("--policy", default=None)
    p_impact.add_argument("--format", choices=["json", "markdown"], default="json")
    p_impact.add_argument("--out", default=None)

    p_tex = sub.add_parser("inspect-textures", help="Read binary dimensions of local PNG/TGA/DDS/JPEG/BMP files")
    p_tex.add_argument("target", help="Texture file or directory")
    p_tex.add_argument("--platform", choices=["mobile", "pc"], default=None)
    p_tex.add_argument("--policy", default=None)

    args = parser.parse_args(argv)

    try:
        res = execute_cli_action(
            command=args.command,
            target=args.target,
            platform=getattr(args, "platform", None),
            previous=getattr(args, "previous", None),
            texture=getattr(args, "texture", None),
            policy_path=getattr(args, "policy", None),
        )
        fmt = getattr(args, "format", "json")
        if fmt == "markdown":
            policy = _load_policy(getattr(args, "policy", None))
            rendered = format_as_markdown(res, policy)
        else:
            rendered = json.dumps(res, ensure_ascii=False, indent=2)

        out_file = getattr(args, "out", None)
        if out_file:
            Path(out_file).write_text(rendered, encoding="utf-8")
        print(rendered)
        return 0
    except SnapshotError as exc:
        err_payload = {"error": "SNAPSHOT_VALIDATION_ERROR", "message": str(exc)}
        sys.stderr.write(json.dumps(err_payload, ensure_ascii=False) + "\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
