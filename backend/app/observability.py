"""Structured local JSONL audit logging and request_id fault lookup.

Never logs API keys, hidden model reasoning, or full private files.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from threading import Lock
from typing import Any

from .snapshot_adapter import PROJECT_ROOT


DEFAULT_LOG_PATH = PROJECT_ROOT / "artifacts" / "logs" / "runs.jsonl"


class AuditLogger:
    """Thread-safe local JSONL audit logger with request_id / run_id lookup."""

    def __init__(self, log_path: Path | None = None) -> None:
        self._log_path = (log_path or DEFAULT_LOG_PATH).resolve()
        self._lock = Lock()

    @property
    def log_path(self) -> Path:
        return self._log_path

    def record_run(
        self,
        *,
        request_id: str,
        run_id: str,
        session_id: str,
        mode: str,
        bundle: str,
        platform: str | None,
        action: str | None,
        tools: list[dict[str, Any]],
        state: str,
        error_code: str | None,
        error_message: str | None,
        retryable: bool | None,
        timings_ms: dict[str, float],
        llm_calls: int = 0,
        token_usage: dict[str, int | None] | None = None,
    ) -> dict[str, Any]:
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "request_id": request_id,
            "run_id": run_id,
            "session_id": session_id,
            "mode": mode,
            "bundle": bundle,
            "platform": platform,
            "action": action,
            "tool_names": [t.get("tool") for t in tools],
            "tool_calls": tools,
            "state": state,
            "error_code": error_code,
            "error_message": error_message,
            "retryable": retryable,
            "timings_ms": timings_ms,
            "llm_calls": llm_calls,
            "token_usage": token_usage
            if token_usage is not None
            else {"prompt_tokens": None, "completion_tokens": None, "total_tokens": None},
        }
        line = json.dumps(entry, ensure_ascii=False)
        with self._lock:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            with self._log_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        return entry

    def find_by_request_id(self, request_id: str) -> list[dict[str, Any]]:
        if not self._log_path.is_file():
            return []
        matches: list[dict[str, Any]] = []
        with self._lock:
            lines = self._log_path.read_text(encoding="utf-8").splitlines()
        for raw in lines:
            if not raw.strip():
                continue
            try:
                item = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if item.get("request_id") == request_id or item.get("run_id") == request_id:
                matches.append(item)
        return matches

    def recent_entries(self, limit: int = 20) -> list[dict[str, Any]]:
        if not self._log_path.is_file():
            return []
        with self._lock:
            lines = self._log_path.read_text(encoding="utf-8").splitlines()
        parsed: list[dict[str, Any]] = []
        for raw in lines[-limit:]:
            if not raw.strip():
                continue
            try:
                parsed.append(json.loads(raw))
            except json.JSONDecodeError:
                continue
        return list(reversed(parsed))
