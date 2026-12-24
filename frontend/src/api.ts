import {
  BundlesResponse,
  DiagnosticResponse,
  HealthInfo,
  RunAcceptedResponse,
  RunCreatePayload,
  RunStatusResponse,
} from "./types";

async function parseOrThrow<T>(resp: Response): Promise<T> {
  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`;
    try {
      const data = await resp.json();
      if (typeof data?.detail === "string") {
        detail = data.detail;
      } else if (data?.detail) {
        detail = JSON.stringify(data.detail);
      }
    } catch {
      // ignore json parse failure
    }
    throw new Error(detail);
  }
  return (await resp.json()) as T;
}

export async function fetchHealth(): Promise<HealthInfo> {
  const resp = await fetch("/api/health");
  return parseOrThrow<HealthInfo>(resp);
}

export async function fetchBundles(): Promise<BundlesResponse> {
  const resp = await fetch("/api/bundles");
  return parseOrThrow<BundlesResponse>(resp);
}

export async function submitRun(payload: RunCreatePayload): Promise<RunAcceptedResponse> {
  const resp = await fetch("/api/runs", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return parseOrThrow<RunAcceptedResponse>(resp);
}

export async function fetchRunStatus(runId: string): Promise<RunStatusResponse> {
  const resp = await fetch(`/api/runs/${encodeURIComponent(runId)}`);
  return parseOrThrow<RunStatusResponse>(resp);
}

export async function cancelRun(runId: string): Promise<RunStatusResponse> {
  const resp = await fetch(`/api/runs/${encodeURIComponent(runId)}/cancel`, {
    method: "POST",
  });
  return parseOrThrow<RunStatusResponse>(resp);
}

export async function downloadRunReport(runId: string): Promise<{ filename: string; content: string }> {
  const resp = await fetch(`/api/runs/${encodeURIComponent(runId)}/report`);
  if (!resp.ok) {
    let detail = `导出失败 (HTTP ${resp.status})`;
    try {
      const body = await resp.json();
      if (body?.detail) detail = String(body.detail);
    } catch {
      // ignore
    }
    throw new Error(detail);
  }
  const disposition = resp.headers.get("Content-Disposition") || "";
  const match = disposition.match(/filename="([^"]+)"/);
  const filename = match ? match[1] : `vfx_report_${runId}.md`;
  const content = await resp.text();
  return { filename, content };
}

export async function notifyTextureSelected(
  sessionId: string,
  bundle: string,
  texture: string | null
): Promise<void> {
  await fetch(`/api/sessions/${encodeURIComponent(sessionId)}/select`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ bundle, texture }),
  });
}

export async function clearSessionApi(sessionId: string): Promise<void> {
  await fetch(`/api/sessions/${encodeURIComponent(sessionId)}`, {
    method: "DELETE",
  });
}

export async function lookupDiagnostics(lookupId: string): Promise<DiagnosticResponse> {
  const resp = await fetch(`/api/diagnostics/${encodeURIComponent(lookupId.trim())}`);
  return parseOrThrow<DiagnosticResponse>(resp);
}
