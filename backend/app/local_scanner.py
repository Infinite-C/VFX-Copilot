"""Zero-dependency local texture header parser and directory/file snapshot builder.

Reads pixel dimensions directly from PNG, TGA, DDS, JPEG, and BMP file headers
using only the Python standard library, and adapts local folders, standalone
UE5 snapshot JSONs, or registered bundles into validated bundle structures.
"""
from __future__ import annotations

import json
from pathlib import Path
import struct
from typing import Any

from .snapshot_adapter import (
    JsonSnapshotRepository,
    LoadedBundle,
    SnapshotValidationError,
    _canonical_sha256,
    validate_bundle,
    validate_snapshot,
)

SUPPORTED_TEXTURE_EXTS = {".png", ".tga", ".dds", ".jpg", ".jpeg", ".bmp"}


class TextureHeaderError(SnapshotValidationError):
    """Raised when a binary texture header cannot be parsed for dimensions."""


def read_texture_dimensions(path: Path) -> tuple[int, int]:
    """Extracts (width, height) in pixels from a texture file header without Pillow."""
    ext = path.suffix.lower()
    try:
        with path.open("rb") as fh:
            head = fh.read(128)
            if ext == ".png" or head.startswith(b"\x89PNG\r\n\x1a\n"):
                if len(head) < 24 or head[12:16] != b"IHDR":
                    raise TextureHeaderError(f"Invalid PNG header: {path.name}")
                w, h = struct.unpack(">II", head[16:24])
                return int(w), int(h)

            if ext == ".dds" or head.startswith(b"DDS "):
                if len(head) < 20 or head[:4] != b"DDS ":
                    raise TextureHeaderError(f"Invalid DDS header: {path.name}")
                # DDS_HEADER: magic(4), dwSize(4), dwFlags(4), dwHeight(4), dwWidth(4)
                h, w = struct.unpack("<II", head[12:20])
                return int(w), int(h)

            if ext == ".bmp" or head.startswith(b"BM"):
                if len(head) < 26 or head[:2] != b"BM":
                    raise TextureHeaderError(f"Invalid BMP header: {path.name}")
                w, h = struct.unpack("<ii", head[18:26])
                return int(w), abs(int(h))

            if ext in (".jpg", ".jpeg") or head.startswith(b"\xff\xd8"):
                fh.seek(0)
                return _read_jpeg_dimensions(fh, path.name)

            if ext == ".tga":
                if len(head) < 18:
                    raise TextureHeaderError(f"Truncated TGA header: {path.name}")
                img_type = head[2]
                pixel_depth = head[16]
                w, h = struct.unpack("<HH", head[12:16])
                if img_type not in (1, 2, 3, 9, 10, 11) or pixel_depth not in (8, 15, 16, 24, 32):
                    raise TextureHeaderError(f"Unsupported or corrupt TGA header: {path.name}")
                if w <= 0 or h <= 0:
                    raise TextureHeaderError(f"Non-positive TGA dimensions in {path.name}")
                return int(w), int(h)
    except OSError as exc:
        raise TextureHeaderError(f"Failed to read texture '{path}': {exc}") from exc

    raise TextureHeaderError(f"Unsupported texture format: {path.name}")


def _read_jpeg_dimensions(fh: Any, label: str) -> tuple[int, int]:
    if fh.read(2) != b"\xff\xd8":
        raise TextureHeaderError(f"Invalid JPEG SOI marker: {label}")
    sof_markers = {
        0xC0, 0xC1, 0xC2, 0xC3,
        0xC5, 0xC6, 0xC7,
        0xC9, 0xCA, 0xCB,
        0xCD, 0xCE, 0xCF,
    }
    while True:
        byte = fh.read(1)
        if not byte:
            break
        if byte != b"\xff":
            continue
        while byte == b"\xff":
            byte = fh.read(1)
        if not byte:
            break
        marker = byte[0]
        if marker in (0xD8, 0xD9) or (0xD0 <= marker <= 0xD7) or marker == 0x01:
            continue
        len_bytes = fh.read(2)
        if len(len_bytes) < 2:
            break
        seg_len = struct.unpack(">H", len_bytes)[0]
        if seg_len < 2:
            raise TextureHeaderError(f"Corrupt JPEG segment length in {label}")
        if marker in sof_markers:
            sof_data = fh.read(5)
            if len(sof_data) < 5:
                break
            h, w = struct.unpack(">HH", sof_data[1:5])
            return int(w), int(h)
        fh.seek(seg_len - 2, 1)
    raise TextureHeaderError(f"Could not locate JPEG SOF dimensions in {label}")


