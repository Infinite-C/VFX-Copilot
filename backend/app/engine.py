"""Async run coordinator with request_id idempotency, SSE event replay, tool guardrails, and cancellation."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import time
from typing import Any, AsyncIterator
import uuid

from .cache import CacheKey, ReadOnlyToolCache
from .domain import (
    audit_items,
    build_impact_evidence,
    build_issue_evidence,
    delta_items,
    impact_items,
)
from .observability import AuditLogger
from .planner import (
    LLMConfig,
    OfflineRulePlanner,
    OpenAICompatibleLLMPlanner,
    PlanDecision,
    PlannerError,
    SAMPLING_CHECKLIST,
    check_question_safety,
)
from .report import render_markdown_report
from .schemas import (
    ErrorDetail,
    EventType,
    RunAcceptedResponse,
    RunCreateRequest,
    RunEvent,
    RunStateType,
    RunStatusResponse,
    ToolCallRecord,
)
from .session_store import SessionStore
from .snapshot_adapter import (
    BundleNotFoundError,
    JsonSnapshotRepository,
    LoadedBundle,
    LoadedPolicy,
    SnapshotValidationError,
    is_safe_identifier,
)


TERMINAL_STATES: set[str] = {"completed", "clarification", "failed", "cancelled"}
MAX_TOOL_CALLS_PER_RUN = 3
MAX_TRANSIENT_RETRIES = 1


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _request_fingerprint(req: RunCreateRequest) -> str:
    canonical = {
        "session_id": req.session_id,
        "bundle": req.bundle.lower(),
        "platform": req.platform,
        "question": req.question,
        "action": req.action,
        "texture": req.texture,
        "mode": req.mode,
        "debug": req.debug.model_dump() if req.debug else None,
    }
    encoded = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class RequestConflictError(Exception):
    """Raised when a duplicate request_id carries a different request payload (HTTP 409)."""


class RunNotFoundError(Exception):
    """Raised when run_id is unknown (HTTP 404)."""


class ReportNotReadyError(Exception):
    """Raised when exporting a report for a run whose state != 'completed' (HTTP 409)."""


class TransientToolError(Exception):
    """Simulated or transient read failure eligible for at most 1 retry."""


class ToolTimeoutError(Exception):
    """Raised when a read-only tool call exceeds its timeout."""


@dataclass
class RunRecord:
    run_id: str
    request_id: str
    fingerprint: str
    request: RunCreateRequest
    bundle_id: str
    bundle_display_name: str
    bundle_digest: str
    state: RunStateType = "accepted"
    stage: str = "任务已接收"
    action: str | None = None
    platform: str | None = None
    target_texture: str | None = None
    items: list[str] = field(default_factory=list)
    evidence: list[dict[str, Any]] = field(default_factory=list)
    summary: str = ""
    scope_note: str = ""
    candidates: list[str] = field(default_factory=list)
    sampling_checklist: list[str] = field(default_factory=list)
    tool_calls: list[ToolCallRecord] = field(default_factory=list)
    timings_ms: dict[str, float] = field(default_factory=dict)
    error: ErrorDetail | None = None
    events: list[RunEvent] = field(default_factory=list)
    condition: asyncio.Condition = field(default_factory=asyncio.Condition)
    task: asyncio.Task[None] | None = None
    cancel_requested: bool = False
    created_at: str = field(default_factory=_utc_iso)
    finished_at: str | None = None

    def to_status_response(self) -> RunStatusResponse:
        return RunStatusResponse(
            run_id=self.run_id,
            request_id=self.request_id,
            session_id=self.request.session_id,
            state=self.state,
            stage=self.stage,
            action=self.action,  # type: ignore[arg-type]
            bundle=self.bundle_id,
            bundle_display_name=self.bundle_display_name,
            platform=self.platform,  # type: ignore[arg-type]
            target_texture=self.target_texture,
            items=list(self.items),
            evidence=list(self.evidence),
            summary=self.summary,
            scope_note=self.scope_note,
            mode=self.request.mode,
            candidates=list(self.candidates),
            sampling_checklist=list(self.sampling_checklist),
            tool_calls=list(self.tool_calls),
            timings_ms=dict(self.timings_ms),
            error=self.error,
            created_at=self.created_at,
            finished_at=self.finished_at,
        )


class RunEngine:
    """Coordinates snapshot loading, planning, guarded tool execution, SSE events, and reports."""

    def __init__(
        self,
        repo: JsonSnapshotRepository | None = None,
        session_store: SessionStore | None = None,
        cache: ReadOnlyToolCache | None = None,
        audit_logger: AuditLogger | None = None,
        llm_planner: OpenAICompatibleLLMPlanner | None = None,
    ) -> None:
        self.repo = repo or JsonSnapshotRepository()
        self.sessions = session_store or SessionStore()
        self.cache = cache or ReadOnlyToolCache()
        self.logger = audit_logger or AuditLogger()
        self.offline_planner = OfflineRulePlanner()
        self.llm_planner = llm_planner or OpenAICompatibleLLMPlanner()

        self._runs: dict[str, RunRecord] = {}
        self._request_index: dict[str, str] = {}
        self._session_latest_run: dict[str, str] = {}
        self._submit_lock = asyncio.Lock()

    def health_status(self) -> dict[str, Any]:
        policy = self.repo.load_policy()
        llm_cfg: LLMConfig = self.llm_planner.config
        return {
            "status": "ok",
            "service": "vfx-copilot",
            "version": "0.1.0",
            "split": self.repo.split,
            "policy_source": policy.source_path,
            "policy_digest": policy.digest[:12],
            "limits_px": policy.data["limits_px"],
            "default_mode": "offline",
            "supported_modes": ["offline", "llm"],
            "llm_configured": llm_cfg.is_configured,
            "llm_model": llm_cfg.model if llm_cfg.is_configured else None,
            "cache_stats": self.cache.stats(),
        }

    async def submit_run(self, req: RunCreateRequest) -> RunAcceptedResponse:
        if not is_safe_identifier(req.request_id) or not is_safe_identifier(req.session_id):
            raise SnapshotValidationError("request_id 与 session_id 仅允许字母、数字、下划线与连字符。")
        check_question_safety(req.question, req.texture)
        if not req.question and req.action is None:
            raise SnapshotValidationError("question 与 action 不能同时为空。")

        fingerprint = _request_fingerprint(req)

        async with self._submit_lock:
            existing_run_id = self._request_index.get(req.request_id)
            if existing_run_id is not None:
                existing = self._runs[existing_run_id]
                if existing.fingerprint != fingerprint:
                    raise RequestConflictError(
                        f"重复的 request_id '{req.request_id}' 携带了不同的请求参数。"
                    )
                return RunAcceptedResponse(
                    run_id=existing.run_id,
                    request_id=existing.request_id,
                    session_id=req.session_id,
                    state=existing.state,
                    deduplicated=True,
                )

            # Validate policy and bundle existence synchronously before returning 202
            policy = self.repo.load_policy()
            loaded_bundle = self.repo.load_bundle(req.bundle)

            run_id = f"run-{uuid.uuid4().hex[:12]}"
            record = RunRecord(
                run_id=run_id,
                request_id=req.request_id,
                fingerprint=fingerprint,
                request=req,
                bundle_id=loaded_bundle.bundle_id,
                bundle_display_name=loaded_bundle.display_name,
                bundle_digest=loaded_bundle.bundle_digest,
            )
            self._runs[run_id] = record
            self._request_index[req.request_id] = run_id
            self._session_latest_run[req.session_id] = run_id

            await self._emit_event(
                record,
                "accepted",
                {
                    "request_id": req.request_id,
                    "bundle": loaded_bundle.bundle_id,
                    "bundle_display_name": loaded_bundle.display_name,
                    "mode": req.mode,
                    "stage": "任务已接收，准备校验上下文",
                },
            )

            record.task = asyncio.create_task(self._execute_run(record, loaded_bundle, policy))
            return RunAcceptedResponse(
                run_id=run_id,
                request_id=req.request_id,
                session_id=req.session_id,
                state=record.state,
                deduplicated=False,
            )

    def get_run(self, run_id: str) -> RunStatusResponse:
        record = self._runs.get(run_id)
        if record is None:
            raise RunNotFoundError(f"未找到任务 '{run_id}'。")
        return record.to_status_response()

    async def cancel_run(self, run_id: str) -> RunStatusResponse:
        record = self._runs.get(run_id)
        if record is None:
            raise RunNotFoundError(f"未找到任务 '{run_id}'。")

        async with record.condition:
            if record.state in TERMINAL_STATES:
                # Idempotent: repeat cancel on already terminated run has no side effect
                return record.to_status_response()
            record.cancel_requested = True
            record.state = "cancelled"
            record.stage = "任务已由用户取消"
            record.summary = "任务已取消，迟到的后台计算结果将被丢弃，不会覆盖当前会话或新任务。"
            record.finished_at = _utc_iso()
            self._append_event_locked(
                record,
                "cancelled",
                {
                    "request_id": record.request_id,
                    "message": record.summary,
                },
            )
            record.condition.notify_all()

        if record.task and not record.task.done():
            record.task.cancel()

        self.logger.record_run(
            request_id=record.request_id,
            run_id=record.run_id,
            session_id=record.request.session_id,
            mode=record.request.mode,
            bundle=record.bundle_id,
            platform=record.platform,
            action=record.action,
            tools=[tc.model_dump() for tc in record.tool_calls],
            state="cancelled",
            error_code="USER_CANCELLED",
            error_message="用户主动取消任务",
            retryable=True,
            timings_ms=record.timings_ms,
        )
        return record.to_status_response()

    async def subscribe_events(self, run_id: str, after_seq: int = 0) -> AsyncIterator[RunEvent]:
        record = self._runs.get(run_id)
        if record is None:
            raise RunNotFoundError(f"未找到任务 '{run_id}'。")

        cursor = max(0, after_seq)
        while True:
            async with record.condition:
                pending = [ev for ev in record.events if ev.seq > cursor]
                is_done = record.state in TERMINAL_STATES
                if not pending and not is_done:
                    await record.condition.wait()
                    pending = [ev for ev in record.events if ev.seq > cursor]
                    is_done = record.state in TERMINAL_STATES

            for ev in pending:
                cursor = ev.seq
                yield ev

            if is_done:
                # Drain any final events emitted just before state became terminal
                async with record.condition:
                    tail = [ev for ev in record.events if ev.seq > cursor]
                for ev in tail:
                    cursor = ev.seq
                    yield ev
                break

    def export_report(self, run_id: str) -> tuple[str, str]:
        record = self._runs.get(run_id)
        if record is None:
            raise RunNotFoundError(f"未找到任务 '{run_id}'。")
        if record.state != "completed":
            raise ReportNotReadyError(
                f"任务 '{run_id}' 当前状态为 '{record.state}'，仅已完成（completed）的检查任务可导出报告。"
            )
        policy = self.repo.load_policy()
        markdown = render_markdown_report(
            record.to_status_response(),
            policy=policy.data,
            bundle_digest=record.bundle_digest,
        )
        filename = f"vfx_report_{record.bundle_id}_{record.action}_{record.run_id}.md"
        return filename, markdown

    def _append_event_locked(
        self, record: RunRecord, event_type: EventType, payload: dict[str, Any]
    ) -> RunEvent:
        seq = len(record.events) + 1
        ev = RunEvent(
            run_id=record.run_id,
            seq=seq,
            type=event_type,
            payload=payload,
            timestamp=_utc_iso(),
        )
        record.events.append(ev)
        return ev

    async def _emit_event(
        self, record: RunRecord, event_type: EventType, payload: dict[str, Any]
    ) -> bool:
        """Appends an SSE event unless the run has already reached a terminal state."""
        async with record.condition:
            if record.state in TERMINAL_STATES:
                return False
            if event_type in TERMINAL_STATES:
                record.state = event_type  # type: ignore[assignment]
                record.finished_at = _utc_iso()
            elif event_type == "planned":
                record.state = "planned"
            elif event_type in ("tool_started", "tool_finished"):
                record.state = "running"
            self._append_event_locked(record, event_type, payload)
            record.condition.notify_all()
            return True

    def _is_still_latest_for_session(self, record: RunRecord) -> bool:
        return (
            not record.cancel_requested
            and record.state not in TERMINAL_STATES
            and self._session_latest_run.get(record.request.session_id) == record.run_id
        )

    async def _execute_run(
        self,
        record: RunRecord,
        loaded_bundle: LoadedBundle,
        policy: LoadedPolicy,
    ) -> None:
        t_start = time.perf_counter()
        llm_calls = 0
        token_usage: dict[str, int | None] | None = None

        try:
            t_snap0 = time.perf_counter()
            registered_bundles = self.repo.list_bundles()
            known_assets = self.repo.list_known_assets(loaded_bundle.data)
            known_textures = self.repo.list_known_textures(loaded_bundle.data)
            session_snapshot = self.sessions.prepare_bundle_context(
                record.request.session_id, loaded_bundle.bundle_id
            )
            snapshot_prep_ms = (time.perf_counter() - t_snap0) * 1000.0
            record.timings_ms["snapshot_prepare_ms"] = round(snapshot_prep_ms, 3)

            # Planning stage
            t_plan0 = time.perf_counter()
            record.stage = "正在解析检查意图与参数"
            if record.request.mode == "llm":
                decision: PlanDecision = await self.llm_planner.plan(
                    request=record.request,
                    bundle=loaded_bundle,
                    policy=policy,
                    session=session_snapshot,
                    registered_bundles=registered_bundles,
                    known_assets=known_assets,
                    known_textures=known_textures,
                )
            else:
                decision = self.offline_planner.plan(
                    request=record.request,
                    bundle=loaded_bundle,
                    policy=policy,
                    session=session_snapshot,
                    registered_bundles=registered_bundles,
                    known_assets=known_assets,
                    known_textures=known_textures,
                )
            llm_calls = decision.llm_calls
            token_usage = decision.token_usage
            plan_ms = (time.perf_counter() - t_plan0) * 1000.0
            record.timings_ms["plan_ms"] = round(plan_ms, 3)

            if record.cancel_requested or record.state in TERMINAL_STATES:
                return

            record.action = decision.outcome_action
            record.platform = decision.platform
            record.target_texture = decision.texture or decision.focus_texture

            await self._emit_event(
                record,
                "planned",
                {
                    "action": decision.outcome_action,
                    "bundle": loaded_bundle.bundle_id,
                    "platform": decision.platform,
                    "texture": decision.texture or decision.focus_texture,
                    "mode": record.request.mode,
                    "stage": f"已规划动作: {decision.outcome_action}",
                },
            )

            # Clarification terminal outcomes (ask_platform, need_profile, clarify_target, clarify_conflict)
            if decision.outcome_action in (
                "ask_platform",
                "need_profile",
                "clarify_target",
                "clarify_conflict",
            ):
                record.items = []
                record.evidence = []
                record.candidates = list(decision.candidates)
                if decision.outcome_action == "need_profile":
                    record.sampling_checklist = list(SAMPLING_CHECKLIST)
                    record.scope_note = "静态资源依赖清单不含 GPU 渲染帧耗时数据，需结合实机采样归因。"
                elif decision.outcome_action == "ask_platform":
                    record.scope_note = "平台阈值影响本次结论，待用户确认移动端（2048 px）或 PC（4096 px）后继续原任务。"
                else:
                    record.scope_note = "等待用户补充明确参数后再调用只读检查工具。"

                record.summary = decision.clarification_message or "请补充必要信息后继续。"
                record.stage = "等待用户补充信息"
                record.timings_ms["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 3)

                if self._is_still_latest_for_session(record):
                    self.sessions.commit_pending_clarification(
                        record.request.session_id,
                        bundle=loaded_bundle.bundle_id,
                        pending=decision.pending_intent,
                    )

                emitted = await self._emit_event(
                    record,
                    "clarification",
                    {
                        "action": decision.outcome_action,
                        "summary": record.summary,
                        "candidates": record.candidates,
                        "sampling_checklist": record.sampling_checklist,
                        "scope_note": record.scope_note,
                    },
                )
                if emitted:
                    self.logger.record_run(
                        request_id=record.request_id,
                        run_id=record.run_id,
                        session_id=record.request.session_id,
                        mode=record.request.mode,
                        bundle=record.bundle_id,
                        platform=record.platform,
                        action=record.action,
                        tools=[],
                        state="clarification",
                        error_code=None,
                        error_message=None,
                        retryable=None,
                        timings_ms=record.timings_ms,
                        llm_calls=llm_calls,
                        token_usage=token_usage,
                    )
                return

            # Guarded deterministic tool execution stage
            seen_tool_calls: set[tuple[str, str]] = set()
            tool_name = decision.outcome_action
            tool_args: dict[str, Any] = {"bundle": loaded_bundle.bundle_id}
            if decision.platform:
                tool_args["platform"] = decision.platform
            if decision.texture:
                tool_args["texture"] = decision.texture

            items, evidence, tool_record = await self._run_guarded_tool(
                record=record,
                seen_tool_calls=seen_tool_calls,
                tool_name=tool_name,
                tool_args=tool_args,
                loaded_bundle=loaded_bundle,
                policy=policy,
                decision=decision,
            )

            if record.cancel_requested or record.state in TERMINAL_STATES:
                return

            record.items = items
            record.evidence = evidence
            record.tool_calls.append(tool_record)
            record.summary = self._build_completed_summary(
                decision=decision,
                bundle=loaded_bundle,
                policy=policy.data,
                items=items,
                evidence=evidence,
            )
            record.scope_note = self._build_scope_note(decision, loaded_bundle, policy.data)
            record.stage = "检查完成"
            record.timings_ms["tool_ms"] = round(tool_record.duration_ms, 3)
            record.timings_ms["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 3)

            # Commit session state ONLY if this run was not cancelled and not superseded by a newer run B
            if self._is_still_latest_for_session(record):
                candidate_textures = self._extract_candidate_textures_from_result(
                    decision, items
                )
                selected_tex = (
                    decision.texture
                    if decision.outcome_action == "impact"
                    else (candidate_textures[0] if len(candidate_textures) == 1 else None)
                )
                self.sessions.commit_completed_turn(
                    record.request.session_id,
                    bundle=loaded_bundle.bundle_id,
                    action=decision.outcome_action,
                    platform=decision.platform,
                    selected_texture=selected_tex,
                    candidate_textures=candidate_textures,
                )

            emitted = await self._emit_event(
                record,
                "completed",
                {
                    "action": record.action,
                    "bundle": record.bundle_id,
                    "platform": record.platform,
                    "items": record.items,
                    "evidence": record.evidence,
                    "summary": record.summary,
                    "scope_note": record.scope_note,
                    "timings_ms": record.timings_ms,
                },
            )
            if emitted:
                self.logger.record_run(
                    request_id=record.request_id,
                    run_id=record.run_id,
                    session_id=record.request.session_id,
                    mode=record.request.mode,
                    bundle=record.bundle_id,
                    platform=record.platform,
                    action=record.action,
                    tools=[tc.model_dump() for tc in record.tool_calls],
                    state="completed",
                    error_code=None,
                    error_message=None,
                    retryable=None,
                    timings_ms=record.timings_ms,
                    llm_calls=llm_calls,
                    token_usage=token_usage,
                )

        except asyncio.CancelledError:
            # Cancellation state & event are already finalized by cancel_run()
            return
        except PlannerError as exc:
            await self._fail_run(
                record=record,
                code=exc.code,
                message=exc.message,
                retryable=exc.retryable,
                t_start=t_start,
                llm_calls=llm_calls,
                token_usage=token_usage,
            )
        except ToolTimeoutError as exc:
            await self._fail_run(
                record=record,
                code="TOOL_TIMEOUT",
                message=str(exc),
                retryable=True,
                t_start=t_start,
                llm_calls=llm_calls,
                token_usage=token_usage,
            )
        except SnapshotValidationError as exc:
            await self._fail_run(
                record=record,
                code="SNAPSHOT_CORRUPT",
                message=f"资源清单校验失败：{exc}",
                retryable=False,
                t_start=t_start,
                llm_calls=llm_calls,
                token_usage=token_usage,
            )
        except Exception as exc:  # pragma: no cover - defensive catch-all
            await self._fail_run(
                record=record,
                code="TOOL_EXECUTION_FAILED",
                message=f"只读工具执行异常：{exc}",
                retryable=True,
                t_start=t_start,
                llm_calls=llm_calls,
                token_usage=token_usage,
            )

    async def _run_guarded_tool(
        self,
        *,
        record: RunRecord,
        seen_tool_calls: set[tuple[str, str]],
        tool_name: str,
        tool_args: dict[str, Any],
        loaded_bundle: LoadedBundle,
        policy: LoadedPolicy,
        decision: PlanDecision,
    ) -> tuple[list[str], list[dict[str, Any]], ToolCallRecord]:
        if len(record.tool_calls) >= MAX_TOOL_CALLS_PER_RUN:
            raise PlannerError(
                "TOOL_CALL_LIMIT_EXCEEDED",
                f"单次任务工具调用超过上限（{MAX_TOOL_CALLS_PER_RUN} 次），已终止以防止循环重试。",
                retryable=False,
            )

        canonical_args = json.dumps(tool_args, sort_keys=True, ensure_ascii=False)
        sig = (tool_name, canonical_args)
        if sig in seen_tool_calls:
            raise PlannerError(
                "DUPLICATE_TOOL_CALL",
                f"检测到同一状态下重复调用工具 {tool_name}({canonical_args})，已主动停止。",
                retryable=False,
            )
        seen_tool_calls.add(sig)

        record.stage = f"正在执行只读工具 {tool_name}"
        await self._emit_event(
            record,
            "tool_started",
            {"tool": tool_name, "args": tool_args, "stage": record.stage},
        )

        debug = record.request.debug
        if debug and debug.delay_ms > 0:
            await asyncio.sleep(debug.delay_ms / 1000.0)

        if record.cancel_requested or record.state in TERMINAL_STATES:
            raise asyncio.CancelledError()

        snap_digest = (
            loaded_bundle.bundle_digest
            if tool_name == "delta"
            else loaded_bundle.current_digest
        )
        cache_key = CacheKey(
            bundle_id=loaded_bundle.bundle_id,
            snapshot_digest=snap_digest,
            policy_digest=policy.digest,
            action=tool_name,
            platform=decision.platform if tool_name in ("audit", "delta") else None,
            texture=decision.texture if tool_name == "impact" else None,
        )

        t0 = time.perf_counter()
        retried = False
        transient_injected = False

        for attempt in range(MAX_TRANSIENT_RETRIES + 1):
            try:
                if debug and debug.fault == "tool_timeout":
                    raise ToolTimeoutError(
                        f"只读工具 '{tool_name}' 执行超时（故障演练注入，request_id={record.request_id}）。"
                    )
                if debug and debug.fault == "corrupt_snapshot":
                    raise SnapshotValidationError(
                        f"模拟清单损坏：{loaded_bundle.bundle_id}.current 纹理尺寸包含非正数值（故障演练注入）。"
                    )
                if debug and debug.fault == "transient_once" and not transient_injected:
                    transient_injected = True
                    raise TransientToolError("临时读取抖动，触发单次自动重试。")

                cached = self.cache.get(cache_key)
                if cached is not None:
                    items = list(cached["items"])
                    evidence = list(cached["evidence"])
                    cache_hit = True
                else:
                    cache_hit = False
                    if tool_name == "audit":
                        assert decision.platform is not None
                        items = audit_items(loaded_bundle.data["current"], decision.platform, policy.data)
                        evidence = build_issue_evidence(
                            loaded_bundle.data, items, decision.platform, policy.data, is_delta=False
                        )
                    elif tool_name == "delta":
                        assert decision.platform is not None
                        items = delta_items(loaded_bundle.data, decision.platform, policy.data)
                        evidence = build_issue_evidence(
                            loaded_bundle.data, items, decision.platform, policy.data, is_delta=True
                        )
                    elif tool_name == "impact":
                        assert decision.texture is not None
                        items = impact_items(loaded_bundle.data["current"], decision.texture)
                        evidence = build_impact_evidence(loaded_bundle.data, decision.texture, items)
                    else:
                        raise PlannerError("UNKNOWN_TOOL", f"未知只读工具: {tool_name}", retryable=False)

                    self.cache.set(cache_key, {"items": items, "evidence": evidence})
                break
            except TransientToolError:
                if attempt >= MAX_TRANSIENT_RETRIES:
                    raise
                retried = True
                await asyncio.sleep(0.01)

        duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        tool_record = ToolCallRecord(
            tool=tool_name,
            args=tool_args,
            duration_ms=duration_ms,
            cache_hit=cache_hit,
            retried=retried,
            item_count=len(items),
        )

        await self._emit_event(
            record,
            "tool_finished",
            {
                "tool": tool_name,
                "args": tool_args,
                "duration_ms": duration_ms,
                "cache_hit": cache_hit,
                "retried": retried,
                "item_count": len(items),
            },
        )
        return items, evidence, tool_record

    async def _fail_run(
        self,
        *,
        record: RunRecord,
        code: str,
        message: str,
        retryable: bool,
        t_start: float,
        llm_calls: int,
        token_usage: dict[str, int | None] | None,
    ) -> None:
        if record.cancel_requested or record.state in TERMINAL_STATES:
            return
        record.error = ErrorDetail(
            code=code,
            message=message,
            retryable=retryable,
            request_id=record.request_id,
        )
        record.stage = "任务执行失败"
        record.summary = message
        record.timings_ms["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 3)

        emitted = await self._emit_event(
            record,
            "failed",
            {
                "error_code": code,
                "message": message,
                "retryable": retryable,
                "request_id": record.request_id,
            },
        )
        if emitted:
            self.logger.record_run(
                request_id=record.request_id,
                run_id=record.run_id,
                session_id=record.request.session_id,
                mode=record.request.mode,
                bundle=record.bundle_id,
                platform=record.platform,
                action=record.action,
                tools=[tc.model_dump() for tc in record.tool_calls],
                state="failed",
                error_code=code,
                error_message=message,
                retryable=retryable,
                timings_ms=record.timings_ms,
                llm_calls=llm_calls,
                token_usage=token_usage,
            )

    @staticmethod
    def _extract_candidate_textures_from_result(
        decision: PlanDecision, items: list[str]
    ) -> list[str]:
        if decision.outcome_action == "impact" and decision.texture:
            return [decision.texture]
        cands: list[str] = []
        for item in items:
            if ":" in item:
                _, aid = item.split(":", 1)
                if aid not in cands:
                    cands.append(aid)
        if not cands and decision.focus_texture:
            cands.append(decision.focus_texture)
        return cands

    @staticmethod
    def _build_scope_note(
        decision: PlanDecision, bundle: LoadedBundle, policy: dict[str, Any]
    ) -> str:
        deliver_count = len(bundle.data["current"]["deliver"])
        if decision.outcome_action == "impact":
            return (
                f"检查范围：{bundle.display_name} ({bundle.bundle_id}) 当前版本 {deliver_count} 个交付特效根可达引用链；"
                "仅反映静态依赖拓扑，不含实机 GPU 耗时。"
            )
        limit = policy["limits_px"].get(decision.platform or "mobile")
        ver_text = "对比 previous → current 仅看新增" if decision.outcome_action == "delta" else "当前版本 current 全量交付依赖"
        return (
            f"检查范围：{bundle.display_name} ({bundle.bundle_id}) · {decision.platform} 平台（上限 {limit} px）· "
            f"{ver_text}（{deliver_count} 个交付 FX 根可达资源；未参与交付的备用资源不计入阻断，静态通过不等同于整包 GPU 性能达标）。"
        )

    @staticmethod
    def _build_completed_summary(
        *,
        decision: PlanDecision,
        bundle: LoadedBundle,
        policy: dict[str, Any],
        items: list[str],
        evidence: list[dict[str, Any]],
    ) -> str:
        if decision.outcome_action in ("audit", "delta"):
            affected_fx: set[str] = set()
            for ev in evidence:
                affected_fx.update(ev.get("affected_effects", []))
            limit = policy["limits_px"].get(decision.platform or "mobile")
            prefix = "本次版本新增检查" if decision.outcome_action == "delta" else "当前版本全量检查"
            if items:
                base = (
                    f"【{bundle.display_name} · {decision.platform}（≤{limit} px）· {prefix}】"
                    f"发现 {len(items)} 个阻断项，涉及 {len(affected_fx)} 个交付特效。"
                )
            else:
                if decision.outcome_action == "delta":
                    base = (
                        f"【{bundle.display_name} · {decision.platform}（≤{limit} px）· {prefix}】"
                        "未发现本次新增阻断项（0 项）。如需排查历史遗留问题请切换「全量检查」。"
                    )
                else:
                    base = (
                        f"【{bundle.display_name} · {decision.platform}（≤{limit} px）· {prefix}】"
                        "当前交付依赖链未发现静态资源阻断项（0 项）。"
                    )

            # Add focused texture detail if user specifically asked about one texture's compliance
            if decision.focus_texture:
                tex_obj = bundle.data["current"]["assets"].get(decision.focus_texture)
                if tex_obj and "width" in tex_obj and "height" in tex_obj:
                    w, h = tex_obj["width"], tex_obj["height"]
                    status_str = "超出上限（阻断）" if max(w, h) > limit else f"未超过 {limit} px 上限（合规）"
                    base += f" 关注资源 {decision.focus_texture} 当前尺寸为 {w} × {h} px，{status_str}。"
            return base

        # impact
        target = decision.texture or ""
        if items:
            return (
                f"【{bundle.display_name} · 影响范围】共 {len(items)} 个交付特效直接或间接依赖 {target}："
                f"{', '.join(items)}。"
            )
        return (
            f"【{bundle.display_name} · 影响范围】当前交付清单中没有任何特效依赖 {target}（0 个受影响交付 FX）。"
        )
