"""Pure domain checks and shortest dependency path evidence builders.

All functions operate on validated snapshots and policy data without side effects
or external I/O. Every returned dependency path is edge-verified.
"""
from __future__ import annotations

from collections import deque
from typing import Any

from .snapshot_adapter import SnapshotValidationError, validate_bundle, validate_policy, validate_snapshot


def reachable(snapshot: dict[str, Any], root_effect: str) -> set[str]:
    """Returns all asset IDs reachable from root_effect (including missing leaf refs).

    Maintains a per-root visited set so cycles terminate safely and shared
    materials are evaluated independently per delivery FX root.
    """
    pending = [root_effect]
    seen: set[str] = set()
    assets = snapshot["assets"]
    while pending:
        node = pending.pop()
        if node not in seen:
            seen.add(node)
            pending.extend(assets.get(node, {}).get("refs", []))
    return seen


def verify_path(snapshot: dict[str, Any], path: list[str]) -> bool:
    """Checks every directed edge in path against snapshot['assets'] and deliver roots."""
    if not path:
        return False
    if path[0] not in snapshot["deliver"]:
        return False
    assets = snapshot["assets"]
    for idx in range(len(path) - 1):
        src = path[idx]
        dst = path[idx + 1]
        node_obj = assets.get(src)
        if node_obj is None:
            return False
        if dst not in node_obj.get("refs", []):
            return False
    return True


def explain_path(snapshot: dict[str, Any], root: str, target: str) -> list[str] | None:
    """Finds the shortest actual reference path from root to target.

    Ties among shortest paths are broken deterministically by asset ID
    lexicographical order. Handles cycles safely via visited tracking and retains
    missing leaf targets as the final element of the path.
    """
    validate_snapshot(snapshot)
    if root not in snapshot["deliver"] and root not in snapshot["assets"]:
        return None
    if root == target:
        return [root]

    assets = snapshot["assets"]
    if root not in assets:
        return None

    queue: deque[list[str]] = deque([[root]])
    visited: set[str] = {root}

    while queue:
        current_path = queue.popleft()
        last = current_path[-1]
        node_obj = assets.get(last)
        if node_obj is None:
            continue
        # Sorting unique neighbors guarantees BFS pops paths in (length, lexicographical) order.
        neighbors = sorted(set(node_obj.get("refs", [])))
        for nxt in neighbors:
            candidate = current_path + [nxt]
            if nxt == target:
                return candidate
            if nxt not in visited:
                visited.add(nxt)
                queue.append(candidate)
    return None


def audit_items(snapshot: dict[str, Any], platform: str, policy: dict[str, Any]) -> list[str]:
    """Computes sorted, deduplicated blocking issues reachable from snapshot['deliver']."""
    validate_snapshot(snapshot)
    validate_policy(policy)
    limits = policy["limits_px"]
    if platform not in limits:
        raise SnapshotValidationError(f"Unsupported platform '{platform}'.")
    limit = limits[platform]

    issues: set[str] = set()
    assets = snapshot["assets"]
    for effect in snapshot["deliver"]:
        for node in reachable(snapshot, effect):
            asset = assets.get(node)
            if asset is None:
                issues.add(f"missing:{node}")
            elif max(asset.get("width", 0), asset.get("height", 0)) > limit:
                issues.add(f"oversize:{node}")
    return sorted(issues)


def delta_items(bundle: dict[str, Any], platform: str, policy: dict[str, Any]) -> list[str]:
    """Computes current blocking items minus previous blocking items on the same platform."""
    validate_bundle(bundle)
    old_issues = set(audit_items(bundle["previous"], platform, policy))
    new_issues = set(audit_items(bundle["current"], platform, policy))
    return sorted(new_issues.difference(old_issues))


def impact_items(snapshot: dict[str, Any], texture: str) -> list[str]:
    """Returns sorted delivery FX roots that depend on texture (even if texture is missing)."""
    validate_snapshot(snapshot)
    if not isinstance(texture, str) or not texture.strip():
        raise SnapshotValidationError("Target texture ID must be a non-empty string.")
    return sorted(fx for fx in snapshot["deliver"] if texture in reachable(snapshot, fx))