def scan_directory_to_snapshot(directory: Path) -> dict[str, Any]:
    """Scans a local folder of textures (plus optional vfx_links.json sidecar) into a snapshot.

    If `vfx_links.json` exists in `directory` (with `deliver` and `assets` refs),
    discovered real texture dimensions are merged onto matching texture IDs or stems.
    Otherwise, creates a synthetic delivery root `FX_<FolderName>` referencing every
    discovered texture file so a raw texture folder can be audited immediately.
    """
    if not directory.is_dir():
        raise SnapshotValidationError(f"Directory not found: {directory}")

    textures_found: dict[str, dict[str, Any]] = {}
    for file_path in sorted(directory.rglob("*")):
        if not file_path.is_file() or file_path.suffix.lower() not in SUPPORTED_TEXTURE_EXTS:
            continue
        w, h = read_texture_dimensions(file_path)
        stem = file_path.stem
        asset_id = stem if stem.startswith("T_") else f"T_{stem}"
        textures_found[asset_id] = {
            "refs": [],
            "width": w,
            "height": h,
            "source_file": str(file_path.relative_to(directory)).replace("\\", "/"),
        }

    sidecar_path = directory / "vfx_links.json"
    if sidecar_path.is_file():
        try:
            raw_links = json.loads(sidecar_path.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError as exc:
            raise SnapshotValidationError(f"Corrupt vfx_links.json: {exc}") from exc
        deliver = list(raw_links.get("deliver", []))
        assets: dict[str, Any] = {}
        for aid, meta in raw_links.get("assets", {}).items():
            assets[aid] = dict(meta)
        for tid, tmeta in textures_found.items():
            existing = assets.get(tid, {"refs": []})
            assets[tid] = {
                "refs": existing.get("refs", []),
                "width": tmeta["width"],
                "height": tmeta["height"],
            }
        snapshot = {"deliver": deliver, "assets": assets}
        return validate_snapshot(snapshot, label=str(directory.name))

    safe_folder = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in directory.name) or "LocalFolder"
    root_fx = f"FX_{safe_folder}"
    assets = {
        root_fx: {"refs": sorted(textures_found.keys())},
    }
    for tid, tmeta in textures_found.items():
        assets[tid] = {
            "refs": [],
            "width": tmeta["width"],
            "height": tmeta["height"],
        }
    snapshot = {"deliver": [root_fx], "assets": assets}
    return validate_snapshot(snapshot, label=str(directory.name))


