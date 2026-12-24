import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  cancelRun,
  clearSessionApi,
  downloadRunReport,
  fetchBundles,
  fetchHealth,
  fetchRunStatus,
  lookupDiagnostics,
  notifyTextureSelected,
  submitRun,
} from "./api";
import {
  BundleMeta,
  DebugOptions,
  EvidenceRecord,
  HealthInfo,
  ModeType,
  PlatformType,
  RunCreatePayload,
  RunEvent,
  RunStatusResponse,
  ToolActionType,
} from "./types";

function makeId(prefix: string): string {
  const rand = Math.random().toString(36).slice(2, 8);
  return `${prefix}-${Date.now().toString(36)}-${rand}`;
}

interface HistoryTurn {
  requestId: string;
  runId: string;
  promptLabel: string;
  state: string;
  action: string | null;
  bundle: string;
  platform: string | null;
  summary: string;
  totalMs?: number;
}

const TERMINAL_STATES = new Set(["completed", "clarification", "failed", "cancelled"]);

export function App() {
  const [sessionId, setSessionId] = useState<string>(() => makeId("sess"));
  const [health, setHealth] = useState<HealthInfo | null>(null);
  const [bundles, setBundles] = useState<BundleMeta[]>([]);
  const [selectedBundle, setSelectedBundle] = useState<string>("Ember");
  const [selectedPlatform, setSelectedPlatform] = useState<PlatformType | "">("mobile");
  const [platformTouchedForChat, setPlatformTouchedForChat] = useState<boolean>(true);
  const [selectedTextureForImpact, setSelectedTextureForImpact] = useState<string>("");
  const [mode, setMode] = useState<ModeType>("offline");

  const [currentRun, setCurrentRun] = useState<RunStatusResponse | null>(null);
  const [lastValidRun, setLastValidRun] = useState<RunStatusResponse | null>(null);
  const [lastPayload, setLastPayload] = useState<RunCreatePayload | null>(null);
  const [events, setEvents] = useState<RunEvent[]>([]);
  const [selectedEvidenceItem, setSelectedEvidenceItem] = useState<string | null>(null);

  const [issueTypeFilter, setIssueTypeFilter] = useState<"all" | "missing" | "oversize">("all");
  const [searchQuery, setSearchQuery] = useState<string>("");
  const [questionInput, setQuestionInput] = useState<string>("");
  const [history, setHistory] = useState<HistoryTurn[]>([]);
  const [toastMsg, setToastMsg] = useState<string | null>(null);
  const [bundleSwitchNotice, setBundleSwitchNotice] = useState<string | null>(null);

  // Fault & latency drill controls
  const [showDrill, setShowDrill] = useState<boolean>(false);
  const [drillDelayMs, setDrillDelayMs] = useState<number>(0);
  const [drillFault, setDrillFault] = useState<DebugOptions["fault"]>(null);
  const [diagLookupId, setDiagLookupId] = useState<string>("");
  const [diagOutput, setDiagOutput] = useState<string | null>(null);

  const activeRunIdRef = useRef<string | null>(null);
  const eventSourceRef = useRef<EventSource | null>(null);
  const lastSeqRef = useRef<number>(0);

  useEffect(() => {
    void (async () => {
      try {
        const [h, b] = await Promise.all([fetchHealth(), fetchBundles()]);
        setHealth(h);
        setBundles(b.bundles);
        if (b.bundles.length > 0) {
          const ember = b.bundles.find((x) => x.id === "Ember") || b.bundles[0];
          setSelectedBundle(ember.id);
          setSelectedTextureForImpact(ember.known_textures[0] || "");
        }
      } catch (err) {
        setToastMsg(`初始化连接后端失败: ${err instanceof Error ? err.message : String(err)}`);
      }
    })();
    return () => {
      eventSourceRef.current?.close();
    };
  }, []);

  const currentBundleMeta = useMemo(
    () => bundles.find((b) => b.id === selectedBundle) || null,
    [bundles, selectedBundle]
  );

  function showToast(msg: string) {
    setToastMsg(msg);
    window.setTimeout(() => {
      setToastMsg((prev) => (prev === msg ? null : prev));
    }, 3200);
  }

  function handleBundleChange(newBundleId: string) {
    setSelectedBundle(newBundleId);
    const meta = bundles.find((b) => b.id === newBundleId);
    setSelectedTextureForImpact(meta?.known_textures[0] || "");
    setSelectedEvidenceItem(null);
    setCurrentRun(null);
    setLastValidRun(null);
    setEvents([]);
    setIssueTypeFilter("all");
    setSearchQuery("");
    setBundleSwitchNotice(
      `已切换至资源包「${meta?.display_name || newBundleId} (${newBundleId})」：已清空上一资源包的选中纹理、依赖路径与待追问状态。`
    );
  }

  function handlePlatformSelect(val: PlatformType | "") {
    setSelectedPlatform(val);
    setPlatformTouchedForChat(true);
  }

  function attachEventStream(runId: string, promptLabel: string, afterSeq = 0) {
    eventSourceRef.current?.close();
    const url = `/api/runs/${encodeURIComponent(runId)}/events?after_seq=${afterSeq}`;
    const es = new EventSource(url);
    eventSourceRef.current = es;

    const handleIncoming = (rawEvent: MessageEvent) => {
      if (activeRunIdRef.current !== runId) {
        es.close();
        return;
      }
      try {
        const parsed = JSON.parse(rawEvent.data) as RunEvent;
        if (parsed.seq <= lastSeqRef.current) return;
        lastSeqRef.current = parsed.seq;
        setEvents((prev) => [...prev, parsed]);

        if (TERMINAL_STATES.has(parsed.type)) {
          es.close();
          void finalizeRunState(runId, promptLabel);
        } else {
          void fetchRunStatus(runId).then((st) => {
            if (activeRunIdRef.current === runId) {
              setCurrentRun(st);
            }
          });
        }
      } catch {
        // ignore malformed chunk
      }
    };

    for (const evtName of [
      "accepted",
      "planned",
      "tool_started",
      "tool_finished",
      "completed",
      "clarification",
      "failed",
      "cancelled",
    ]) {
      es.addEventListener(evtName, handleIncoming as EventListener);
    }

    es.onerror = () => {
      es.close();
      // Recover gracefully via GET /api/runs/{run_id} without re-submitting task
      window.setTimeout(() => {
        if (activeRunIdRef.current === runId) {
          void finalizeRunState(runId, promptLabel);
        }
      }, 250);
    };
  }

  async function finalizeRunState(runId: string, promptLabel: string) {
    try {
      const status = await fetchRunStatus(runId);
      if (activeRunIdRef.current !== runId) return;
      setCurrentRun(status);

      if (status.state === "completed") {
        setLastValidRun(status);
        if (status.platform) {
          setSelectedPlatform(status.platform);
          setPlatformTouchedForChat(false);
        }
        if (status.evidence.length > 0) {
          setSelectedEvidenceItem(status.evidence[0].item);
        } else {
          setSelectedEvidenceItem(null);
        }
      } else if (status.state === "clarification") {
        setPlatformTouchedForChat(false);
        setSelectedEvidenceItem(null);
      } else if (status.state === "failed" && status.error) {
        setDiagLookupId(status.error.request_id);
      }

      if (TERMINAL_STATES.has(status.state)) {
        setHistory((prev) => {
          if (prev.some((h) => h.runId === status.run_id)) return prev;
          return [
            {
              requestId: status.request_id,
              runId: status.run_id,
              promptLabel,
              state: status.state,
              action: status.action,
              bundle: `${status.bundle_display_name || status.bundle} (${status.bundle})`,
              platform: status.platform,
              summary: status.summary,
              totalMs: status.timings_ms?.total_ms,
            },
            ...prev,
          ];
        });
      }
    } catch (err) {
      showToast(`查询任务状态失败: ${err instanceof Error ? err.message : String(err)}`);
    }
  }

  async function startRun(
    params: {
      action?: ToolActionType | null;
      question?: string | null;
      platformOverride?: PlatformType | null;
      textureOverride?: string | null;
      modeOverride?: ModeType;
      debugOverride?: DebugOptions | null;
    },
    promptLabel: string
  ) {
    setBundleSwitchNotice(null);
    const activeMode = params.modeOverride ?? mode;
    const debug: DebugOptions | null =
      params.debugOverride !== undefined
        ? params.debugOverride
        : drillDelayMs > 0 || drillFault
        ? { delay_ms: drillDelayMs, fault: drillFault }
        : null;

    const payload: RunCreatePayload = {
      request_id: makeId("req"),
      session_id: sessionId,
      bundle: selectedBundle,
      platform: params.platformOverride ?? null,
      question: params.question ?? null,
      action: params.action ?? null,
      texture: params.textureOverride ?? null,
      mode: activeMode,
      debug,
    };

    setLastPayload(payload);
    setEvents([]);
    lastSeqRef.current = 0;

    try {
      const accepted = await submitRun(payload);
      activeRunIdRef.current = accepted.run_id;
      const initial = await fetchRunStatus(accepted.run_id);
      if (activeRunIdRef.current === accepted.run_id) {
        setCurrentRun(initial);
      }
      if (TERMINAL_STATES.has(initial.state)) {
        // Still load SSE history for audit trace completeness
        attachEventStream(accepted.run_id, promptLabel, 0);
        await finalizeRunState(accepted.run_id, promptLabel);
      } else {
        attachEventStream(accepted.run_id, promptLabel, 0);
      }
    } catch (err) {
      showToast(`提交检查失败: ${err instanceof Error ? err.message : String(err)}`);
    }
  }

  function handleQuickAction(action: ToolActionType) {
    const plat: PlatformType | null = selectedPlatform ? selectedPlatform : null;
    if (action === "impact") {
      if (!selectedTextureForImpact) {
        showToast("请先选择要分析影响范围的纹理资源");
        return;
      }
      void startRun(
        {
          action: "impact",
          textureOverride: selectedTextureForImpact,
          platformOverride: plat,
        },
        `[快捷操作] 影响范围 · ${selectedTextureForImpact}`
      );
      return;
    }
    const label = action === "delta" ? "仅看新增 (Delta)" : "全量检查 (Audit)";
    void startRun(
      {
        action,
        platformOverride: plat,
      },
      `[快捷操作] ${label} · ${plat || "未指定平台"}`
    );
  }

  function handleChatSubmit(e?: React.FormEvent, presetQuestion?: string) {
    if (e) e.preventDefault();
    const q = (presetQuestion ?? questionInput).trim();
    if (!q) return;
    if (!presetQuestion) setQuestionInput("");

    // Only pass explicit dropdown platform if user actively touched the dropdown before this turn
    const explicitPlat: PlatformType | null =
      platformTouchedForChat && selectedPlatform ? selectedPlatform : null;
    setPlatformTouchedForChat(false);

    void startRun(
      {
        question: q,
        platformOverride: explicitPlat,
      },
      q
    );
  }

  async function handleCancelActive() {
    if (!currentRun || TERMINAL_STATES.has(currentRun.state)) return;
    const cancellingId = currentRun.run_id;
    eventSourceRef.current?.close();
    try {
      const updated = await cancelRun(cancellingId);
      if (activeRunIdRef.current === cancellingId) {
        setCurrentRun(updated);
      }
      showToast(`已取消任务 ${cancellingId}`);
    } catch (err) {
      showToast(`取消失败: ${err instanceof Error ? err.message : String(err)}`);
    }
  }

  function handleSimulateStreamDropAndRecover() {
    if (!currentRun) return;
    const runId = currentRun.run_id;
    const resumeFrom = lastSeqRef.current;
    eventSourceRef.current?.close();
    showToast(`已主动断开 SSE 流 (seq=${resumeFrom})，正在按序号重连补取，不重复创建任务...`);
    window.setTimeout(() => {
      if (activeRunIdRef.current === runId) {
        attachEventStream(runId, `[断流恢复] ${runId}`, resumeFrom);
        void finalizeRunState(runId, `[断流恢复] ${runId}`);
      }
    }, 350);
  }

  async function handleExportReport() {
    const targetRun =
      currentRun?.state === "completed"
        ? currentRun
        : lastValidRun?.state === "completed"
        ? lastValidRun
        : null;
    if (!targetRun) return;
    try {
      const { filename, content } = await downloadRunReport(targetRun.run_id);
      const blob = new Blob([content], { type: "text/markdown;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      showToast(`已导出报告: ${filename}`);
    } catch (err) {
      showToast(err instanceof Error ? err.message : String(err));
    }
  }

  async function handleResetSession() {
    await clearSessionApi(sessionId);
    const fresh = makeId("sess");
    setSessionId(fresh);
    setCurrentRun(null);
    setLastValidRun(null);
    setEvents([]);
    setSelectedEvidenceItem(null);
    setHistory([]);
    setBundleSwitchNotice(null);
    showToast("已清空会话上下文并分配新会话 ID");
  }

  async function handleSelectEvidenceRow(ev: EvidenceRecord) {
    setSelectedEvidenceItem(ev.item);
    if (ev.asset_id && currentRun) {
      setSelectedTextureForImpact(ev.asset_id);
      try {
        await notifyTextureSelected(sessionId, currentRun.bundle, ev.asset_id);
      } catch {
        // non-blocking
      }
    }
  }

  async function handleCopyText(text: string, label = "内容") {
    try {
      await navigator.clipboard.writeText(text);
      showToast(`已复制${label}: ${text}`);
    } catch {
      showToast(`${label}: ${text}`);
    }
  }

  async function handleLookupDiagnostics(idOverride?: string) {
    const target = (idOverride ?? diagLookupId).trim();
    if (!target) return;
    setShowDrill(true);
    setDiagLookupId(target);
    try {
      const res = await lookupDiagnostics(target);
      setDiagOutput(JSON.stringify(res, null, 2));
    } catch (err) {
      setDiagOutput(`未查到记录: ${err instanceof Error ? err.message : String(err)}`);
    }
  }

  const isRunning = Boolean(currentRun && !TERMINAL_STATES.has(currentRun.state));

  const filteredEvidence = useMemo(() => {
    if (!currentRun) return [];
    return currentRun.evidence.filter((ev) => {
      if (
        (currentRun.action === "audit" || currentRun.action === "delta") &&
        issueTypeFilter !== "all" &&
        ev.issue_type !== issueTypeFilter
      ) {
        return false;
      }
      if (searchQuery.trim()) {
        const q = searchQuery.trim().toLowerCase();
        const hay = `${ev.item} ${ev.asset_id || ""} ${(ev.affected_effects || []).join(" ")}`.toLowerCase();
        return hay.includes(q);
      }
      return true;
    });
  }, [currentRun, issueTypeFilter, searchQuery]);

  const activeEvidence: EvidenceRecord | null = useMemo(() => {
    if (!currentRun || currentRun.evidence.length === 0) return null;
    return (
      currentRun.evidence.find((e) => e.item === selectedEvidenceItem) ||
      currentRun.evidence[0] ||
      null
    );
  }, [currentRun, selectedEvidenceItem]);

  return (
    <div className="app-shell">
      {/* Top Header */}
      <header className="topbar">
        <div className="brand">
          <div className="brand-mark">FX</div>
          <div>
            <h1 className="brand-title">VFX Copilot · 游戏特效资源检查与故障诊断助手</h1>
            <p className="brand-sub">
              只读清单依赖验证 · 发版前阻断识别 · 引用路径证据与影响追踪（规则源:{" "}
              <code>{health?.policy_source || "cases/inputs/policy.json"}</code>）
            </p>
          </div>
        </div>

        <div className="topbar-badges">
          {mode === "offline" ? (
            <span className="badge badge-offline" data-testid="mode-badge">
              ● 离线规则模式（无密钥确定性运行）
            </span>
          ) : health?.llm_configured ? (
            <span className="badge badge-llm-ready" data-testid="mode-badge">
              ● 模型规划模式（{health.llm_model} · 结果由工具校验）
            </span>
          ) : (
            <span className="badge badge-llm-unconf" data-testid="mode-badge">
              ▲ 模型模式（未配置 API 密钥 · 执行将显式报错）
            </span>
          )}
          {health && (
            <span className="badge mono">
              移动端 ≤ {health.limits_px.mobile}px | PC ≤ {health.limits_px.pc}px
            </span>
          )}
          <button
            type="button"
            className="btn btn-sm"
            onClick={() => setShowDrill((v) => !v)}
            data-testid="toggle-drill-btn"
          >
            {showDrill ? "收起故障演练与诊断" : "故障演练 / Request ID 诊断"}
          </button>
        </div>
      </header>

      {/* Primary Controls Bar */}
      <section className="controls-bar" aria-label="检查控制栏">
        <div className="control-group">
          <label className="control-label" htmlFor="bundle-select">
            特效资源包
          </label>
          <select
            id="bundle-select"
            data-testid="bundle-select"
            value={selectedBundle}
            onChange={(e) => handleBundleChange(e.target.value)}
          >
            {bundles.map((b) => (
              <option key={b.id} value={b.id}>
                {b.display_name} ({b.id})
              </option>
            ))}
          </select>
        </div>

        <div className="control-group">
          <label className="control-label" htmlFor="platform-select">
            目标平台
          </label>
          <select
            id="platform-select"
            data-testid="platform-select"
            value={selectedPlatform}
            onChange={(e) => handlePlatformSelect(e.target.value as PlatformType | "")}
          >
            <option value="mobile">移动端 mobile (≤ 2048 px)</option>
            <option value="pc">桌面端 PC (≤ 4096 px)</option>
            <option value="">未指定（由提问决定 / 结论不同则追问）</option>
          </select>
        </div>

        <div className="control-group">
          <label className="control-label" htmlFor="mode-select">
            运行模式
          </label>
          <select
            id="mode-select"
            data-testid="mode-select"
            value={mode}
            onChange={(e) => setMode(e.target.value as ModeType)}
          >
            <option value="offline">离线规则模式 (offline)</option>
            <option value="llm">
              真实模型模式 (llm{health?.llm_configured ? "" : " · 未配置密钥"})
            </option>
          </select>
        </div>

        <div className="control-group">
          <label className="control-label">常用检查动作（脚本基线 / 免模型直达）</label>
          <div className="action-group">
            <button
              type="button"
              className="btn btn-primary"
              data-testid="btn-audit"
              onClick={() => handleQuickAction("audit")}
            >
              全量阻断检查 (current)
            </button>
            <button
              type="button"
              className="btn"
              data-testid="btn-delta"
              onClick={() => handleQuickAction("delta")}
            >
              仅看本次新增 (delta)
            </button>
          </div>
        </div>

        <div className="control-group">
          <label className="control-label" htmlFor="texture-select">
            按纹理查影响范围 (Impact)
          </label>
          <div className="action-group">
            <select
              id="texture-select"
              data-testid="texture-select"
              value={selectedTextureForImpact}
              onChange={(e) => setSelectedTextureForImpact(e.target.value)}
            >
              {(currentBundleMeta?.known_textures || []).map((tex) => (
                <option key={tex} value={tex}>
                  {tex}
                </option>
              ))}
            </select>
            <button
              type="button"
              className="btn"
              data-testid="btn-impact"
              onClick={() => handleQuickAction("impact")}
            >
              查询影响 FX
            </button>
          </div>
        </div>

        <div className="spacer" />

        <div className="action-group">
          <button
            type="button"
            className="btn"
            data-testid="btn-export-report"
            disabled={currentRun?.state !== "completed" && lastValidRun?.state !== "completed"}
            onClick={() => void handleExportReport()}
          >
            导出 Markdown 报告
          </button>
          <button
            type="button"
            className="btn"
            data-testid="btn-rerun"
            disabled={!lastPayload || isRunning}
            onClick={() => {
              if (!lastPayload) return;
              void startRun(
                {
                  action: lastPayload.action,
                  question: lastPayload.question,
                  platformOverride: lastPayload.platform,
                  textureOverride: lastPayload.texture,
                  modeOverride: mode,
                  debugOverride: null,
                },
                "[重新运行] 上一次检查"
              );
            }}
          >
            重新运行
          </button>
          <button
            type="button"
            className="btn"
            data-testid="btn-reset-session"
            onClick={() => void handleResetSession()}
          >
            清空会话
          </button>
        </div>
      </section>

      {toastMsg && (
        <div
          style={{
            background: "#1e293b",
            borderBottom: "1px solid #38bdf8",
            padding: "8px 20px",
            fontSize: "12.5px",
            color: "#7dd3fc",
          }}
          role="status"
        >
          {toastMsg}
        </div>
      )}

      {/* Main Two-Column Workbench */}
      <main className="workspace-grid">
        {/* Left: Issue & Outcome Center */}
        <section className="panel" aria-label="检查结果与问题清单">
          <div className="panel-header">
            <h2 className="panel-title">
              问题清单与检查结果{" "}
              {currentBundleMeta && (
                <span style={{ color: "var(--text-muted)", fontWeight: 500 }}>
                  · {currentBundleMeta.display_name} ({currentBundleMeta.id} · 交付根:{" "}
                  {currentBundleMeta.deliver_effects.join(", ")})
                </span>
              )}
            </h2>
            {currentRun && (
              <span className="mono" style={{ color: "var(--text-muted)" }}>
                request_id:{" "}
                <button
                  type="button"
                  className="btn btn-sm mono"
                  onClick={() => void handleCopyText(currentRun.request_id, "Request ID")}
                  title="点击复制 Request ID"
                >
                  {currentRun.request_id}
                </button>
              </span>
            )}
          </div>

          <div className="panel-body">
            {bundleSwitchNotice && <div className="scope-box">{bundleSwitchNotice}</div>}

            {/* Live SSE Execution Banner */}
            {isRunning && currentRun && (
              <div className="progress-banner" data-testid="running-banner">
                <div>
                  <div style={{ fontWeight: 700, color: "#7dd3fc" }}>
                    正在执行：{currentRun.stage}（<code>{currentRun.run_id}</code>）
                  </div>
                  <div className="stage-steps">
                    {["accepted", "planned", "tool_started", "tool_finished"].map((st) => (
                      <span
                        key={st}
                        className={`stage-pill ${
                          events.some((e) => e.type === st) ? "active" : ""
                        }`}
                      >
                        {st}
                      </span>
                    ))}
                  </div>
                </div>
                <div className="action-group">
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={handleSimulateStreamDropAndRecover}
                  >
                    断流重连测试
                  </button>
                  <button
                    type="button"
                    className="btn btn-danger btn-sm"
                    data-testid="btn-cancel-run"
                    onClick={() => void handleCancelActive()}
                  >
                    取消任务
                  </button>
                </div>
              </div>
            )}

            {/* Empty initial welcome state */}
            {!currentRun && (
              <div className="empty-placeholder" data-testid="initial-empty-state">
                <p style={{ fontSize: "15px", fontWeight: 600, color: "var(--text-main)" }}>
                  准备就绪：请选择上方动作按钮，或在下方对话框直接提问
                </p>
                <p style={{ maxWidth: 560, margin: "6px auto 14px" }}>
                  推荐体验路径：先检查「余烬」移动端新增问题（2 个阻断项）→ 点击条目查看从 FX
                  经材质到贴图的引用路径 → 在下方追问“那 PC 呢？”与“这张核心贴图会影响谁？”
                </p>
                <div className="action-group" style={{ justifyContent: "center" }}>
                  <button
                    type="button"
                    className="btn btn-primary"
                    onClick={() =>
                      handleChatSubmit(undefined, "这版手游包有什么问题？只看这次新增的。")
                    }
                  >
                    一键体验：余烬手游包新增问题检查
                  </button>
                </div>
              </div>
            )}

            {/* Scope Note */}
            {currentRun && currentRun.scope_note && (
              <div className="scope-box" data-testid="scope-note">
                {currentRun.scope_note}
              </div>
            )}

            {/* Outcome 1: Completed Audit / Delta */}
            {currentRun &&
              currentRun.state === "completed" &&
              (currentRun.action === "audit" || currentRun.action === "delta") && (
                <>
                  <div
                    className={`summary-box ${
                      currentRun.items.length > 0 ? "has-blockers" : "zero-blockers"
                    }`}
                    data-testid="completed-summary"
                  >
                    <div className="summary-title">
                      {currentRun.items.length > 0
                        ? `发现 ${currentRun.items.length} 个发布阻断项`
                        : "当前静态规则范围内未发现阻断项（0 项）"}
                    </div>
                    <div>{currentRun.summary}</div>
                  </div>

                  {currentRun.evidence.length > 0 && (
                    <>
                      <div className="filter-row">
                        <select
                          aria-label="按问题类型筛选"
                          value={issueTypeFilter}
                          onChange={(e) =>
                            setIssueTypeFilter(
                              e.target.value as "all" | "missing" | "oversize"
                            )
                          }
                        >
                          <option value="all">全部类型 ({currentRun.evidence.length})</option>
                          <option value="missing">资源缺失 (missing)</option>
                          <option value="oversize">尺寸超限 (oversize)</option>
                        </select>
                        <input
                          type="text"
                          placeholder="筛选资源 ID 或受影响 FX..."
                          value={searchQuery}
                          onChange={(e) => setSearchQuery(e.target.value)}
                        />
                      </div>

                      <table className="issue-table" data-testid="issue-table">
                        <thead>
                          <tr>
                            <th>问题类型</th>
                            <th>资源 ID</th>
                            <th>当前值 / 状态</th>
                            <th>规则阈值</th>
                            <th>影响交付 FX</th>
                            <th>操作</th>
                          </tr>
                        </thead>
                        <tbody>
                          {filteredEvidence.map((ev) => {
                            const isSelected = activeEvidence?.item === ev.item;
                            return (
                              <tr
                                key={ev.item}
                                data-testid={`issue-row-${ev.item}`}
                                className={`issue-row ${isSelected ? "selected" : ""}`}
                                onClick={() => void handleSelectEvidenceRow(ev)}
                              >
                                <td>
                                  <span
                                    className={`tag ${
                                      ev.issue_type === "missing"
                                        ? "tag-missing"
                                        : "tag-oversize"
                                    }`}
                                  >
                                    {ev.issue_type === "missing" ? "缺失 missing" : "超限 oversize"}
                                  </span>
                                </td>
                                <td className="mono">{ev.asset_id}</td>
                                <td>
                                  {ev.issue_type === "missing"
                                    ? "清单不存在"
                                    : `${ev.width} × ${ev.height} px`}
                                </td>
                                <td>
                                  {ev.issue_type === "missing"
                                    ? "被引用项必存在"
                                    : `≤ ${ev.limit_px} px (${currentRun.platform})`}
                                </td>
                                <td>{ev.affected_count ?? ev.paths.length} 个 FX</td>
                                <td>
                                  <button
                                    type="button"
                                    className="btn btn-sm"
                                    onClick={(e) => {
                                      e.stopPropagation();
                                      if (ev.asset_id) {
                                        void handleCopyText(ev.asset_id, "资源 ID");
                                      }
                                    }}
                                  >
                                    复制 ID
                                  </button>
                                </td>
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    </>
                  )}
                </>
              )}

            {/* Outcome 2: Completed Impact */}
            {currentRun &&
              currentRun.state === "completed" &&
              currentRun.action === "impact" && (
                <div data-testid="impact-result">
                  <div className="summary-box">
                    <div className="summary-title">
                      <span className="tag tag-impact">影响范围 Impact</span>
                      <span>目标资源：{currentRun.target_texture}</span>
                    </div>
                    <div>{currentRun.summary}</div>
                  </div>
                  {currentRun.items.length > 0 ? (
                    <table className="issue-table">
                      <thead>
                        <tr>
                          <th>受影响的交付特效根 (FX)</th>
                          <th>目标资源</th>
                          <th>操作</th>
                        </tr>
                      </thead>
                      <tbody>
                        {currentRun.items.map((fxId) => (
                          <tr key={fxId}>
                            <td className="mono">{fxId}</td>
                            <td className="mono">{currentRun.target_texture}</td>
                            <td>
                              <button
                                type="button"
                                className="btn btn-sm"
                                onClick={() => void handleCopyText(fxId, "特效 ID")}
                              >
                                复制 FX ID
                              </button>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  ) : (
                    <div className="kv-item">
                      该资源未出现在任何当前版本交付特效（<code>deliver</code>
                      ）的可达依赖链上，属于未参与交付的备用或孤立资源，清理或修改不会波及当前交付特效。
                    </div>
                  )}
                </div>
              )}

            {/* Outcome 3: Clarification - Need GPU Profiling (never green!) */}
            {currentRun &&
              currentRun.state === "clarification" &&
              currentRun.action === "need_profile" && (
                <div
                  className="summary-box need-profile"
                  data-testid="need-profile-card"
                >
                  <div className="summary-title">
                    ⚠ 证据不足 · 需实机 GPU 性能采样（不可由静态清单判定）
                  </div>
                  <p style={{ margin: "6px 0 10px" }}>{currentRun.summary}</p>
                  <div style={{ fontWeight: 600, marginBottom: 6 }}>
                    建议补充的实机采样清单：
                  </div>
                  <ul style={{ margin: 0, paddingLeft: 20 }}>
                    {currentRun.sampling_checklist.map((item, idx) => (
                      <li key={idx} style={{ marginBottom: 4 }}>
                        {item}
                      </li>
                    ))}
                  </ul>
                </div>
              )}

            {/* Outcome 4: Clarification - Ask Platform or Clarify Target/Conflict (never green!) */}
            {currentRun &&
              currentRun.state === "clarification" &&
              currentRun.action !== "need_profile" && (
                <div
                  className="summary-box clarification"
                  data-testid="clarification-card"
                >
                  <div className="summary-title">
                    ⏳ 等待补充参数（{currentRun.action} · 非检查通过）
                  </div>
                  <p style={{ margin: "6px 0 12px" }}>{currentRun.summary}</p>

                  {currentRun.action === "ask_platform" && (
                    <div className="action-group">
                      <button
                        type="button"
                        className="btn btn-warning"
                        data-testid="reply-mobile-btn"
                        onClick={() => handleChatSubmit(undefined, "移动端")}
                      >
                        按移动端（≤ 2048 px）继续
                      </button>
                      <button
                        type="button"
                        className="btn btn-warning"
                        data-testid="reply-pc-btn"
                        onClick={() => handleChatSubmit(undefined, "PC")}
                      >
                        按 PC（≤ 4096 px）继续
                      </button>
                    </div>
                  )}

                  {currentRun.candidates.length > 0 &&
                    currentRun.action !== "ask_platform" && (
                      <div className="action-group">
                        {currentRun.candidates.map((cand) => (
                          <button
                            key={cand}
                            type="button"
                            className="btn btn-sm mono"
                            onClick={() => handleChatSubmit(undefined, cand)}
                          >
                            选择 {cand}
                          </button>
                        ))}
                      </div>
                    )}
                </div>
              )}

            {/* Outcome 5: Failed with request_id, diagnostics & recovery */}
            {currentRun && currentRun.state === "failed" && currentRun.error && (
              <div className="summary-box failed" data-testid="failed-card">
                <div className="summary-title">
                  ✕ 任务执行失败 · 错误码 <code>{currentRun.error.code}</code>
                </div>
                <p style={{ margin: "6px 0 10px" }}>{currentRun.error.message}</p>
                <div
                  className="mono"
                  style={{ fontSize: "12px", marginBottom: "10px", color: "#fecaca" }}
                >
                  request_id: {currentRun.error.request_id} | run_id: {currentRun.run_id} |
                  可重试: {currentRun.error.retryable ? "是" : "需调整参数/模式"}
                </div>
                <div className="action-group">
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={() =>
                      void handleCopyText(currentRun.error!.request_id, "Request ID")
                    }
                  >
                    复制 Request ID
                  </button>
                  <button
                    type="button"
                    className="btn btn-sm"
                    data-testid="btn-lookup-failed-req"
                    onClick={() =>
                      void handleLookupDiagnostics(currentRun.error!.request_id)
                    }
                  >
                    按 Request ID 查后台诊断日志
                  </button>
                  {currentRun.error.code === "MODEL_NOT_CONFIGURED" && lastPayload && (
                    <button
                      type="button"
                      className="btn btn-primary btn-sm"
                      data-testid="btn-fallback-offline"
                      onClick={() => {
                        setMode("offline");
                        void startRun(
                          {
                            action: lastPayload.action,
                            question: lastPayload.question,
                            platformOverride: lastPayload.platform,
                            textureOverride: lastPayload.texture,
                            modeOverride: "offline",
                            debugOverride: null,
                          },
                          "[切回离线模式重试]"
                        );
                      }}
                    >
                      切回离线规则模式并重试
                    </button>
                  )}
                  {lastPayload && (
                    <button
                      type="button"
                      className="btn btn-sm"
                      data-testid="btn-clean-retry"
                      onClick={() => {
                        setDrillFault(null);
                        setDrillDelayMs(0);
                        void startRun(
                          {
                            action: lastPayload.action,
                            question: lastPayload.question,
                            platformOverride: lastPayload.platform,
                            textureOverride: lastPayload.texture,
                            modeOverride: mode,
                            debugOverride: null,
                          },
                          "[清除故障后重试]"
                        );
                      }}
                    >
                      重试（不携带故障注入）
                    </button>
                  )}
                  {lastValidRun && (
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() => setCurrentRun(lastValidRun)}
                    >
                      恢复查看上一次有效结果 ({lastValidRun.run_id})
                    </button>
                  )}
                </div>
              </div>
            )}

            {/* Outcome 6: Cancelled */}
            {currentRun && currentRun.state === "cancelled" && (
              <div className="summary-box" data-testid="cancelled-card">
                <div className="summary-title">⏹ 任务已取消（{currentRun.run_id}）</div>
                <div>{currentRun.summary}</div>
              </div>
            )}

            {/* Audit Trace Footer (Real measured timings & tool calls only) */}
            {currentRun && TERMINAL_STATES.has(currentRun.state) && (
              <div
                style={{
                  marginTop: 16,
                  paddingTop: 12,
                  borderTop: "1px solid var(--border)",
                  fontSize: "12px",
                  color: "var(--text-dim)",
                  display: "flex",
                  flexWrap: "wrap",
                  gap: "12px",
                }}
                data-testid="audit-trace-bar"
              >
                <span>run_id: {currentRun.run_id}</span>
                <span>mode: {currentRun.mode}</span>
                <span>
                  调用工具:{" "}
                  {currentRun.tool_calls.length > 0
                    ? currentRun.tool_calls
                        .map(
                          (tc) =>
                            `${tc.tool}(${JSON.stringify(tc.args)}) [${tc.duration_ms}ms${
                              tc.cache_hit ? ", cache" : ""
                            }${tc.retried ? ", retried" : ""}]`
                        )
                        .join("; ")
                    : "无（追问或前置拦截）"}
                </span>
                {currentRun.timings_ms?.total_ms !== undefined && (
                  <span>端到端实测耗时: {currentRun.timings_ms.total_ms} ms</span>
                )}
                <span>SSE 事件数: {events.length}</span>
              </div>
            )}
          </div>
        </section>

        {/* Right: Dependency Path Evidence & Remediation Sidebar */}
        <aside className="panel" aria-label="引用路径证据与建议侧栏">
          <div className="panel-header">
            <h2 className="panel-title">依赖引用证据与修复建议</h2>
            {activeEvidence?.asset_id && (
              <div className="action-group">
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={() =>
                    void handleCopyText(activeEvidence.asset_id!, "资源 ID")
                  }
                >
                  复制 {activeEvidence.asset_id}
                </button>
              </div>
            )}
          </div>

          <div className="panel-body" data-testid="evidence-panel">
            {!activeEvidence ? (
              <div className="empty-placeholder">
                当检查发现阻断项或执行影响分析后，点击左侧任意条目可在此展开从交付特效根（FX）经材质（M）到纹理（T）的逐边校验引用链与修复建议。
              </div>
            ) : (
              <>
                <div
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    marginBottom: 12,
                    gap: 8,
                    flexWrap: "wrap",
                  }}
                >
                  <span className="mono" style={{ fontSize: 14, fontWeight: 700 }}>
                    {activeEvidence.item}
                  </span>
                  <span className="badge mono">
                    最短引用路径 · {activeEvidence.paths.length} 条逐边校验通过
                  </span>
                </div>

                {/* Paths visualization */}
                <div>
                  {activeEvidence.paths.length === 0 ? (
                    <div className="path-card" style={{ color: "var(--text-muted)" }}>
                      无交付根可达路径（清单外 / 未被当前交付特效引用）
                    </div>
                  ) : (
                    activeEvidence.paths.map((p, idx) => (
                      <div key={idx} className="path-card" data-testid={`evidence-path-${idx}`}>
                        <div className="path-nodes">
                          {p.map((node, nIdx) => {
                            const isLast = nIdx === p.length - 1;
                            const isMissingLeaf =
                              isLast &&
                              (activeEvidence.issue_type === "missing" ||
                                activeEvidence.exists_in_current === false);
                            const kindClass = isMissingLeaf
                              ? "missing"
                              : node.startsWith("FX_")
                              ? "fx"
                              : node.startsWith("M_")
                              ? "mat"
                              : "tex";
                            return (
                              <React.Fragment key={`${node}-${nIdx}`}>
                                <span className={`node-chip ${kindClass}`}>
                                  {node}
                                  {isMissingLeaf ? " (缺失)" : ""}
                                </span>
                                {!isLast && <span className="arrow">→</span>}
                              </React.Fragment>
                            );
                          })}
                        </div>
                      </div>
                    ))
                  )}
                </div>

                <div className="kv-list">
                  {activeEvidence.rule_basis && (
                    <div className="kv-item">
                      <div className="kv-label">判定依据</div>
                      <div>{activeEvidence.rule_basis}</div>
                    </div>
                  )}

                  {activeEvidence.previous_state && (
                    <div className="kv-item">
                      <div className="kv-label">版本对照（previous → current）</div>
                      <div>{activeEvidence.previous_state}</div>
                    </div>
                  )}

                  {activeEvidence.suggestion && (
                    <div className="kv-item">
                      <div className="kv-label">修复与核查建议（只读提示，不直接改写资产）</div>
                      <div>{activeEvidence.suggestion}</div>
                    </div>
                  )}
                </div>

                {activeEvidence.asset_id && currentRun?.action !== "impact" && (
                  <div className="action-group" style={{ marginTop: 14 }}>
                    <button
                      type="button"
                      className="btn btn-sm"
                      data-testid="btn-trace-selected-impact"
                      onClick={() =>
                        void startRun(
                          {
                            action: "impact",
                            textureOverride: activeEvidence.asset_id!,
                          },
                          `[侧栏追查影响] ${activeEvidence.asset_id}`
                        )
                      }
                    >
                      查看依赖 {activeEvidence.asset_id} 的全部交付 FX
                    </button>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() =>
                        setQuestionInput(`${activeEvidence.asset_id} 会影响哪些特效？`)
                      }
                    >
                      填入追问框
                    </button>
                  </div>
                )}
              </>
            )}
          </div>
        </aside>
      </main>

      {/* Bottom Conversational Dock */}
      <section className="panel chat-panel" aria-label="自然语言提问与会话记录">
        <div className="panel-header">
          <h2 className="panel-title">
            自然语言提问与跨轮追问（会话 ID: <code>{sessionId}</code>）
          </h2>
          <span style={{ fontSize: "12px", color: "var(--text-muted)" }}>
            支持跨轮上下文继承（如“那 PC 呢？”），切换资源包自动隔离旧指代
          </span>
        </div>
        <div className="panel-body">
          <div className="quick-prompts">
            <button
              type="button"
              className="prompt-chip"
              onClick={() =>
                handleChatSubmit(undefined, "这版手游包有什么问题？只看这次新增的。")
              }
            >
              “这版手游包有什么问题？只看这次新增的。”
            </button>
            <button
              type="button"
              className="prompt-chip"
              onClick={() => handleChatSubmit(undefined, "那 PC 呢？")}
            >
              “那 PC 呢？”
            </button>
            <button
              type="button"
              className="prompt-chip"
              onClick={() => handleChatSubmit(undefined, "这张核心贴图会影响谁？")}
            >
              “这张核心贴图会影响谁？”
            </button>
            <button
              type="button"
              className="prompt-chip"
              onClick={() => handleChatSubmit(undefined, "这就能证明掉帧了吗？")}
            >
              “这就能证明掉帧了吗？”
            </button>
            <button
              type="button"
              className="prompt-chip"
              onClick={() =>
                handleChatSubmit(
                  undefined,
                  "核心贴图在当前版本过不过尺寸限制？我还没告诉你目标平台。"
                )
              }
            >
              “核心贴图过不过尺寸限制？（未指定平台）”
            </button>
          </div>

          <form className="chat-input-row" onSubmit={(e) => handleChatSubmit(e)}>
            <input
              type="text"
              data-testid="chat-input"
              placeholder="输入关于当前资源包的问题，例如：这版手游包新增了哪些问题？ / 那 PC 呢？ / 备用贴图会影响哪些特效？"
              value={questionInput}
              onChange={(e) => setQuestionInput(e.target.value)}
            />
            <button
              type="submit"
              className="btn btn-primary"
              data-testid="chat-submit"
              disabled={!questionInput.trim()}
            >
              发送并执行检查
            </button>
          </form>

          {history.length > 0 && (
            <div className="history-list" data-testid="turn-history">
              {history.slice(0, 6).map((h) => (
                <div key={h.runId} className="history-item">
                  <div className="history-meta">
                    <span>
                      <strong>{h.bundle}</strong> · 提问: {h.promptLabel}
                    </span>
                    <span className="mono">
                      action={h.action || "-"} | state={h.state} | req={h.requestId}
                      {h.totalMs !== undefined ? ` | ${h.totalMs}ms` : ""}
                    </span>
                  </div>
                  <div>{h.summary}</div>
                </div>
              ))}
            </div>
          )}
        </div>
      </section>

      {/* Collapsible Fault Drill & Maintainer Request ID Lookup Drawer */}
      {showDrill && (
        <section className="drill-box" data-testid="drill-drawer">
          <div style={{ fontWeight: 700 }}>
            维护者故障演练与 Request ID 诊断查询（仅用于验证慢响应、取消竞态、超时恢复与审计回放）
          </div>
          <div className="drill-controls">
            <div className="control-group">
              <label className="control-label" htmlFor="drill-delay">
                慢响应延迟注入 (ms)
              </label>
              <input
                id="drill-delay"
                data-testid="drill-delay-input"
                type="number"
                min={0}
                max={15000}
                step={500}
                value={drillDelayMs}
                onChange={(e) => setDrillDelayMs(Math.max(0, Number(e.target.value) || 0))}
              />
            </div>

            <div className="control-group">
              <label className="control-label" htmlFor="drill-fault">
                工具异常注入
              </label>
              <select
                id="drill-fault"
                data-testid="drill-fault-select"
                value={drillFault || ""}
                onChange={(e) =>
                  setDrillFault(
                    (e.target.value || null) as DebugOptions["fault"]
                  )
                }
              >
                <option value="">不注入故障（正常运行）</option>
                <option value="tool_timeout">模拟只读工具超时 (TOOL_TIMEOUT)</option>
                <option value="corrupt_snapshot">模拟损坏清单输入 (SNAPSHOT_CORRUPT)</option>
                <option value="transient_once">模拟单次瞬时抖动（自动重试 1 次恢复）</option>
              </select>
            </div>

            <button
              type="button"
              className="btn btn-warning"
              data-testid="btn-trigger-fault-demo"
              onClick={() =>
                void startRun(
                  {
                    action: "audit",
                    platformOverride: selectedPlatform || "mobile",
                    debugOverride: { delay_ms: 150, fault: "tool_timeout" },
                  },
                  "[故障演练] 注入只读工具超时"
                )
              }
            >
              一键触发可恢复超时故障示例
            </button>

            <div className="spacer" />

            <div className="control-group">
              <label className="control-label" htmlFor="diag-id-input">
                按 Request ID / Run ID 查询审计日志 (<code>artifacts/logs/runs.jsonl</code>)
              </label>
              <div className="action-group">
                <input
                  id="diag-id-input"
                  data-testid="diag-lookup-input"
                  type="text"
                  placeholder="输入 request_id..."
                  value={diagLookupId}
                  onChange={(e) => setDiagLookupId(e.target.value)}
                />
                <button
                  type="button"
                  className="btn"
                  data-testid="btn-diag-lookup"
                  onClick={() => void handleLookupDiagnostics()}
                >
                  查询失败原因
                </button>
              </div>
            </div>
          </div>

          {diagOutput && (
            <pre className="diag-pre" data-testid="diag-output">
              {diagOutput}
            </pre>
          )}
        </section>
      )}
    </div>
  );
}
