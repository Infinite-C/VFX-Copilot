"""FastAPI HTTP & SSE entrypoint and CLI fault diagnostic lookup."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Query, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel

from .engine import (
    ReportNotReadyError,
    RequestConflictError,
    RunEngine,
    RunNotFoundError,
)
from .observability import AuditLogger
from .planner import InputValidationError
from .schemas import RunAcceptedResponse, RunCreateRequest, RunStatusResponse
from .snapshot_adapter import (
    BundleNotFoundError,
    JsonSnapshotRepository,
    SnapshotValidationError,
)


class SessionTextureSelectRequest(BaseModel):
    bundle: str
    texture: str | None = None


def create_app(
    engine: RunEngine | None = None,
    inputs_root: Path | None = None,
    split: str | None = None,
) -> FastAPI:
    active_split = split or os.environ.get("VFX_BUNDLE_SPLIT", "dev")
    if engine is None:
        repo = JsonSnapshotRepository(inputs_root=inputs_root, split=active_split)
        engine = RunEngine(repo=repo)

    app = FastAPI(
        title="VFX Copilot API",
        description="Read-only VFX asset release inspection, dependency impact analysis, and diagnostic assistant.",
        version="0.1.0",
    )
    app.state.engine = engine

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:4173",
            "http://127.0.0.1:4173",
            "http://localhost:8000",
            "http://127.0.0.1:8000",
        ],
        allow_credentials=False,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["*"],
    )

    @app.get("/api/health")
    async def get_health() -> dict[str, Any]:
        try:
            return engine.health_status()
        except SnapshotValidationError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.get("/api/bundles")
    async def get_bundles() -> dict[str, Any]:
        try:
            bundles = engine.repo.list_bundles()
            policy = engine.repo.load_policy()
            return {
                "split": engine.repo.split,
                "limits_px": policy.data["limits_px"],
                "bundles": bundles,
            }
        except SnapshotValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/runs", response_model=RunAcceptedResponse, status_code=202)
    async def create_run(req: RunCreateRequest) -> JSONResponse:
        try:
            accepted = await engine.submit_run(req)
            return JSONResponse(status_code=202, content=accepted.model_dump())
        except BundleNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RequestConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (SnapshotValidationError, InputValidationError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/runs/{run_id}", response_model=RunStatusResponse)
    async def get_run_status(run_id: str) -> RunStatusResponse:
        try:
            return engine.get_run(run_id)
        except RunNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/runs/{run_id}/events")
    async def stream_run_events(
        run_id: str,
        after_seq: int = Query(default=0, ge=0),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ) -> StreamingResponse:
        # Verify run exists upfront so unknown run_id returns 404 before opening SSE stream
        try:
            engine.get_run(run_id)
        except RunNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        effective_after = after_seq
        if last_event_id is not None:
            try:
                effective_after = max(effective_after, int(last_event_id))
            except ValueError:
                pass

        async def _event_generator():
            async for ev in engine.subscribe_events(run_id, after_seq=effective_after):
                data = json.dumps(ev.model_dump(), ensure_ascii=False)
                yield f"id: {ev.seq}\nevent: {ev.type}\ndata: {data}\n\n"

        return StreamingResponse(
            _event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/api/runs/{run_id}/cancel", response_model=RunStatusResponse)
    async def cancel_run(run_id: str) -> RunStatusResponse:
        try:
            return await engine.cancel_run(run_id)
        except RunNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/runs/{run_id}/report")
    async def get_run_report(run_id: str) -> Response:
        try:
            filename, markdown = engine.export_report(run_id)
            return PlainTextResponse(
                content=markdown,
                media_type="text/markdown; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="{filename}"',
                },
            )
        except RunNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ReportNotReadyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/sessions/{session_id}")
    async def get_session(session_id: str) -> dict[str, Any]:
        return engine.sessions.get_or_create(session_id).to_public_dict()

    @app.post("/api/sessions/{session_id}/select")
    async def select_session_texture(
        session_id: str, req: SessionTextureSelectRequest
    ) -> dict[str, Any]:
        try:
            loaded = engine.repo.load_bundle(req.bundle)
        except BundleNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        known = engine.repo.list_known_assets(loaded.data)
        if req.texture is not None and req.texture not in known:
            raise HTTPException(status_code=422, detail=f"资源 '{req.texture}' 不属于 '{loaded.bundle_id}'。")
        updated = engine.sessions.select_texture(session_id, loaded.bundle_id, req.texture)
        return updated.to_public_dict()

    @app.delete("/api/sessions/{session_id}")
    async def clear_session(session_id: str) -> dict[str, Any]:
        engine.sessions.clear(session_id)
        return {"session_id": session_id, "cleared": True}

    @app.get("/api/diagnostics/{lookup_id}")
    async def lookup_diagnostics(lookup_id: str) -> dict[str, Any]:
        records = engine.logger.find_by_request_id(lookup_id)
        if not records:
            raise HTTPException(
                status_code=404,
                detail=f"审计日志中未找到 request_id 或 run_id 为 '{lookup_id}' 的记录。",
            )
        return {
            "lookup_id": lookup_id,
            "log_file": str(engine.logger.log_path.relative_to(engine.logger.log_path.parents[2])),
            "records": records,
        }

    return app


app = create_app()


def _cli_diagnose() -> None:
    """Maintainer CLI helper: python -m backend.app.main diagnose <request_id>"""
    import sys

    if len(sys.argv) == 3 and sys.argv[1] == "diagnose":
        logger = AuditLogger()
        matches = logger.find_by_request_id(sys.argv[2])
        print(json.dumps({"lookup_id": sys.argv[2], "matches": matches}, ensure_ascii=False, indent=2))
        raise SystemExit(0 if matches else 1)
    raise SystemExit("Usage: python -m backend.app.main diagnose <request_id>")


if __name__ == "__main__":
    _cli_diagnose()