def inspect_local_textures(
    target_path: Path,
    platform: str | None = None,
    policy: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Inspects a single texture file or all textures under a directory."""
    files: list[Path] = []
    if target_path.is_file():
        files = [target_path]
    elif target_path.is_dir():
        files = [
            p for p in sorted(target_path.rglob("*"))
            if p.is_file() and p.suffix.lower() in SUPPORTED_TEXTURE_EXTS
        ]
    else:
        raise SnapshotValidationError(f"Texture path does not exist: {target_path}")

    limit_px: int | None = None
    if platform and policy:
        if platform not in policy.get("limits_px", {}):
            raise SnapshotValidationError(f"Unsupported platform '{platform}'.")
        limit_px = policy["limits_px"][platform]

    rows: list[dict[str, Any]] = []
    for f in files:
        w, h = read_texture_dimensions(f)
        max_side = max(w, h)
        row: dict[str, Any] = {
            "file": str(f.name),
            "path": str(f.resolve()),
            "format": f.suffix.lower().lstrip("."),
            "width": w,
            "height": h,
            "max_side_px": max_side,
        }
        if limit_px is not None:
            row["platform"] = platform
            row["limit_px"] = limit_px
            row["oversize"] = max_side > limit_px
        elif policy and "limits_px" in policy:
            # Show multi-platform compliance comparison so agent knows whether to ask_platform
            by_plat = {
                plat: (max_side <= lim)
                for plat, lim in policy["limits_px"].items()
            }
            row["compliant_by_platform"] = by_plat
            row["platform_dependent"] = len(set(by_plat.values())) > 1
        rows.append(row)
    return rows


def load_json_snapshot_or_bundle(
    json_path: Path,
    previous_json_path: Path | None = None,
) -> LoadedBundle:
    """Loads either a full bundle JSON or a standalone UE5 snapshot JSON."""
    try:
        raw = json.loads(json_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SnapshotValidationError(f"Failed to read snapshot JSON '{json_path}': {exc}") from exc

    if not isinstance(raw, dict):
        raise SnapshotValidationError(f"JSON root in '{json_path.name}' must be an object.")

    bundle_id = json_path.stem
    if "current" in raw and "previous" in raw:
        if "display_name" not in raw:
            raw["display_name"] = bundle_id
        validated = validate_bundle(raw, bundle_id=bundle_id)
    elif "deliver" in raw and "assets" in raw:
        current_snap = validate_snapshot(raw, label=f"{bundle_id}.current")
        if previous_json_path is not None:
            prev_loaded = load_json_snapshot_or_bundle(previous_json_path)
            prev_snap = prev_loaded.data["current"]
        else:
            prev_snap = current_snap
        display_name = str(raw.get("display_name") or bundle_id)
        validated = validate_bundle(
            {
                "display_name": display_name,
                "previous": prev_snap,
                "current": current_snap,
            },
            bundle_id=bundle_id,
        )
    else:
        raise SnapshotValidationError(
            f"JSON '{json_path.name}' is neither a bundle (previous/current) nor a snapshot (deliver/assets)."
        )

    return LoadedBundle(
        bundle_id=bundle_id,
        display_name=validated["display_name"],
        data=validated,
        current_digest=_canonical_sha256(validated["current"]),
        previous_digest=_canonical_sha256(validated["previous"]),
        bundle_digest=_canonical_sha256(validated),
    )


def resolve_target_to_bundle(
    target: str,
    previous_target: str | None = None,
    repo: JsonSnapshotRepository | None = None,
) -> LoadedBundle:
    """Resolves a target string (bundle ID, JSON file path, or local folder) into a LoadedBundle."""
    candidate_path = Path(target)
    prev_path = Path(previous_target) if previous_target else None

    if candidate_path.exists():
        if candidate_path.is_file() and candidate_path.suffix.lower() == ".json":
            return load_json_snapshot_or_bundle(candidate_path, previous_json_path=prev_path)
        if candidate_path.is_dir():
            curr_snap = scan_directory_to_snapshot(candidate_path)
            if prev_path and prev_path.is_dir():
                prev_snap = scan_directory_to_snapshot(prev_path)
            elif prev_path and prev_path.is_file():
                prev_snap = load_json_snapshot_or_bundle(prev_path).data["current"]
            else:
                prev_snap = curr_snap
            bid = candidate_path.name or "LocalScan"
            bundle_dict = validate_bundle(
                {"display_name": bid, "previous": prev_snap, "current": curr_snap},
                bundle_id=bid,
            )
            return LoadedBundle(
                bundle_id=bid,
                display_name=bid,
                data=bundle_dict,
                current_digest=_canonical_sha256(curr_snap),
                previous_digest=_canonical_sha256(prev_snap),
                bundle_digest=_canonical_sha256(bundle_dict),
            )
        if candidate_path.is_file() and candidate_path.suffix.lower() in SUPPORTED_TEXTURE_EXTS:
            w, h = read_texture_dimensions(candidate_path)
            stem = candidate_path.stem
            tid = stem if stem.startswith("T_") else f"T_{stem}"
            fx_id = f"FX_{stem}"
            snap = validate_snapshot(
                {
                    "deliver": [fx_id],
                    "assets": {
                        fx_id: {"refs": [tid]},
                        tid: {"refs": [], "width": w, "height": h},
                    },
                },
                label=candidate_path.name,
            )
            bundle_dict = {"display_name": candidate_path.name, "previous": snap, "current": snap}
            return LoadedBundle(
                bundle_id=stem,
                display_name=candidate_path.name,
                data=bundle_dict,
                current_digest=_canonical_sha256(snap),
                previous_digest=_canonical_sha256(snap),
                bundle_digest=_canonical_sha256(bundle_dict),
            )

    active_repo = repo or JsonSnapshotRepository(split="dev")
    return active_repo.load_bundle(target)
