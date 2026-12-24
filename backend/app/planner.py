"""Offline rule-based planner and optional OpenAI-compatible LLM planner.

Neither planner is allowed to fabricate blocking items or dependency paths:
all domain results are computed exclusively by deterministic tools in domain.py.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
import re
from typing import Any

from urllib.parse import urlparse

import httpx
from pydantic import ValidationError

from .domain import audit_items, delta_items
from .schemas import LLMPlanSchema, RunCreateRequest
from .session_store import PendingIntent, SessionState
from .snapshot_adapter import PROJECT_ROOT, LoadedBundle, LoadedPolicy, is_safe_identifier


class PlannerError(Exception):
    """Base error during intent planning."""

    def __init__(self, code: str, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


class InputValidationError(PlannerError):
    """Raised on unsafe input, unknown referenced asset, or malformed request."""

    def __init__(self, message: str) -> None:
        super().__init__("INVALID_INPUT", message, retryable=False)


class ModelNotConfiguredError(PlannerError):
    """Raised when mode='llm' is requested without configured credentials."""

    def __init__(self, message: str = "未配置大模型 API 密钥。请配置 VFX_LLM_API_KEY 后重试，或切换至离线规则模式。") -> None:
        super().__init__("MODEL_NOT_CONFIGURED", message, retryable=False)


class ModelExecutionError(PlannerError):
    """Raised when the external LLM fails, times out, or fails schema validation."""


SAMPLING_CHECKLIST = [
    "目标平台与测试设备型号（如移动端具体 SoC/机型，或 PC 显卡型号与驱动版本）",
    "固定复现场景、镜头角度、并发特效数量与分辨率设置",
    "对比基准版本号与当前改动版本号（保证同场景 A/B 对照）",
    "同场景改动前后帧耗时 / GPU Pass 耗时实测数据（ms）",
    "性能分析工具截帧或采样记录（如 RenderDoc、Unreal Insights、Unity Profiler、Snapdragon Profiler）",
]


@dataclass
class PlanDecision:
    outcome_action: str  # audit | delta | impact | ask_platform | need_profile | clarify_target | clarify_conflict
    bundle: str
    platform: str | None = None
    texture: str | None = None
    focus_texture: str | None = None
    candidates: list[str] = field(default_factory=list)
    clarification_message: str | None = None
    pending_intent: PendingIntent | None = None
    explanation_hint: str | None = None
    llm_calls: int = 0
    token_usage: dict[str, int | None] | None = None


_UNSAFE_PATH_PATTERNS = (
    re.compile(r"(?:^|[\s'\"])(?:[A-Za-z]:\\|\\\\|/etc/|/proc/|/var/|\.\./|\.\.\\)"),
    re.compile(r"\.(?:exe|bat|cmd|ps1|sh|dll|so)\b", re.IGNORECASE),
    re.compile(r"(?:rm\s+-rf|del\s+/[fqs]|powershell\s+-|cmd\.exe)", re.IGNORECASE),
)

_PROFILE_PATTERNS = (
    re.compile(r"掉帧|帧率|帧耗时|每帧|几毫秒|毫秒|卡顿|性能采样|渲染耗时|拖慢|耗时.*(?:下降|增加|变化|多少)|瓶颈归因|显存带宽|发热|功耗"),
    re.compile(r"\b(?:fps|gpu|ms|frame\s*time|draw\s*call|overdraw|shader\s*cost)\b", re.IGNORECASE),
)

_IMPACT_PATTERNS = (
    re.compile(r"影响哪|影响谁|波及|哪些特效|哪几个特效|哪个特效.*(?:引用|依赖|使用|用到)|谁引用|谁依赖|谁用|依赖它|影响范围|受影响|使用了.*(?:纹理|贴图|材质|资源)"),
    re.compile(r"哪些\s*FX", re.IGNORECASE),
)

_DELTA_PATTERNS = (
    re.compile(r"新增|新引入|只看新增|仅看新增|本次引入|这次引入|相对上一版|相比上版|对比上[一]?版|不要列旧|不列旧|不看旧|新出的|新加的"),
)

_AUDIT_PATTERNS = (
    re.compile(r"阻断|规则|没通过|什么问题|有哪些问题|资源检查|卡住|合规|尺寸|限制|超限|扫一下|全量|全部问题|当前有哪些|错误|缺失"),
)

_ANAPHORA_PATTERN = re.compile(r"刚才那张|那张图|那张贴图|那张纹理|这张图|这张贴图|这张纹理|该贴图|该纹理|这个资源|那个资源|依赖它|影响它|它影响")
_EXPLICIT_NO_PLATFORM_PATTERN = re.compile(r"还没告诉你目标平台|未指定平台|没选平台|不指定平台|未提供平台")
_SIZE_COMPLIANCE_PATTERN = re.compile(r"尺寸|限制|合规|超限|多大|分辨率")


def check_question_safety(question: str | None, texture: str | None) -> None:
    if texture is not None and not is_safe_identifier(texture):
        raise InputValidationError(f"非法的资源标识符: {texture!r}（拒绝路径或特殊字符）。")
    if question:
        for pat in _UNSAFE_PATH_PATTERNS:
            if pat.search(question):
                raise InputValidationError("检测到疑似系统路径或命令片段。本工具仅接受已注册资源包与只读清单查询。")


def _extract_platforms_from_text(question: str, policy: dict[str, Any]) -> list[str]:
    found: set[str] = set()
    # Scrub negated mentions first so "不看PC只看手游" does not trigger false conflict
    scrubbed = re.sub(
        r"(?:不看|不是|而非|不要|不含|除了)\s*(?:PC|pc|桌面端?|手游包?|移动端?|移动包|手机端?|mobile)",
        " ",
        question,
    )
    for term, mapped in policy.get("terms", {}).items():
        if mapped in policy["limits_px"] and term in scrubbed:
            found.add(mapped)

    if re.search(r"移动(?:端|包)?|手游(?:包)?|手机(?:端)?", scrubbed) or re.search(
        r"\b(?:mobile|android|ios)\b", scrubbed, re.IGNORECASE
    ):
        found.add("mobile")
    if re.search(r"桌面(?:端)?|电脑(?:端)?|端游", scrubbed) or re.search(
        r"(?<![A-Za-z0-9_])pc(?![A-Za-z0-9_])", scrubbed, re.IGNORECASE
    ):
        found.add("pc")
    return sorted(found)


def _extract_mentioned_bundles(
    question: str, registered_bundles: list[dict[str, Any]]
) -> list[str]:
    matched: list[str] = []
    for item in registered_bundles:
        bid = item["id"]
        dname = item["display_name"]
        if dname and dname in question:
            matched.append(bid)
        elif re.search(rf"(?<![A-Za-z0-9_]){re.escape(bid)}(?![A-Za-z0-9_])", question, re.IGNORECASE):
            matched.append(bid)
    return sorted(set(matched))


def _extract_textures_from_text(
    question: str,
    known_assets: list[str],
    known_textures: list[str],
    policy: dict[str, Any],
) -> list[str]:
    matched: list[str] = []
    known_asset_map = {a.lower(): a for a in known_assets}

    # 1. Explicit asset ID tokens like T_Ember_Core
    id_tokens = re.findall(r"\b(?:T|M|FX)_[A-Za-z0-9_]+\b", question)
    for tok in id_tokens:
        canonical = known_asset_map.get(tok.lower())
        if canonical is None:
            raise InputValidationError(f"资源 '{tok}' 不属于当前资源包或已知引用集合。")
        if canonical in known_textures or canonical.startswith("T_"):
            matched.append(canonical)

    # 2. Policy term semantic mapping (e.g., 核心 -> Core, 拖尾 -> Trail, 尘雾 -> Dust, 备用 -> Spare)
    limits = policy.get("limits_px", {})
    for cn_term, en_token in policy.get("terms", {}).items():
        if en_token in limits:
            continue
        term_hit = cn_term in question or bool(
            re.search(rf"(?<![A-Za-z0-9_]){re.escape(en_token)}(?![A-Za-z0-9_])", question, re.IGNORECASE)
        )
        if term_hit:
            suffix = f"_{en_token}".lower()
            for tex in known_textures:
                if tex.lower().endswith(suffix) or en_token.lower() in tex.lower().split("_"):
                    matched.append(tex)

    # Deduplicate preserving order
    deduped: list[str] = []
    for item in matched:
        if item not in deduped:
            deduped.append(item)
    return deduped


def _matches_any(patterns: tuple[re.Pattern[str], ...], text: str) -> bool:
    return any(p.search(text) for p in patterns)


class OfflineRulePlanner:
    """Deterministic, zero-key NLU planner driven by policy.json and bundle graph."""

    def plan(
        self,
        request: RunCreateRequest,
        bundle: LoadedBundle,
        policy: LoadedPolicy,
        session: SessionState,
        registered_bundles: list[dict[str, Any]],
        known_assets: list[str],
        known_textures: list[str],
    ) -> PlanDecision:
        check_question_safety(request.question, request.texture)
        question = request.question or ""

        if not question and request.action is None:
            raise InputValidationError("请提供自然语言问题（question）或显式操作类型（action）。")

        # Validate explicit request.texture against current bundle
        if request.texture is not None and request.texture not in known_assets:
            raise InputValidationError(
                f"指定资源 '{request.texture}' 不属于当前资源包 '{bundle.bundle_id}' 的已知或被引用资产集合。"
            )

        # 1. Check same-turn bundle conflicts
        if question:
            mentioned_bundles = _extract_mentioned_bundles(question, registered_bundles)
            if len(mentioned_bundles) > 1:
                return PlanDecision(
                    outcome_action="clarify_conflict",
                    bundle=bundle.bundle_id,
                    candidates=mentioned_bundles,
                    clarification_message=(
                        f"同一轮提问中同时提及了多个资源包（{', '.join(mentioned_bundles)}），"
                        "请先确认本次要检查的资源包。"
                    ),
                )
            if len(mentioned_bundles) == 1 and mentioned_bundles[0] != bundle.bundle_id:
                return PlanDecision(
                    outcome_action="clarify_conflict",
                    bundle=bundle.bundle_id,
                    candidates=[bundle.bundle_id, mentioned_bundles[0]],
                    clarification_message=(
                        f"当前工作台选中的资源包为「{bundle.display_name} ({bundle.bundle_id})」，"
                        f"但问题文本指向了「{mentioned_bundles[0]}」。请确认要检查哪一个资源包后再执行。"
                    ),
                )

        # 2. Extract platform mentions & check same-turn platform conflicts
        text_platforms = _extract_platforms_from_text(question, policy.data) if question else []
        if len(text_platforms) > 1:
            return PlanDecision(
                outcome_action="clarify_conflict",
                bundle=bundle.bundle_id,
                candidates=["mobile", "pc"],
                clarification_message="同一轮提问中同时包含移动端与 PC 两个目标平台，请先明确要按哪个平台规则执行检查。",
            )
        text_platform = text_platforms[0] if len(text_platforms) == 1 else None
        if request.platform and text_platform and request.platform != text_platform:
            return PlanDecision(
                outcome_action="clarify_conflict",
                bundle=bundle.bundle_id,
                candidates=[request.platform, text_platform],
                clarification_message=(
                    f"请求参数指定了平台 '{request.platform}'，但问题文本明确要求 '{text_platform}'。"
                    "两个显式参数冲突，请确认目标平台。"
                ),
            )

        explicit_no_platform = bool(question and _EXPLICIT_NO_PLATFORM_PATTERN.search(question))
        turn_platform = request.platform or text_platform

        # 3. Extract texture mentions & check same-turn texture conflicts
        text_textures = (
            _extract_textures_from_text(question, known_assets, known_textures, policy.data)
            if question
            else []
        )
        if request.texture and text_textures and request.texture not in text_textures:
            return PlanDecision(
                outcome_action="clarify_conflict",
                bundle=bundle.bundle_id,
                candidates=[request.texture, *text_textures],
                clarification_message=(
                    f"请求参数指定了资源 '{request.texture}'，但问题文本指向了 '{', '.join(text_textures)}'。"
                    "请先确认要查询的目标资源。"
                ),
            )

        # 4. Detect explicit text intent cues
        is_profile = bool(question and _matches_any(_PROFILE_PATTERNS, question))
        is_impact_text = bool(question and _matches_any(_IMPACT_PATTERNS, question))
        is_delta_text = bool(question and _matches_any(_DELTA_PATTERNS, question))
        is_audit_text = bool(question and _matches_any(_AUDIT_PATTERNS, question))
        has_anaphora = bool(question and _ANAPHORA_PATTERN.search(question))

        # Check explicit request.action vs explicit text intent conflicts
        if request.action == "impact" and (is_delta_text or is_profile):
            return PlanDecision(
                outcome_action="clarify_conflict",
                bundle=bundle.bundle_id,
                clarification_message="请求参数 action='impact' 与问题文本意图冲突，请确认操作类型。",
            )
        if request.action == "delta" and (is_impact_text or is_profile):
            return PlanDecision(
                outcome_action="clarify_conflict",
                bundle=bundle.bundle_id,
                clarification_message="请求参数 action='delta' 与问题文本意图冲突，请确认操作类型。",
            )
        if request.action == "audit" and (is_delta_text or is_impact_text or is_profile):
            return PlanDecision(
                outcome_action="clarify_conflict",
                bundle=bundle.bundle_id,
                clarification_message="请求参数 action='audit' 与问题文本中的新增/影响/性能意图冲突，请确认操作类型。",
            )

        # 5. Runtime GPU / frame-time questions always require profiling data
        if is_profile and request.action is None:
            return PlanDecision(
                outcome_action="need_profile",
                bundle=bundle.bundle_id,
                platform=turn_platform or session.platform,
                focus_texture=text_textures[0] if len(text_textures) == 1 else None,
                clarification_message=(
                    "仅凭静态资源清单与引用关系无法确认实际 GPU 帧耗时、掉帧归因或毫秒级收益。"
                    "请补充实机性能采样数据后再做归因判断。"
                ),
            )

        # 6. Resume pending clarification if user is answering the follow-up
        pending = session.pending_intent
        if (
            pending is not None
            and pending.bundle == bundle.bundle_id
            and request.action is None
            and not is_impact_text
            and not is_delta_text
        ):
            if pending.waiting_for == "platform" and turn_platform in ("mobile", "pc"):
                return PlanDecision(
                    outcome_action=pending.action,
                    bundle=bundle.bundle_id,
                    platform=turn_platform,
                    focus_texture=pending.focus_texture,
                )
            if pending.waiting_for == "texture":
                chosen = request.texture or (text_textures[0] if len(text_textures) == 1 else None)
                if chosen:
                    return PlanDecision(
                        outcome_action=pending.action,
                        bundle=bundle.bundle_id,
                        platform=turn_platform or pending.platform or session.platform,
                        texture=chosen,
                    )

        # 7. Impact analysis
        if request.action == "impact" or is_impact_text:
            target_tex: str | None = request.texture
            if target_tex is None:
                if len(text_textures) == 1:
                    target_tex = text_textures[0]
                elif len(text_textures) > 1:
                    return PlanDecision(
                        outcome_action="clarify_target",
                        bundle=bundle.bundle_id,
                        candidates=text_textures,
                        clarification_message=f"问题中匹配到多个资源（{', '.join(text_textures)}），请选择要查询影响范围的具体纹理。",
                        pending_intent=PendingIntent(
                            action="impact",
                            bundle=bundle.bundle_id,
                            waiting_for="texture",
                            candidates=text_textures,
                            original_question=question,
                        ),
                    )
                else:
                    # Resolve anaphora within the SAME bundle only
                    if session.bundle_switched_at_turn and has_anaphora:
                        return PlanDecision(
                            outcome_action="clarify_target",
                            bundle=bundle.bundle_id,
                            candidates=known_textures,
                            clarification_message=(
                                f"已切换至新资源包「{bundle.display_name} ({bundle.bundle_id})」，"
                                "已隔离上一资源包的上下文，请从当前资源包中重新选择目标纹理。"
                            ),
                            pending_intent=PendingIntent(
                                action="impact",
                                bundle=bundle.bundle_id,
                                waiting_for="texture",
                                candidates=known_textures,
                                original_question=question,
                            ),
                        )
                    if session.selected_texture and session.selected_texture in known_assets:
                        target_tex = session.selected_texture
                    elif len(session.last_candidate_textures) == 1 and session.last_candidate_textures[0] in known_assets:
                        target_tex = session.last_candidate_textures[0]
                    else:
                        cands = [t for t in session.last_candidate_textures if t in known_assets] or known_textures
                        return PlanDecision(
                            outcome_action="clarify_target",
                            bundle=bundle.bundle_id,
                            candidates=cands,
                            clarification_message=(
                                f"当前指代不够明确，请从「{bundle.display_name}」的候选纹理中选择要分析影响范围的目标资源。"
                            ),
                            pending_intent=PendingIntent(
                                action="impact",
                                bundle=bundle.bundle_id,
                                waiting_for="texture",
                                candidates=cands,
                                original_question=question,
                            ),
                        )
            return PlanDecision(
                outcome_action="impact",
                bundle=bundle.bundle_id,
                platform=turn_platform or session.platform,
                texture=target_tex,
            )

        # If user switched bundle and used vague anaphora like "刚才那张图怎么样" without specifying impact
        if has_anaphora and not text_textures and session.bundle_switched_at_turn:
            return PlanDecision(
                outcome_action="clarify_target",
                bundle=bundle.bundle_id,
                candidates=known_textures,
                clarification_message=(
                    f"已切换至资源包「{bundle.display_name} ({bundle.bundle_id})」，"
                    "旧资源包的指代已清空。请重新选择当前包中的资源或明确检查动作。"
                ),
                pending_intent=PendingIntent(
                    action="impact",
                    bundle=bundle.bundle_id,
                    waiting_for="texture",
                    candidates=known_textures,
                    original_question=question,
                ),
            )

        # 8. Determine audit vs delta
        if request.action in ("audit", "delta"):
            chosen_action = request.action
        elif is_delta_text:
            chosen_action = "delta"
        elif is_audit_text:
            chosen_action = "audit"
        elif turn_platform and session.last_action in ("audit", "delta"):
            # Cross-turn platform follow-up such as "那 PC 呢？"
            chosen_action = session.last_action
        elif session.last_action in ("audit", "delta") and not question:
            chosen_action = session.last_action
        else:
            chosen_action = "audit"

        focus_texture = text_textures[0] if len(text_textures) == 1 else request.texture
        effective_platform = turn_platform or (None if explicit_no_platform else session.platform)

        # 9. Check whether missing platform affects the conclusion
        if effective_platform is None:
            if chosen_action == "delta":
                mob_res = delta_items(bundle.data, "mobile", policy.data)
                pc_res = delta_items(bundle.data, "pc", policy.data)
            else:
                mob_res = audit_items(bundle.data["current"], "mobile", policy.data)
                pc_res = audit_items(bundle.data["current"], "pc", policy.data)

            if focus_texture and question and _SIZE_COMPLIANCE_PATTERN.search(question):
                mob_focus = [x for x in mob_res if x.endswith(f":{focus_texture}")]
                pc_focus = [x for x in pc_res if x.endswith(f":{focus_texture}")]
                differs = mob_focus != pc_focus
            else:
                differs = mob_res != pc_res

            if differs:
                limits = policy.data["limits_px"]
                tex_note = f"（涉及资源 {focus_texture}）" if focus_texture else ""
                return PlanDecision(
                    outcome_action="ask_platform",
                    bundle=bundle.bundle_id,
                    focus_texture=focus_texture,
                    candidates=["mobile", "pc"],
                    clarification_message=(
                        f"尚未指定目标平台{tex_note}，且移动端（上限 {limits['mobile']} px）"
                        f"与 PC（上限 {limits['pc']} px）在该检查下的判定结论不同。请先选择移动端（mobile）或 PC。"
                    ),
                    pending_intent=PendingIntent(
                        action=chosen_action,
                        bundle=bundle.bundle_id,
                        waiting_for="platform",
                        focus_texture=focus_texture,
                        candidates=["mobile", "pc"],
                        original_question=question,
                    ),
                )
            # Platform does not affect conclusion; default to mobile while recording equivalence
            effective_platform = "mobile"

        return PlanDecision(
            outcome_action=chosen_action,
            bundle=bundle.bundle_id,
            platform=effective_platform,
            focus_texture=focus_texture,
        )


def _read_dotenv_fallback() -> dict[str, str]:
    """Reads PROJECT_ROOT/.env as fallback key-values without mutating os.environ."""
    env_path = PROJECT_ROOT / ".env"
    if not env_path.is_file():
        return {}
    values: dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip().strip('"').strip("'")
        if key:
            values[key] = val
    return values


def _is_loopback_base_url(base_url: str) -> bool:
    try:
        host = (urlparse(base_url).hostname or "").lower()
    except ValueError:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


def _extract_json_from_llm_content(raw_content: str) -> str:
    """Strips Qwen/DeepSeek <think>...</think> blocks and Markdown fences before JSON parsing."""
    without_think = re.sub(r"<think>[\s\S]*?</think>", "", raw_content, flags=re.IGNORECASE).strip()
    without_fence = re.sub(r"^```(?:json)?\s*|\s*```$", "", without_think.strip())
    cleaned = without_fence.strip()
    if not cleaned.startswith("{"):
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1 and end > start:
            return cleaned[start : end + 1]
    return cleaned


@dataclass(frozen=True)
class LLMConfig:
    api_key: str | None
    base_url: str
    model: str
    timeout_s: float = 60.0

    @classmethod
    def from_env(cls, dotenv_override: dict[str, str] | None = None) -> "LLMConfig":
        dotenv_vals = dotenv_override if dotenv_override is not None else _read_dotenv_fallback()

        def _get(name: str, default: str = "") -> str:
            if name in os.environ:
                return os.environ[name]
            return dotenv_vals.get(name, default)

        raw_base = _get("VFX_LLM_BASE_URL", "").strip().rstrip("/")
        base_explicitly_set = bool(raw_base)
        base_url = raw_base or "https://api.openai.com/v1"

        api_key: str | None = (
            _get("VFX_LLM_API_KEY").strip()
            or _get("OPENAI_API_KEY").strip()
            or None
        )
        # Local inference servers (Ollama / vLLM / LM Studio / llama.cpp) on 127.0.0.1/localhost
        # do not require a cloud API key once VFX_LLM_BASE_URL is explicitly pointed at them.
        if api_key is None and base_explicitly_set and _is_loopback_base_url(base_url):
            api_key = "local"

        model = _get("VFX_LLM_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"
        default_timeout = "90.0" if _is_loopback_base_url(base_url) else "20.0"
        try:
            timeout_s = float(_get("VFX_LLM_TIMEOUT_S", default_timeout))
        except ValueError:
            timeout_s = float(default_timeout)
        return cls(api_key=api_key, base_url=base_url, model=model, timeout_s=timeout_s)

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key)

    @property
    def is_local_endpoint(self) -> bool:
        return _is_loopback_base_url(self.base_url)


class OpenAICompatibleLLMPlanner:
    """Optional real LLM planner with strict Pydantic output validation.

    Only plans tool calls and parameter extraction; never generates or overrides
    tool answers or dependency paths.
    """

    def __init__(
        self,
        config: LLMConfig | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._config = config or LLMConfig.from_env()
        self._transport = http_transport
        self._offline_guard = OfflineRulePlanner()

    @property
    def config(self) -> LLMConfig:
        return self._config

    async def plan(
        self,
        request: RunCreateRequest,
        bundle: LoadedBundle,
        policy: LoadedPolicy,
        session: SessionState,
        registered_bundles: list[dict[str, Any]],
        known_assets: list[str],
        known_textures: list[str],
    ) -> PlanDecision:
        check_question_safety(request.question, request.texture)
        if not self._config.is_configured:
            raise ModelNotConfiguredError()

        # Check deterministic same-turn parameter conflicts or broken cross-bundle anaphora first
        offline_precheck = self._offline_guard.plan(
            request=request,
            bundle=bundle,
            policy=policy,
            session=session,
            registered_bundles=registered_bundles,
            known_assets=known_assets,
            known_textures=known_textures,
        )
        if offline_precheck.outcome_action in ("clarify_conflict", "clarify_target"):
            return offline_precheck

        system_prompt = (
            "You are the intent planner for VFX Copilot, a read-only VFX asset manifest checker.\n"
            "You ONLY classify user intent and extract structured tool arguments as strict JSON.\n"
            "NEVER compute or guess blocking items or asset paths.\n"
            "Allowed actions:\n"
            "- 'audit': check all blocking issues in current delivery snapshot for a platform.\n"
            "- 'delta': check ONLY newly introduced blocking issues in current vs previous snapshot.\n"
            "- 'impact': find delivery FX depending on a specific texture.\n"
            "- 'ask_platform': platform is missing and required to judge compliance.\n"
            "- 'need_profile': user asks about GPU frame time (ms), FPS drop attribution, or runtime GPU cost.\n"
            "Output ONLY a JSON object matching: "
            '{"action": "...", "platform": "mobile"|"pc"|null, "texture": "T_..."|null, '
            '"focus_texture": "T_..."|null, "explanation_hint": "..."}'
        )
        user_context = {
            "bundle_id": bundle.bundle_id,
            "bundle_display_name": bundle.display_name,
            "known_textures": known_textures,
            "policy_limits_px": policy.data["limits_px"],
            "policy_terms": policy.data.get("terms", {}),
            "session_context": {
                "platform": session.platform,
                "last_action": session.last_action,
                "selected_texture": session.selected_texture,
                "pending_waiting_for": session.pending_intent.waiting_for if session.pending_intent else None,
                "pending_action": session.pending_intent.action if session.pending_intent else None,
            },
            "explicit_request": {
                "platform": request.platform,
                "action": request.action,
                "texture": request.texture,
                "question": request.question,
            },
        }

        payload = {
            "model": self._config.model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(user_context, ensure_ascii=False)},
            ],
        }
        headers = {
            "Authorization": f"Bearer {self._config.api_key}",
            "Content-Type": "application/json",
        }

        try:
            # Bypass system HTTP_PROXY for localhost/127.0.0.1 inference servers (Ollama/vLLM)
            async with httpx.AsyncClient(
                timeout=self._config.timeout_s,
                transport=self._transport,
                trust_env=not self._config.is_local_endpoint,
            ) as client:
                resp = await client.post(
                    f"{self._config.base_url}/chat/completions",
                    headers=headers,
                    json=payload,
                )
        except httpx.TimeoutException as exc:
            raise ModelExecutionError(
                "MODEL_TIMEOUT",
                f"模型请求超时（>{self._config.timeout_s}s）。可重试或切换离线规则模式。",
                retryable=True,
            ) from exc
        except httpx.HTTPError as exc:
            raise ModelExecutionError(
                "MODEL_NETWORK_ERROR",
                f"模型服务网络连接失败：{exc}",
                retryable=True,
            ) from exc

        if resp.status_code >= 500:
            raise ModelExecutionError(
                "MODEL_UPSTREAM_ERROR",
                f"模型服务端返回 {resp.status_code} 错误，可稍后重试或切回离线模式。",
                retryable=True,
            )
        if resp.status_code != 200:
            raise ModelExecutionError(
                "MODEL_REQUEST_REJECTED",
                f"模型请求被拒绝（HTTP {resp.status_code}），请核查模型配置与密钥权限。",
                retryable=False,
            )

        try:
            body = resp.json()
            raw_content = body["choices"][0]["message"]["content"]
            cleaned = _extract_json_from_llm_content(raw_content)
            parsed_json = json.loads(cleaned)
            validated = LLMPlanSchema.model_validate(parsed_json)
        except (KeyError, IndexError, TypeError, json.JSONDecodeError, ValidationError) as exc:
            raise ModelExecutionError(
                "MODEL_SCHEMA_INVALID",
                f"模型输出未通过结构化协议校验：{exc}",
                retryable=False,
            ) from exc

        usage_raw = body.get("usage") if isinstance(body, dict) else None
        token_usage = {
            "prompt_tokens": usage_raw.get("prompt_tokens") if isinstance(usage_raw, dict) else None,
            "completion_tokens": usage_raw.get("completion_tokens") if isinstance(usage_raw, dict) else None,
            "total_tokens": usage_raw.get("total_tokens") if isinstance(usage_raw, dict) else None,
        }

        # Validate extracted texture IDs against the current bundle's known assets
        chosen_tex = request.texture or validated.texture
        if chosen_tex is not None and chosen_tex not in known_assets:
            raise ModelExecutionError(
                "MODEL_HALLUCINATED_ASSET",
                f"模型提取的资源 '{chosen_tex}' 不存在于当前资源包 '{bundle.bundle_id}'，已拦截无效输出。",
                retryable=False,
            )
        focus_tex = validated.focus_texture
        if focus_tex is not None and focus_tex not in known_assets:
            focus_tex = None

        chosen_action = request.action or validated.action
        chosen_platform = request.platform or validated.platform or session.platform

        if chosen_action == "need_profile":
            return PlanDecision(
                outcome_action="need_profile",
                bundle=bundle.bundle_id,
                platform=chosen_platform,
                focus_texture=focus_tex,
                clarification_message=(
                    "仅凭静态资源清单与引用关系无法确认实际 GPU 帧耗时或掉帧归因，请补充实机性能采样数据。"
                ),
                explanation_hint=validated.explanation_hint,
                llm_calls=1,
                token_usage=token_usage,
            )

        if chosen_action == "impact":
            if not chosen_tex:
                cands = [t for t in session.last_candidate_textures if t in known_assets] or known_textures
                return PlanDecision(
                    outcome_action="clarify_target",
                    bundle=bundle.bundle_id,
                    candidates=cands,
                    clarification_message="请选择要分析影响范围的目标纹理资源。",
                    pending_intent=PendingIntent(
                        action="impact",
                        bundle=bundle.bundle_id,
                        waiting_for="texture",
                        candidates=cands,
                        original_question=request.question,
                    ),
                    llm_calls=1,
                    token_usage=token_usage,
                )
            return PlanDecision(
                outcome_action="impact",
                bundle=bundle.bundle_id,
                platform=chosen_platform,
                texture=chosen_tex,
                explanation_hint=validated.explanation_hint,
                llm_calls=1,
                token_usage=token_usage,
            )

        # Enforce platform diff check deterministically even if LLM said audit/delta/ask_platform
        if chosen_action in ("audit", "delta", "ask_platform"):
            base_tool_action = "delta" if chosen_action == "delta" else "audit"
            if chosen_platform is None:
                if base_tool_action == "delta":
                    mob_res = delta_items(bundle.data, "mobile", policy.data)
                    pc_res = delta_items(bundle.data, "pc", policy.data)
                else:
                    mob_res = audit_items(bundle.data["current"], "mobile", policy.data)
                    pc_res = audit_items(bundle.data["current"], "pc", policy.data)

                if mob_res != pc_res or chosen_action == "ask_platform":
                    limits = policy.data["limits_px"]
                    return PlanDecision(
                        outcome_action="ask_platform",
                        bundle=bundle.bundle_id,
                        focus_texture=focus_tex or chosen_tex,
                        candidates=["mobile", "pc"],
                        clarification_message=(
                            f"未指定目标平台，且移动端（≤{limits['mobile']} px）与 PC（≤{limits['pc']} px）"
                            "规则下结论不同，请先确认目标平台。"
                        ),
                        pending_intent=PendingIntent(
                            action=base_tool_action,
                            bundle=bundle.bundle_id,
                            waiting_for="platform",
                            focus_texture=focus_tex or chosen_tex,
                            candidates=["mobile", "pc"],
                            original_question=request.question,
                        ),
                        explanation_hint=validated.explanation_hint,
                        llm_calls=1,
                        token_usage=token_usage,
                    )
                chosen_platform = "mobile"

            return PlanDecision(
                outcome_action=base_tool_action,
                bundle=bundle.bundle_id,
                platform=chosen_platform,
                focus_texture=focus_tex or chosen_tex,
                explanation_hint=validated.explanation_hint,
                llm_calls=1,
                token_usage=token_usage,
            )

        raise ModelExecutionError(
            "MODEL_UNSUPPORTED_ACTION",
            f"模型返回了未知动作：{chosen_action}",
            retryable=False,
        )
