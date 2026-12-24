"""Structured per-session state with strict cross-bundle isolation."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from threading import Lock
from typing import Any


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class PendingIntent:
    action: str  # "audit" | "delta" | "impact"
    bundle: str
    waiting_for: str  # "platform" | "texture"
    platform: str | None = None
    focus_texture: str | None = None
    candidates: list[str] = field(default_factory=list)
    original_question: str | None = None


@dataclass
class SessionState:
    session_id: str
    bundle: str | None = None
    platform: str | None = None
    last_action: str | None = None
    selected_texture: str | None = None
    last_candidate_textures: list[str] = field(default_factory=list)
    pending_intent: PendingIntent | None = None
    bundle_switched_at_turn: bool = False
    updated_at: str = field(default_factory=_utc_iso)

    def to_public_dict(self) -> dict[str, Any]:
        raw = asdict(self)
        return raw


class SessionStore:
    """In-memory session store keeping only minimal structured context."""

    def __init__(self) -> None:
        self._sessions: dict[str, SessionState] = {}
        self._lock = Lock()

    def get_or_create(self, session_id: str) -> SessionState:
        with self._lock:
            state = self._sessions.get(session_id)
            if state is None:
                state = SessionState(session_id=session_id)
                self._sessions[session_id] = state
            return SessionState(
                session_id=state.session_id,
                bundle=state.bundle,
                platform=state.platform,
                last_action=state.last_action,
                selected_texture=state.selected_texture,
                last_candidate_textures=list(state.last_candidate_textures),
                pending_intent=(
                    PendingIntent(
                        action=state.pending_intent.action,
                        bundle=state.pending_intent.bundle,
                        waiting_for=state.pending_intent.waiting_for,
                        platform=state.pending_intent.platform,
                        focus_texture=state.pending_intent.focus_texture,
                        candidates=list(state.pending_intent.candidates),
                        original_question=state.pending_intent.original_question,
                    )
                    if state.pending_intent
                    else None
                ),
                bundle_switched_at_turn=state.bundle_switched_at_turn,
                updated_at=state.updated_at,
            )

    def prepare_bundle_context(self, session_id: str, new_bundle: str) -> SessionState:
        """Applies bundle-switch isolation rules before planning a new turn.

        When the user switches to a different bundle, old textures, candidate paths,
        platform assumptions, and unfinished clarifications are cleared immediately.
        """
        with self._lock:
            state = self._sessions.get(session_id)
            if state is None:
                state = SessionState(session_id=session_id, bundle=new_bundle)
                self._sessions[session_id] = state
            elif state.bundle is not None and state.bundle != new_bundle:
                state.bundle = new_bundle
                state.platform = None
                state.last_action = None
                state.selected_texture = None
                state.last_candidate_textures = []
                state.pending_intent = None
                state.bundle_switched_at_turn = True
                state.updated_at = _utc_iso()
            else:
                state.bundle = new_bundle
                state.bundle_switched_at_turn = False
                state.updated_at = _utc_iso()
        return self.get_or_create(session_id)

    def commit_completed_turn(
        self,
        session_id: str,
        *,
        bundle: str,
        action: str,
        platform: str | None,
        selected_texture: str | None,
        candidate_textures: list[str],
    ) -> None:
        with self._lock:
            state = self._sessions.setdefault(session_id, SessionState(session_id=session_id))
            state.bundle = bundle
            if platform in ("mobile", "pc"):
                state.platform = platform
            if action in ("audit", "delta", "impact"):
                state.last_action = action
            state.selected_texture = selected_texture
            state.last_candidate_textures = list(candidate_textures)
            state.pending_intent = None
            state.bundle_switched_at_turn = False
            state.updated_at = _utc_iso()

    def commit_pending_clarification(
        self,
        session_id: str,
        *,
        bundle: str,
        pending: PendingIntent | None,
    ) -> None:
        with self._lock:
            state = self._sessions.setdefault(session_id, SessionState(session_id=session_id))
            state.bundle = bundle
            state.pending_intent = pending
            state.updated_at = _utc_iso()

    def select_texture(self, session_id: str, bundle: str, texture: str | None) -> SessionState:
        with self._lock:
            state = self._sessions.setdefault(session_id, SessionState(session_id=session_id))
            if state.bundle != bundle:
                state.bundle = bundle
                state.platform = None
                state.last_action = None
                state.last_candidate_textures = []
                state.pending_intent = None
            state.selected_texture = texture
            state.updated_at = _utc_iso()
        return self.get_or_create(session_id)

    def clear(self, session_id: str) -> None:
        with self._lock:
            self._sessions.pop(session_id, None)
