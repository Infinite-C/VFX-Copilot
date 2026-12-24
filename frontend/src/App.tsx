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
        setToastMsg(`后端连接失败: ${err instanceof Error ? err.message : String(err)}`);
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
    }, 3000);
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
      `已切换至 ${meta?.display_name || newBundleId} (${newBundleId})，旧包选中项与上下文已重置。`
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
              bundle: `${status.bundle_display_name || status.bundle}`,
              platform: status.platform,
              summary: status.summary,
              totalMs: status.timings_ms?.total_ms,
            },
            ...prev,
          ];
        });
      }
    } catch (err) {
      showToast(`状态读取失败: ${err instanceof Error ? err.message : String(err)}`);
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
        attachEventStream(accepted.run_id, promptLabel, 0);
        await finalizeRunState(accepted.run_id, promptLabel);
      } else {
        attachEventStream(accepted.run_id, promptLabel, 0);
      }
    } catch (err) {
      showToast(`请求失败: ${err instanceof Error ? err.message : String(err)}`);
    }
  }

  function handleQuickAction(action: ToolActionType) {
    const plat: PlatformType | null = selectedPlatform ? selectedPlatform : null;
    if (action === "impact") {
      if (!selectedTextureForImpact) {
        showToast("请先选择目标纹理");
        return;
      }
      void startRun(
        {
          action: "impact",
          textureOverride: selectedTextureForImpact,
          platformOverride: plat,
        },
        `impact(${selectedTextureForImpact})`
      );
      return;
    }
    void startRun(
      {
        action,
        platformOverride: plat,
      },
      `${action}(${plat || "auto"})`
    );
  }

  function handleChatSubmit(e?: React.FormEvent, presetQuestion?: string) {
    if (e) e.preventDefault();
    const q = (presetQuestion ?? questionInput).trim();
    if (!q) return;
    if (!presetQuestion) setQuestionInput("");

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
      showToast(`已取消 ${cancellingId}`);
    } catch (err) {
      showToast(`取消失败: ${err instanceof Error ? err.message : String(err)}`);
    }
  }

  function handleSimulateStreamDropAndRecover() {
    if (!currentRun) return;
    const runId = currentRun.run_id;
    const resumeFrom = lastSeqRef.current;
    eventSourceRef.current?.close();
    showToast(`SSE 已断开 (seq=${resumeFrom})，按序号重连中...`);
    window.setTimeout(() => {
      if (activeRunIdRef.current === runId) {
        attachEventStream(runId, `reconnect:${runId}`, resumeFrom);
        void finalizeRunState(runId, `reconnect:${runId}`);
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
      showToast(`已导出 ${filename}`);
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
    showToast("会话已重置");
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

  async function handleCopyText(text: string, label = "ID") {
    try {
      await navigator.clipboard.writeText(text);
      showToast(`已复制 ${label}: ${text}`);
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
      setDiagOutput(`未找到记录: ${err instanceof Error ? err.message : String(err)}`);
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

  const missingCount = useMemo(
    () => (currentRun?.evidence || []).filter((e) => e.issue_type === "missing").length,
    [currentRun]
  );
  const oversizeCount = useMemo(
    () => (currentRun?.evidence || []).filter((e) => e.issue_type === "oversize").length,
    [currentRun]
  );

  return (
    <div className="workbench">
      {/* Compact Desktop Title Strip */}
      <header className="titlestrip">
        <div className="titlestrip-left">
          <span className="app-name">VFX Asset Audit</span>
          <span className="divider-v" />
          <span className="meta-inline mono">
            {health
              ? `policy: ${health.policy_source} (${health.policy_digest}) | mobile<=${health.limits_px.mobile}px pc<=${health.limits_px.pc}px`
              : "loading policy..."}
          </span>
        </div>

        <div className="titlestrip-right">
          {mode === "offline" ? (
            <span className="status-indicator" data-testid="mode-badge">
              <span className="dot dot-ok" />
              OFFLINE / 离线规则
            </span>
          ) : health?.llm_configured ? (
            <span className="status-indicator" data-testid="mode-badge">
              <span className="dot dot-info" />
              LLM / {health.llm_model}
            </span>
          ) : (
            <span className="status-indicator" data-testid="mode-badge">
              <span className="dot dot-warn" />
              LLM / 未配置密钥
            </span>
          )}
          <span className="meta-inline mono">session: {sessionId}</span>
        </div>
      </header>

      {/* Instrument Toolbar */}
      <section className="toolbar" aria-label="工具栏">
        <div className="field-inline">
          <label className="field-label" htmlFor="bundle-select">
            资源包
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

        <div className="field-inline">
          <label className="field-label" htmlFor="platform-select">
            平台
          </label>
          <select
            id="platform-select"
            data-testid="platform-select"
            value={selectedPlatform}
            onChange={(e) => handlePlatformSelect(e.target.value as PlatformType | "")}
          >
            <option value="mobile">移动端 (2048px)</option>
            <option value="pc">PC (4096px)</option>
            <option value="">未指定</option>
          </select>
        </div>

        <span className="divider-v" />

        <div className="toolbar-group">
          <button
            type="button"
            className="btn btn-primary"
            data-testid="btn-audit"
            onClick={() => handleQuickAction("audit")}
          >
            检查当前版
          </button>
          <button
            type="button"
            className="btn"
            data-testid="btn-delta"
            onClick={() => handleQuickAction("delta")}
          >
            仅看新增
          </button>
        </div>

        <span className="divider-v" />

        <div className="field-inline">
          <label className="field-label" htmlFor="texture-select">
            纹理影响
          </label>
          <select
            id="texture-select"
            data-testid="texture-select"
            className="mono"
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
            查引用 FX
          </button>
        </div>

        <div className="spacer" />

        <div className="field-inline">
          <label className="field-label" htmlFor="mode-select">
            模式
          </label>
          <select
            id="mode-select"
            data-testid="mode-select"
            value={mode}
            onChange={(e) => setMode(e.target.value as ModeType)}
          >
            <option value="offline">离线规则</option>
            <option value="llm">
              模型规划{health?.llm_configured ? ` (${health.llm_model})` : " (未配置)"}
            </option>
          </select>
        </div>

        <div className="toolbar-group">
          <button
            type="button"
            className="btn"
            data-testid="btn-export-report"
            disabled={currentRun?.state !== "completed" && lastValidRun?.state !== "completed"}
            onClick={() => void handleExportReport()}
          >
            导出报告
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
                "rerun"
              );
            }}
          >
            重跑
          </button>
          <button
            type="button"
            className="btn"
            data-testid="btn-reset-session"
            onClick={() => void handleResetSession()}
          >
            重置会话
          </button>
          <button
            type="button"
            className="btn"
            data-testid="toggle-drill-btn"
            onClick={() => setShowDrill((v) => !v)}
          >
            {showDrill ? "隐藏诊断" : "诊断"}
          </button>
        </div>
      </section>

      {toastMsg && (
        <div className="notice-strip" role="status">
          <span>{toastMsg}</span>
        </div>
      )}

      {/* Main Split Dock: Left Grid + Right Inspector */}
      <main className="main-split">
        {/* Left Pane: Results Table */}
        <section className="pane-left" aria-label="检查结果列表">
          <div className="pane-bar">
            <span className="pane-heading">
              检查结果{" "}
              {currentBundleMeta &&
                `/ ${currentBundleMeta.display_name} (${currentBundleMeta.id})`}
            </span>
            {currentRun && (
              <span className="mono" style={{ color: "var(--text-muted)" }}>
                req:{" "}
                <button
                  type="button"
                  className="btn btn-quiet btn-xs mono"
                  onClick={() => void handleCopyText(currentRun.request_id, "request_id")}
                  title="复制 request_id"
                >
                  {currentRun.request_id}
                </button>
              </span>
            )}
          </div>

          {currentBundleMeta && (
            <div className="scope-line">
              <span>
                交付根 ({currentBundleMeta.deliver_effects.length}):{" "}
                <code>{currentBundleMeta.deliver_effects.join(", ")}</code>
              </span>
              {currentRun?.scope_note && (
                <span data-testid="scope-note">{currentRun.scope_note}</span>
              )}
            </div>
          )}

          {bundleSwitchNotice && (
            <div className="scope-line" style={{ color: "#c9b38c" }}>
              <span>{bundleSwitchNotice}</span>
            </div>
          )}

          {/* Running progress strip */}
          {isRunning && currentRun && (
            <div className="run-strip" data-testid="running-banner">
              <div>
                <span>{currentRun.stage}</span>
                <code style={{ marginLeft: 8, color: "var(--text-muted)" }}>
                  {currentRun.run_id}
                </code>
                <span className="step-list">
                  {["accepted", "planned", "tool_started", "tool_finished"].map((st) => (
                    <span
                      key={st}
                      className={`step-item ${
                        events.some((e) => e.type === st) ? "done" : ""
                      }`}
                    >
                      [{st}]
                    </span>
                  ))}
                </span>
              </div>
              <div className="toolbar-group">
                <button
                  type="button"
                  className="btn btn-xs"
                  onClick={handleSimulateStreamDropAndRecover}
                >
                  断流重连
                </button>
                <button
                  type="button"
                  className="btn btn-danger btn-xs"
                  data-testid="btn-cancel-run"
                  onClick={() => void handleCancelActive()}
                >
                  取消
                </button>
              </div>
            </div>
          )}

          {/* Quiet empty state */}
          {!currentRun && (
            <div className="quiet-empty" data-testid="initial-empty-state">
              暂无检查结果。点击上方「检查当前版 / 仅看新增 / 查引用 FX」，或在底部命令栏输入问题开始。
            </div>
          )}

          {/* Completed Audit / Delta */}
          {currentRun &&
            currentRun.state === "completed" &&
            (currentRun.action === "audit" || currentRun.action === "delta") && (
              <>
                <div
                  className={`callout ${
                    currentRun.items.length > 0 ? "callout-err" : "callout-ok"
                  }`}
                  data-testid="completed-summary"
                >
                  <div className="callout-header">
                    <span>
                      {currentRun.items.length > 0
                        ? `阻断项: ${currentRun.items.length}`
                        : "阻断项: 0（当前静态规则范围内无阻断）"}
                    </span>
                    <span className="mono" style={{ color: "var(--text-secondary)", fontWeight: 400 }}>
                      {currentRun.action} / {currentRun.platform}
                    </span>
                  </div>
                  <div style={{ color: "var(--text-secondary)" }}>{currentRun.summary}</div>
                </div>

                {currentRun.evidence.length > 0 && (
                  <>
                    <div className="grid-toolbar">
                      <div className="seg-tabs" role="tablist">
                        <button
                          type="button"
                          className={`seg-tab ${issueTypeFilter === "all" ? "active" : ""}`}
                          onClick={() => setIssueTypeFilter("all")}
                        >
                          全部 ({currentRun.evidence.length})
                        </button>
                        <button
                          type="button"
                          className={`seg-tab ${issueTypeFilter === "missing" ? "active" : ""}`}
                          onClick={() => setIssueTypeFilter("missing")}
                        >
                          缺失 ({missingCount})
                        </button>
                        <button
                          type="button"
                          className={`seg-tab ${issueTypeFilter === "oversize" ? "active" : ""}`}
                          onClick={() => setIssueTypeFilter("oversize")}
                        >
                          超限 ({oversizeCount})
                        </button>
                      </div>
                      <input
                        type="text"
                        placeholder="按资源 ID 或 FX 过滤..."
                        value={searchQuery}
                        onChange={(e) => setSearchQuery(e.target.value)}
                        style={{ width: 200 }}
                      />
                    </div>

                    <table className="data-grid" data-testid="issue-table">
                      <thead>
                        <tr>
                          <th style={{ width: 96 }}>类型</th>
                          <th>资源 ID</th>
                          <th>当前值</th>
                          <th>平台上限</th>
                          <th style={{ width: 90 }}>波及 FX</th>
                          <th style={{ width: 68 }}>操作</th>
                        </tr>
                      </thead>
                      <tbody>
                        {filteredEvidence.map((ev) => {
                          const isSelected = activeEvidence?.item === ev.item;
                          return (
                            <tr
                              key={ev.item}
                              data-testid={`issue-row-${ev.item}`}
                              className={`selectable ${isSelected ? "selected" : ""}`}
                              onClick={() => void handleSelectEvidenceRow(ev)}
                            >
                              <td>
                                <span
                                  className={`sev-code ${
                                    ev.issue_type === "missing"
                                      ? "sev-missing"
                                      : "sev-oversize"
                                  }`}
                                >
                                  {ev.issue_type === "missing" ? "MISSING" : "OVERSIZE"}
                                </span>
                              </td>
                              <td className="mono">{ev.asset_id}</td>
                              <td className="mono">
                                {ev.issue_type === "missing"
                                  ? "不在清单中"
                                  : `${ev.width} x ${ev.height}`}
                              </td>
                              <td className="mono">
                                {ev.issue_type === "missing"
                                  ? "必须存在"
                                  : `<= ${ev.limit_px}`}
                              </td>
                              <td className="mono">{ev.affected_count ?? ev.paths.length}</td>
                              <td>
                                <button
                                  type="button"
                                  className="btn btn-xs"
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    if (ev.asset_id) {
                                      void handleCopyText(ev.asset_id, "资源 ID");
                                    }
                                  }}
                                >
                                  复制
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

          {/* Completed Impact */}
          {currentRun &&
            currentRun.state === "completed" &&
            currentRun.action === "impact" && (
              <div data-testid="impact-result">
                <div className="callout callout-diag">
                  <div className="callout-header">
                    <span>
                      依赖查询: <code>{currentRun.target_texture}</code>
                    </span>
                    <span className="sev-code sev-impact">IMPACT</span>
                  </div>
                  <div style={{ color: "var(--text-secondary)" }}>{currentRun.summary}</div>
                </div>

                {currentRun.items.length > 0 ? (
                  <table className="data-grid">
                    <thead>
                      <tr>
                        <th>受影响的交付特效 (FX)</th>
                        <th>被引用资源</th>
                        <th style={{ width: 68 }}>操作</th>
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
                              className="btn btn-xs"
                              onClick={() => void handleCopyText(fxId, "FX ID")}
                            >
                              复制
                            </button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                ) : (
                  <div className="quiet-empty">
                    0 个交付特效引用该资源（未进入当前版本 deliver 引用链）。
                  </div>
                )}
              </div>
            )}

          {/* Clarification: Need Runtime GPU Profile (non-green) */}
          {currentRun &&
            currentRun.state === "clarification" &&
            currentRun.action === "need_profile" && (
              <div className="callout callout-diag" data-testid="need-profile-card">
                <div className="callout-header">
                  <span>缺少实机采样依据（静态清单无法判定 GPU 帧耗时）</span>
                  <span className="sev-code sev-impact">NEED_PROFILE</span>
                </div>
                <p style={{ margin: "4px 0 8px", color: "var(--text-secondary)" }}>
                  {currentRun.summary}
                </p>
                <div style={{ color: "var(--text-secondary)", marginBottom: 4 }}>
                  需补充的采样项：
                </div>
                <ul style={{ margin: 0, paddingLeft: 18, color: "var(--text-primary)" }}>
                  {currentRun.sampling_checklist.map((item, idx) => (
                    <li key={idx} style={{ marginBottom: 3 }}>
                      {item}
                    </li>
                  ))}
                </ul>
              </div>
            )}

          {/* Clarification: Ask Platform / Target / Conflict (non-green) */}
          {currentRun &&
            currentRun.state === "clarification" &&
            currentRun.action !== "need_profile" && (
              <div className="callout callout-warn" data-testid="clarification-card">
                <div className="callout-header">
                  <span>待补充参数 ({currentRun.action})</span>
                  <span className="sev-code sev-oversize">WAIT_INPUT</span>
                </div>
                <p style={{ margin: "4px 0 10px", color: "var(--text-secondary)" }}>
                  {currentRun.summary}
                </p>

                {currentRun.action === "ask_platform" && (
                  <div className="toolbar-group">
                    <button
                      type="button"
                      className="btn btn-warn"
                      data-testid="reply-mobile-btn"
                      onClick={() => handleChatSubmit(undefined, "移动端")}
                    >
                      选择移动端 (2048px)
                    </button>
                    <button
                      type="button"
                      className="btn btn-warn"
                      data-testid="reply-pc-btn"
                      onClick={() => handleChatSubmit(undefined, "PC")}
                    >
                      选择 PC (4096px)
                    </button>
                  </div>
                )}

                {currentRun.candidates.length > 0 &&
                  currentRun.action !== "ask_platform" && (
                    <div className="toolbar-group" style={{ flexWrap: "wrap" }}>
                      {currentRun.candidates.map((cand) => (
                        <button
                          key={cand}
                          type="button"
                          className="btn btn-xs mono"
                          onClick={() => handleChatSubmit(undefined, cand)}
                        >
                          {cand}
                        </button>
                      ))}
                    </div>
                  )}
              </div>
            )}

          {/* Failed State */}
          {currentRun && currentRun.state === "failed" && currentRun.error && (
            <div className="callout callout-err" data-testid="failed-card">
              <div className="callout-header">
                <span>执行失败</span>
                <span className="sev-code sev-missing">{currentRun.error.code}</span>
              </div>
              <p style={{ margin: "4px 0 8px" }}>{currentRun.error.message}</p>
              <div
                className="mono"
                style={{ color: "var(--text-secondary)", marginBottom: 10 }}
              >
                request_id={currentRun.error.request_id} | run_id={currentRun.run_id} |
                retryable={String(currentRun.error.retryable)}
              </div>
              <div className="toolbar-group" style={{ flexWrap: "wrap" }}>
                <button
                  type="button"
                  className="btn btn-xs"
                  onClick={() =>
                    void handleCopyText(currentRun.error!.request_id, "request_id")
                  }
                >
                  复制 request_id
                </button>
                <button
                  type="button"
                  className="btn btn-xs"
                  data-testid="btn-lookup-failed-req"
                  onClick={() =>
                    void handleLookupDiagnostics(currentRun.error!.request_id)
                  }
                >
                  查后台日志
                </button>
                {currentRun.error.code === "MODEL_NOT_CONFIGURED" && lastPayload && (
                  <button
                    type="button"
                    className="btn btn-primary btn-xs"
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
                        "fallback:offline"
                      );
                    }}
                  >
                    切回离线规则重试
                  </button>
                )}
                {lastPayload && (
                  <button
                    type="button"
                    className="btn btn-xs"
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
                        "retry"
                      );
                    }}
                  >
                    重试
                  </button>
                )}
                {lastValidRun && (
                  <button
                    type="button"
                    className="btn btn-xs"
                    onClick={() => setCurrentRun(lastValidRun)}
                  >
                    查看上次有效结果
                  </button>
                )}
              </div>
            </div>
          )}

          {/* Cancelled State */}
          {currentRun && currentRun.state === "cancelled" && (
            <div className="callout" data-testid="cancelled-card">
              <div className="callout-header">
                <span>已取消 ({currentRun.run_id})</span>
              </div>
              <div style={{ color: "var(--text-secondary)" }}>{currentRun.summary}</div>
            </div>
          )}

          {/* Compact Telemetry Strip */}
          {currentRun && TERMINAL_STATES.has(currentRun.state) && (
            <div className="trace-strip" data-testid="audit-trace-bar">
              <span>run={currentRun.run_id}</span>
              <span>mode={currentRun.mode}</span>
              <span>
                tools=
                {currentRun.tool_calls.length > 0
                  ? currentRun.tool_calls
                      .map(
                        (tc) =>
                          `${tc.tool}(${tc.duration_ms}ms${tc.cache_hit ? ",cached" : ""}${
                            tc.retried ? ",retried" : ""
                          })`
                      )
                      .join(",")
                  : "none"}
              </span>
              {currentRun.timings_ms?.total_ms !== undefined && (
                <span>elapsed={currentRun.timings_ms.total_ms}ms</span>
              )}
              <span>events={events.length}</span>
            </div>
          )}
        </section>

        {/* Right Pane: Reference Path & Asset Inspector */}
        <aside className="pane-right" aria-label="引用链与属性检查器">
          <div className="pane-bar">
            <span className="pane-heading">属性与引用链 (Inspector)</span>
            {activeEvidence?.asset_id && (
              <button
                type="button"
                className="btn btn-xs mono"
                onClick={() => void handleCopyText(activeEvidence.asset_id!, "资源 ID")}
              >
                复制 {activeEvidence.asset_id}
              </button>
            )}
          </div>

          <div className="inspector-body" data-testid="evidence-panel">
            {!activeEvidence ? (
              <div className="quiet-empty">
                未选中条目。执行检查后点击左侧行，在此查看属性详情与 FX → Material → Texture 引用链。
              </div>
            ) : (
              <>
                <div className="insp-section">
                  <div className="insp-title">基本属性</div>
                  <table className="prop-table">
                    <tbody>
                      <tr>
                        <td className="prop-key">标识</td>
                        <td className="mono">{activeEvidence.item}</td>
                      </tr>
                      {activeEvidence.asset_id && (
                        <tr>
                          <td className="prop-key">资源 ID</td>
                          <td className="mono">{activeEvidence.asset_id}</td>
                        </tr>
                      )}
                      {activeEvidence.width !== undefined &&
                        activeEvidence.height !== undefined && (
                          <tr>
                            <td className="prop-key">当前尺寸</td>
                            <td className="mono">
                              {activeEvidence.width} x {activeEvidence.height} px
                            </td>
                          </tr>
                        )}
                      {activeEvidence.limit_px !== undefined && (
                        <tr>
                          <td className="prop-key">平台上限</td>
                          <td className="mono">&lt;= {activeEvidence.limit_px} px</td>
                        </tr>
                      )}
                      {activeEvidence.previous_state && (
                        <tr>
                          <td className="prop-key">上版对照</td>
                          <td>{activeEvidence.previous_state}</td>
                        </tr>
                      )}
                      <tr>
                        <td className="prop-key">判定说明</td>
                        <td>{activeEvidence.rule_basis || "-"}</td>
                      </tr>
                      <tr>
                        <td className="prop-key">处理建议</td>
                        <td>{activeEvidence.suggestion || "-"}</td>
                      </tr>
                    </tbody>
                  </table>
                </div>

                <div className="insp-section">
                  <div className="insp-title">
                    最短引用链 ({activeEvidence.paths.length} 条)
                  </div>
                  {activeEvidence.paths.length === 0 ? (
                    <div style={{ color: "var(--text-muted)", fontSize: 12 }}>
                      无当前交付根可达路径（未参与本次交付）。
                    </div>
                  ) : (
                    <div className="chain-list">
                      {activeEvidence.paths.map((p, idx) => (
                        <div
                          key={idx}
                          className="chain-row"
                          data-testid={`evidence-path-${idx}`}
                        >
                          <span className="chain-idx">#{idx + 1}</span>
                          {p.map((node, nIdx) => {
                            const isLast = nIdx === p.length - 1;
                            const isMissingLeaf =
                              isLast &&
                              (activeEvidence.issue_type === "missing" ||
                                activeEvidence.exists_in_current === false);
                            const cls = isMissingLeaf
                              ? "node-missing"
                              : node.startsWith("FX_")
                              ? "node-fx"
                              : node.startsWith("M_")
                              ? "node-mat"
                              : "node-tex";
                            return (
                              <React.Fragment key={`${node}-${nIdx}`}>
                                <span className={`node-id ${cls}`}>
                                  {node}
                                  {isMissingLeaf ? " [缺失]" : ""}
                                </span>
                                {!isLast && <span className="chain-sep">-&gt;</span>}
                              </React.Fragment>
                            );
                          })}
                        </div>
                      ))}
                    </div>
                  )}
                </div>

                {activeEvidence.asset_id && currentRun?.action !== "impact" && (
                  <div className="toolbar-group">
                    <button
                      type="button"
                      className="btn btn-xs"
                      data-testid="btn-trace-selected-impact"
                      onClick={() =>
                        void startRun(
                          {
                            action: "impact",
                            textureOverride: activeEvidence.asset_id!,
                          },
                          `impact(${activeEvidence.asset_id})`
                        )
                      }
                    >
                      列出引用 {activeEvidence.asset_id} 的全部 FX
                    </button>
                    <button
                      type="button"
                      className="btn btn-xs"
                      onClick={() =>
                        setQuestionInput(`${activeEvidence.asset_id} 会影响哪些特效？`)
                      }
                    >
                      填入命令栏
                    </button>
                  </div>
                )}
              </>
            )}
          </div>
        </aside>
      </main>

      {/* Bottom Docked Command Bar & Session Output Log */}
      <section className="console-dock" aria-label="提问与执行记录">
        <form className="cmd-bar" onSubmit={(e) => handleChatSubmit(e)}>
          <span className="cmd-prefix">&gt;</span>
          <input
            type="text"
            className="cmd-input"
            data-testid="chat-input"
            placeholder="输入问题或跟进指令（例如：这版手游包有什么问题？只看这次新增的。 / 那 PC 呢？ / 核心贴图会影响谁？）"
            value={questionInput}
            onChange={(e) => setQuestionInput(e.target.value)}
          />
          <button
            type="submit"
            className="btn btn-primary"
            data-testid="chat-submit"
            disabled={!questionInput.trim()}
          >
            执行
          </button>
        </form>

        <div className="preset-strip">
          <span className="meta-inline">快捷指令:</span>
          <button
            type="button"
            className="preset-btn"
            onClick={() =>
              handleChatSubmit(undefined, "这版手游包有什么问题？只看这次新增的。")
            }
          >
            手游包仅看新增
          </button>
          <button
            type="button"
            className="preset-btn"
            onClick={() => handleChatSubmit(undefined, "那 PC 呢？")}
          >
            那 PC 呢？
          </button>
          <button
            type="button"
            className="preset-btn"
            onClick={() => handleChatSubmit(undefined, "这张核心贴图会影响谁？")}
          >
            这张核心贴图会影响谁？
          </button>
          <button
            type="button"
            className="preset-btn"
            onClick={() => handleChatSubmit(undefined, "这就能证明掉帧了吗？")}
          >
            这就能证明掉帧了吗？
          </button>
          <button
            type="button"
            className="preset-btn"
            onClick={() =>
              handleChatSubmit(
                undefined,
                "核心贴图在当前版本过不过尺寸限制？我还没告诉你目标平台。"
              )
            }
          >
            未指定平台查核心贴图
          </button>
        </div>

        {history.length > 0 && (
          <div className="log-list" data-testid="turn-history">
            {history.slice(0, 8).map((h) => (
              <div key={h.runId} className="log-row">
                <span className="log-tag">
                  [{h.bundle}] {h.action || "-"} / {h.state}
                  {h.totalMs !== undefined ? ` (${h.totalMs}ms)` : ""} · {h.requestId}
                </span>
                <span style={{ color: "var(--text-secondary)" }}>
                  {h.promptLabel} — {h.summary}
                </span>
              </div>
            ))}
          </div>
        )}

        {/* Diagnostics & Fault Injection Panel */}
        {showDrill && (
          <div className="diag-pane" data-testid="drill-drawer">
            <div className="diag-toolbar">
              <span className="pane-heading">诊断与异常注入</span>
              <div className="field-inline">
                <label className="field-label" htmlFor="drill-delay">
                  延迟(ms)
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
                  style={{ width: 84 }}
                />
              </div>

              <div className="field-inline">
                <label className="field-label" htmlFor="drill-fault">
                  故障类型
                </label>
                <select
                  id="drill-fault"
                  data-testid="drill-fault-select"
                  value={drillFault || ""}
                  onChange={(e) =>
                    setDrillFault((e.target.value || null) as DebugOptions["fault"])
                  }
                >
                  <option value="">无</option>
                  <option value="tool_timeout">TOOL_TIMEOUT (工具超时)</option>
                  <option value="corrupt_snapshot">SNAPSHOT_CORRUPT (损坏清单)</option>
                  <option value="transient_once">单次抖动自动重试</option>
                </select>
              </div>

              <button
                type="button"
                className="btn btn-warn btn-xs"
                data-testid="btn-trigger-fault-demo"
                onClick={() =>
                  void startRun(
                    {
                      action: "audit",
                      platformOverride: selectedPlatform || "mobile",
                      debugOverride: { delay_ms: 150, fault: "tool_timeout" },
                    },
                    "drill:tool_timeout"
                  )
                }
              >
                注入一次超时
              </button>

              <div className="spacer" />

              <div className="field-inline">
                <label className="field-label" htmlFor="diag-id-input">
                  日志反查 (runs.jsonl)
                </label>
                <input
                  id="diag-id-input"
                  data-testid="diag-lookup-input"
                  type="text"
                  className="mono"
                  placeholder="request_id / run_id"
                  value={diagLookupId}
                  onChange={(e) => setDiagLookupId(e.target.value)}
                  style={{ width: 190 }}
                />
                <button
                  type="button"
                  className="btn btn-xs"
                  data-testid="btn-diag-lookup"
                  onClick={() => void handleLookupDiagnostics()}
                >
                  查询
                </button>
              </div>
            </div>

            {diagOutput && (
              <pre className="diag-pre" data-testid="diag-output">
                {diagOutput}
              </pre>
            )}
          </div>
        )}
      </section>
    </div>
  );
}