def build_issue_evidence(
    bundle: dict[str, Any],
    items: list[str],
    platform: str,
    policy: dict[str, Any],
    is_delta: bool = False,
) -> list[dict[str, Any]]:
    """Builds contract-compliant evidence records with edge-verified shortest paths."""
    current = bundle["current"]
    previous = bundle["previous"]
    limit_px = policy["limits_px"][platform]
    deliver_roots = sorted(current["deliver"])
    evidence_list: list[dict[str, Any]] = []

    for item in items:
        issue_type, asset_id = item.split(":", 1)
        paths: list[list[str]] = []
        for fx in deliver_roots:
            path = explain_path(current, fx, asset_id)
            if path is not None:
                if not verify_path(current, path):
                    raise AssertionError(f"Invalid dependency path generated: {path}")
                paths.append(path)

        prev_asset = previous["assets"].get(asset_id)
        if prev_asset is None:
            previous_state = "上一版亦不存在"
        elif "width" in prev_asset and "height" in prev_asset:
            previous_state = f"上一版为 {prev_asset['width']} × {prev_asset['height']} px"
        else:
            previous_state = "上一版存在"

        if issue_type == "missing":
            record: dict[str, Any] = {
                "item": item,
                "issue_type": "missing",
                "asset_id": asset_id,
                "affected_count": len(paths),
                "affected_effects": [p[0] for p in paths],
                "paths": paths,
                "previous_state": previous_state,
                "rule_basis": (
                    f"交付特效沿 refs 引用了 {asset_id}，但当前快照 assets 清单中不存在该条目"
                    + (f"（{previous_state}）。" if is_delta else "。")
                ),
                "suggestion": "检查该资源文件是否随本次版本提交，或核实引用它的材质是否已完成资源迁移。",
            }
        else:
            asset = current["assets"][asset_id]
            width = asset["width"]
            height = asset["height"]
            record = {
                "item": item,
                "issue_type": "oversize",
                "asset_id": asset_id,
                "width": width,
                "height": height,
                "limit_px": limit_px,
                "affected_count": len(paths),
                "affected_effects": [p[0] for p in paths],
                "paths": paths,
                "previous_state": previous_state,
                "rule_basis": (
                    f"{asset_id} 当前尺寸为 {width} × {height} px，长边 {max(width, height)} px "
                    f"严格超过 {platform} 平台示例上限 {limit_px} px"
                    + (f"（{previous_state}）。" if is_delta else "。")
                ),
                "suggestion": f"核对导入尺寸与 {platform} 平台资源覆盖（Override）配置，调整最大尺寸至 ≤ {limit_px} px，保留源工程原文件。",
            }
        evidence_list.append(record)

    return evidence_list


def build_impact_evidence(
    bundle: dict[str, Any],
    texture: str,
    affected_fx: list[str],
) -> list[dict[str, Any]]:
    """Builds dependency path evidence for an impact query."""
    current = bundle["current"]
    paths: list[list[str]] = []
    for fx in sorted(affected_fx):
        path = explain_path(current, fx, texture)
        if path is not None:
            if not verify_path(current, path):
                raise AssertionError(f"Invalid dependency path generated: {path}")
            paths.append(path)

    asset = current["assets"].get(texture)
    in_assets = asset is not None
    if in_assets and "width" in asset and "height" in asset:
        status_desc = f"存在于当前清单（{asset['width']} × {asset['height']} px）"
    elif in_assets:
        status_desc = "存在于当前清单"
    else:
        status_desc = "当前清单中已缺失（仍可追踪上游引用方）"

    if paths:
        rule_basis = f"从当前交付特效根出发沿 refs 遍历，共 {len(paths)} 个交付特效直接或间接依赖 {texture}（{status_desc}）。"
        suggestion = (
            "修改、替换或删除该资源前，请同步回归验证上述全部交付特效及其中间共享材质。"
            if in_assets
            else "该资源在当前清单中已缺失，请优先补齐资源或更新上述引用路径中的材质引用。"
        )
    else:
        rule_basis = f"当前版本没有任何交付特效（deliver）可达 {texture}（{status_desc}，属于未参与交付的备用或孤立资源）。"
        suggestion = "该资源未进入当前交付依赖链，不会影响本次发布特效；清理前仍建议确认无未登记分支引用。"

    record: dict[str, Any] = {
        "item": f"impact:{texture}",
        "issue_type": "impact",
        "asset_id": texture,
        "exists_in_current": in_assets,
        "affected_count": len(paths),
        "affected_effects": [p[0] for p in paths],
        "paths": paths,
        "rule_basis": rule_basis,
        "suggestion": suggestion,
    }
    if in_assets and "width" in asset and "height" in asset:
        record["width"] = asset["width"]
        record["height"] = asset["height"]
    return [record]
