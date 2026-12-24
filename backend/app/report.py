"""Markdown report generator for completed inspection runs."""
from __future__ import annotations

from typing import Any

from .schemas import RunStatusResponse


def render_markdown_report(run: RunStatusResponse, policy: dict[str, Any], bundle_digest: str) -> str:
    """Renders a self-contained, auditable Markdown inspection report."""
    action_labels = {
        "audit": "全量阻断检查（Audit · 当前交付快照）",
        "delta": "版本新增阻断检查（Delta · 当前快照对比上一版）",
        "impact": "资源影响范围分析（Impact · 交付特效依赖追踪）",
    }
    action_title = action_labels.get(run.action or "", run.action or "未知检查")
    platform_label = (
        f"{run.platform}（纹理单边上限 {policy['limits_px'][run.platform]} px）"
        if run.platform and run.platform in policy.get("limits_px", {})
        else "不区分平台（依赖拓扑查询）"
    )
    version_scope = (
        "previous → current（仅报告本次新增阻断项）"
        if run.action == "delta"
        else "current（仅检查当前版本 deliver 交付根可达资源）"
    )

    lines: list[str] = [
        f"# VFX Copilot 资源检查报告 · {run.bundle_display_name or run.bundle} ({run.bundle})",
        "",
        "## 1. 检查元信息与范围",
        "",
        f"- **资源包**：{run.bundle_display_name or run.bundle} (`{run.bundle}`，快照摘要 `{bundle_digest[:12]}`)",
        f"- **检查动作**：{action_title}",
        f"- **目标平台与阈值**：{platform_label}",
        f"- **版本范围**：{version_scope}",
        f"- **运行模式**：`{run.mode}`",
        f"- **任务标识**：`run_id={run.run_id}` / `request_id={run.request_id}`",
        f"- **完成时间 (UTC)**：`{run.finished_at or run.created_at}`",
        f"- **规则来源**：`cases/inputs/policy.json`（模拟项目虚构规则，仅做静态依赖清单校验，不代表整包上线许可或 GPU 实机帧耗时结论）",
        "",
        "## 2. 结论摘要",
        "",
        f"> {run.summary}",
        "",
    ]

    if run.action in ("audit", "delta"):
        lines.append("## 3. 阻断项清单")
        lines.append("")
        if not run.evidence:
            lines.append("当前检查范围内未发现阻断项（`0` 项）。")
            lines.append("")
        else:
            lines.append("| 问题标识 | 类型 | 资源 ID | 当前状态 / 尺寸 | 规则阈值 | 影响交付 FX 数 |")
            lines.append("|---|---|---|---|---|---|")
            for ev in run.evidence:
                itype = ev.get("issue_type", "")
                aid = ev.get("asset_id", "")
                if itype == "oversize":
                    cur_val = f"{ev.get('width')} × {ev.get('height')} px"
                    lim_val = f"≤ {ev.get('limit_px')} px"
                else:
                    cur_val = "缺失（清单不存在）"
                    lim_val = "被引用资源必须存在"
                lines.append(
                    f"| `{ev.get('item')}` | `{itype}` | `{aid}` | {cur_val} | {lim_val} | {ev.get('affected_count', 0)} |"
                )
            lines.append("")

            lines.append("## 4. 引用路径证据与修复建议")
            lines.append("")
            for idx, ev in enumerate(run.evidence, start=1):
                lines.append(f"### 4.{idx} `{ev.get('item')}`")
                lines.append("")
                lines.append(f"- **判定依据**：{ev.get('rule_basis', '')}")
                if ev.get("previous_state"):
                    lines.append(f"- **版本对照**：{ev.get('previous_state')}")
                lines.append(f"- **受影响特效 ({ev.get('affected_count', 0)})**：{', '.join(f'`{fx}`' for fx in ev.get('affected_effects', []))}")
                lines.append("- **最短引用路径（逐边校验）**：")
                for p in ev.get("paths", []):
                    chain = " → ".join(f"`{node}`" for node in p)
                    lines.append(f"  - {chain}")
                lines.append(f"- **修复建议**：{ev.get('suggestion', '')}")
                lines.append("")
    elif run.action == "impact":
        lines.append("## 3. 影响范围与引用路径")
        lines.append("")
        lines.append(f"- **目标资源**：`{run.target_texture}`")
        lines.append(
            f"- **受影响的交付 FX ({len(run.items)})**："
            + (", ".join(f"`{fx}`" for fx in run.items) if run.items else "无（0 个交付特效依赖该资源）")
        )
        lines.append("")
        for ev in run.evidence:
            lines.append(f"- **判定依据**：{ev.get('rule_basis', '')}")
            if ev.get("paths"):
                lines.append("- **最短引用路径（逐边校验）**：")
                for p in ev["paths"]:
                    lines.append("  - " + " → ".join(f"`{node}`" for node in p))
            lines.append(f"- **处理建议**：{ev.get('suggestion', '')}")
            lines.append("")

    lines.append("## 5. 执行审计记录")
    lines.append("")
    for tc in run.tool_calls:
        lines.append(
            f"- 工具 `{tc.tool}` | 参数 `{tc.args}` | 耗时 `{tc.duration_ms:.3f} ms` | 缓存命中 `{tc.cache_hit}`"
        )
    if run.timings_ms:
        timing_parts = ", ".join(f"{k}={v:.3f}ms" for k, v in run.timings_ms.items())
        lines.append(f"- 阶段耗时：`{timing_parts}`")
    lines.append("")
    return "\n".join(lines)
