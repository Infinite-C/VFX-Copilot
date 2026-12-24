"""Read-only snapshot and policy adapter with strict structural validation.

Isolates the runtime application from raw filesystem layout and never accesses
cases/answers/. Future engine manifest exporters can implement the same interface.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CASES_INPUTS = PROJECT_ROOT / "cases" / "inputs"


class SnapshotError(Exception):
    """Base error for snapshot loading and validation."""


class BundleNotFoundError(SnapshotError):
    """Raised when a requested bundle ID is not registered."""


class SnapshotValidationError(SnapshotError):
    """Raised when a bundle or snapshot fails structural or domain validation."""


def _canonical_sha256(data: Any) -> str:
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_policy(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise SnapshotValidationError("Policy root must be a JSON object.")
    limits = raw.get("limits_px")
    if not isinstance(limits, dict) or not limits:
        raise SnapshotValidationError("Policy must contain non-empty 'limits_px' object.")
    for platform, limit in limits.items():
        if not isinstance(platform, str) or not platform.strip():
            raise SnapshotValidationError("Policy platform key must be a non-empty string.")
        if not _is_strict_int(limit) or limit <= 0:
            raise SnapshotValidationError(f"Policy limit for '{platform}' must be a positive integer.")
    terms = raw.get("terms", {})
    if not isinstance(terms, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in terms.items()
    ):
        raise SnapshotValidationError("Policy 'terms' must map strings to strings.")
    return raw


def validate_snapshot(raw: Any, label: str = "snapshot") -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise SnapshotValidationError(f"{label} must be a JSON object.")
    if "deliver" not in raw or "assets" not in raw:
        raise SnapshotValidationError(f"{label} missing required fields 'deliver' or 'assets'.")
    deliver = raw["deliver"]
    assets = raw["assets"]
    if not isinstance(deliver, list) or not all(isinstance(x, str) and x.strip() for x in deliver):
        raise SnapshotValidationError(f"{label}.deliver must be a list of non-empty asset IDs.")
    if not isinstance(assets, dict):
        raise SnapshotValidationError(f"{label}.assets must be a JSON object.")

    for asset_id, meta in assets.items():
        if not isinstance(asset_id, str) or not asset_id.strip():
            raise SnapshotValidationError(f"{label}.assets contains an empty asset ID.")
        if not isinstance(meta, dict):
            raise SnapshotValidationError(f"{label}.assets['{asset_id}'] must be an object.")
        refs = meta.get("refs")
        if not isinstance(refs, list) or not all(isinstance(r, str) and r.strip() for r in refs):
            raise SnapshotValidationError(
                f"{label}.assets['{asset_id}'].refs must be a list of non-empty asset IDs."
            )
        has_w = "width" in meta
        has_h = "height" in meta
        if has_w != has_h:
            raise SnapshotValidationError(
                f"{label}.assets['{asset_id}'] must specify both 'width' and 'height' or neither."
            )
        if has_w:
            w, h = meta["width"], meta["height"]
            if not _is_strict_int(w) or not _is_strict_int(h) or w <= 0 or h <= 0:
                raise SnapshotValidationError(
                    f"{label}.assets['{asset_id}'] dimensions must be positive integers, got ({w!r}, {h!r})."
                )
        elif asset_id.startswith("T_"):
            raise SnapshotValidationError(
                f"{label}.assets['{asset_id}'] is a texture asset missing positive width/height."
            )
    return raw


def validate_bundle(raw: Any, bundle_id: str = "bundle") -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise SnapshotValidationError(f"Bundle '{bundle_id}' must be a JSON object.")
    display_name = raw.get("display_name")
    if not isinstance(display_name, str) or not display_name.strip():
        raise SnapshotValidationError(f"Bundle '{bundle_id}' missing non-empty 'display_name'.")
    if "previous" not in raw or "current" not in raw:
        raise SnapshotValidationError(f"Bundle '{bundle_id}' must contain 'previous' and 'current' snapshots.")
    validate_snapshot(raw["previous"], f"{bundle_id}.previous")
    validate_snapshot(raw["current"], f"{bundle_id}.current")
    return raw


@dataclass(frozen=True)
class LoadedPolicy:
    data: dict[str, Any]
    digest: str
    source_path: str


@dataclass(frozen=True)
class LoadedBundle:
    bundle_id: str
    display_name: str
    data: dict[str, Any]
    current_digest: str
    previous_digest: str
    bundle_digest: str


def is_safe_identifier(value: str) -> bool:
    """Rejects path traversal, slashes, drive letters, and control chars."""
    if not value or not isinstance(value, str):
        return False
    if len(value) > 128:
        return False
    forbidden = ("/", "\\", "..", ":", "\x00", ";", "|", "&", "`", "$")
    if any(tok in value for tok in forbidden):
        return False
    return all(ch.isalnum() or ch in ("_", "-") for ch in value)


class JsonSnapshotRepository:
    """Read-only adapter over registered JSON bundles and policy.json.

    Never reads cases/answers/. By default only exposes the 'dev' split.
    """

    def __init__(self, inputs_root: Path | None = None, split: str = "dev") -> None:
        self._inputs_root = (inputs_root or DEFAULT_CASES_INPUTS).resolve()
        if split not in ("dev", "holdout"):
            raise ValueError(f"Unsupported bundle split: {split}")
        self._split = split
        self._policy_path = self._inputs_root / "policy.json"
        self._bundles_dir = self._inputs_root / split

    @property
    def split(self) -> str:
        return self._split

    def load_policy(self) -> LoadedPolicy:
        if not self._policy_path.is_file():
            raise SnapshotValidationError(f"Policy file not found: {self._policy_path.name}")
        try:
            raw = json.loads(self._policy_path.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError as exc:
            raise SnapshotValidationError(f"Corrupt policy JSON: {exc}") from exc
        validated = validate_policy(raw)
        return LoadedPolicy(
            data=validated,
            digest=_canonical_sha256(validated),
            source_path="cases/inputs/policy.json",
        )

    def _registered_bundle_files(self) -> dict[str, Path]:
        if not self._bundles_dir.is_dir():
            return {}
        mapping: dict[str, Path] = {}
        for path in sorted(self._bundles_dir.glob("*.json")):
            if path.name.lower() == "tasks.json":
                continue
            mapping[path.stem] = path
        return mapping

    def list_bundles(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for bundle_id in sorted(self._registered_bundle_files()):
            loaded = self.load_bundle(bundle_id)
            current = loaded.data["current"]
            previous = loaded.data["previous"]
            known_textures = self.list_known_textures(loaded.data)
            results.append(
                {
                    "id": loaded.bundle_id,
                    "display_name": loaded.display_name,
                    "versions": ["previous", "current"],
                    "deliver_effects": list(current["deliver"]),
                    "previous_deliver_effects": list(previous["deliver"]),
                    "known_textures": known_textures,
                    "bundle_digest": loaded.bundle_digest[:12],
                }
            )
        return results

    def load_bundle(self, bundle_id: str) -> LoadedBundle:
        if not is_safe_identifier(bundle_id):
            raise SnapshotValidationError(f"Illegal bundle identifier: {bundle_id!r}")
        files = self._registered_bundle_files()
        target = files.get(bundle_id)
        if target is None:
            # Allow exact case-insensitive match if unambiguously registered
            lower_map = {k.lower(): (k, v) for k, v in files.items()}
            if bundle_id.lower() in lower_map:
                bundle_id, target = lower_map[bundle_id.lower()]
            else:
                raise BundleNotFoundError(f"Unknown bundle '{bundle_id}'.")
        try:
            raw = json.loads(target.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError as exc:
            raise SnapshotValidationError(f"Corrupt bundle JSON for '{bundle_id}': {exc}") from exc
        validated = validate_bundle(raw, bundle_id=bundle_id)
        return LoadedBundle(
            bundle_id=bundle_id,
            display_name=validated["display_name"],
            data=validated,
            current_digest=_canonical_sha256(validated["current"]),
            previous_digest=_canonical_sha256(validated["previous"]),
            bundle_digest=_canonical_sha256(validated),
        )

    @staticmethod
    def list_known_assets(bundle_data: dict[str, Any]) -> list[str]:
        ids: set[str] = set()
        for version in ("previous", "current"):
            snap = bundle_data[version]
            ids.update(snap["deliver"])
            for asset_id, meta in snap["assets"].items():
                ids.add(asset_id)
                ids.update(meta.get("refs", []))
        return sorted(ids)

    @staticmethod
    def list_known_textures(bundle_data: dict[str, Any]) -> list[str]:
        textures: set[str] = set()
        for version in ("previous", "current"):
            snap = bundle_data[version]
            for asset_id, meta in snap["assets"].items():
                if asset_id.startswith("T_") or ("width" in meta and "height" in meta):
                    textures.add(asset_id)
                for ref in meta.get("refs", []):
                    if ref.startswith("T_"):
                        textures.add(ref)
        return sorted(textures)
