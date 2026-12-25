"""Unreal Engine 5 Editor Python exporter for VFX Copilot snapshots.

Runs inside UE5 Editor (Tools -> Execute Python Script) or headless via:
  UnrealEditor-Cmd.exe MyGame.uproject -run=pythonscript -script=".../export_vfx_snapshot.py -- --content-path /Game/VFX --out Saved/vfx_current.json"

Walks NiagaraSystem and ParticleSystem delivery roots via AssetRegistry hard
package dependencies, preserves missing/broken package links, reads Texture2D
effective dimensions (respecting MaxTextureSize clamps), and emits a snapshot or
previous+current bundle JSON directly consumable by `backend.cli` and `mcp_server`.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import sys
from typing import Any, Protocol


FX_CLASS_NAMES = {"NiagaraSystem", "ParticleSystem"}
TEXTURE_CLASS_NAMES = {"Texture2D", "TextureCube", "VolumeTexture"}


@dataclass(frozen=True)
class UEAssetInfo:
    package_name: str
    asset_name: str
    class_name: str
    width: int | None = None
    height: int | None = None


class UEAssetRegistryBridge(Protocol):
    """Protocol abstracting UE5 unreal.AssetRegistry + EditorAssetLibrary calls."""

    def list_assets_under_path(self, content_path: str) -> list[UEAssetInfo]:
        ...

    def get_asset_info(self, package_name: str) -> UEAssetInfo | None:
        ...

    def get_hard_dependencies(self, package_name: str) -> list[str]:
        ...


class LiveUnrealBridge:
    """Adapter backed by Unreal Engine 5's built-in `unreal` Python module."""

    def __init__(self) -> None:
        import unreal  # type: ignore[import-not-found]

        self._unreal = unreal
        self._registry = unreal.AssetRegistryHelpers.get_asset_registry()
        self._dep_opts = unreal.AssetRegistryDependencyOptions(
            include_soft_package_references=False,
            include_hard_package_references=True,
            include_searchable_names=False,
            include_soft_management_references=False,
            include_hard_management_references=False,
        )

    def _class_name_of(self, asset_data: Any) -> str:
        # UE 5.1+ uses asset_class_path.asset_name; UE 5.0 uses asset_class
        if hasattr(asset_data, "asset_class_path"):
            return str(asset_data.asset_class_path.asset_name)
        return str(asset_data.asset_class)

    def _read_texture_size(self, package_name: str) -> tuple[int, int] | None:
        unreal = self._unreal
        loaded = unreal.EditorAssetLibrary.load_asset(package_name)
        if loaded is None or not isinstance(loaded, unreal.Texture2D):
            return None
        w = int(loaded.blueprint_get_size_x())
        h = int(loaded.blueprint_get_size_y())
        max_clamp = int(loaded.get_editor_property("max_texture_size") or 0)
        if max_clamp > 0 and max(w, h) > max_clamp:
            scale = max_clamp / float(max(w, h))
            w = max(1, int(round(w * scale)))
            h = max(1, int(round(h * scale)))
        return w, h

    def _to_info(self, asset_data: Any) -> UEAssetInfo:
        pkg = str(asset_data.package_name)
        aname = str(asset_data.asset_name)
        cname = self._class_name_of(asset_data)
        dims = self._read_texture_size(pkg) if cname in TEXTURE_CLASS_NAMES else None
        return UEAssetInfo(
            package_name=pkg,
            asset_name=aname,
            class_name=cname,
            width=dims[0] if dims else None,
            height=dims[1] if dims else None,
        )

    def list_assets_under_path(self, content_path: str) -> list[UEAssetInfo]:
        raw_list = self._registry.get_assets_by_path(content_path, recursive=True) or []
        return [self._to_info(ad) for ad in raw_list]

    def get_asset_info(self, package_name: str) -> UEAssetInfo | None:
        raw_list = self._registry.get_assets_by_package_name(package_name) or []
        if not raw_list:
            return None
        return self._to_info(raw_list[0])

    def get_hard_dependencies(self, package_name: str) -> list[str]:
        deps = self._registry.get_dependencies(package_name, self._dep_opts) or []
        # Ignore engine/script core packages; keep /Game/ and plugin content packages
        filtered: list[str] = []
        for dep in deps:
            dep_str = str(dep)
            if dep_str.startswith(("/Engine/", "/Script/")):
                continue
            if dep_str != package_name:
                filtered.append(dep_str)
        return sorted(set(filtered))


def _short_asset_id(package_name: str, info: UEAssetInfo | None) -> str:
    """Normalizes UE package names into clean asset IDs while avoiding prefix loss."""
    leaf = info.asset_name if info is not None else package_name.rsplit("/", 1)[-1]
    if info is not None and info.class_name in TEXTURE_CLASS_NAMES and not leaf.startswith("T_"):
        return f"T_{leaf}"
    if info is None and ("/Textures/" in package_name or leaf.startswith("T_")):
        return leaf if leaf.startswith("T_") else f"T_{leaf}"
    return leaf


def extract_snapshot_from_ue_bridge(
    bridge: UEAssetRegistryBridge,
    content_path: str = "/Game/VFX",
) -> dict[str, Any]:
    """Builds a VFX Copilot snapshot dict `{deliver, assets}` from UE AssetRegistry."""
    discovered = bridge.list_assets_under_path(content_path)
    fx_roots = sorted(
        (a for a in discovered if a.class_name in FX_CLASS_NAMES),
        key=lambda x: x.package_name,
    )

    deliver: list[str] = []
    assets: dict[str, dict[str, Any]] = {}
    queue: list[str] = []
    visited_packages: set[str] = set()
    pkg_to_id: dict[str, str] = {}

    for fx in fx_roots:
        aid = _short_asset_id(fx.package_name, fx)
        pkg_to_id[fx.package_name] = aid
        deliver.append(aid)
        queue.append(fx.package_name)

    while queue:
        pkg = queue.pop(0)
        if pkg in visited_packages:
            continue
        visited_packages.add(pkg)

        info = bridge.get_asset_info(pkg)
        if info is None:
            # Missing / deleted package: deliberately omit from `assets` so downstream
            # reachability reports `missing:<ID>` while retaining the incoming ref edge!
            continue

        node_id = pkg_to_id.setdefault(pkg, _short_asset_id(pkg, info))
        dep_pkgs = bridge.get_hard_dependencies(pkg)
        ref_ids: list[str] = []
        for dep_pkg in dep_pkgs:
            dep_info = bridge.get_asset_info(dep_pkg)
            dep_id = pkg_to_id.setdefault(dep_pkg, _short_asset_id(dep_pkg, dep_info))
            ref_ids.append(dep_id)
            if dep_info is not None and dep_pkg not in visited_packages:
                queue.append(dep_pkg)

        entry: dict[str, Any] = {"refs": ref_ids}
        if info.width is not None and info.height is not None:
            entry["width"] = info.width
            entry["height"] = info.height
        assets[node_id] = entry

    return {
        "deliver": sorted(set(deliver)),
        "assets": assets,
    }


class _SelfTestMockBridge:
    """In-memory mock UE5 AssetRegistry used when `--self-test` runs outside UE5."""

    def __init__(self) -> None:
        self._catalog = {
            "/Game/VFX/Fire/NS_Fire_Burst": UEAssetInfo(
                "/Game/VFX/Fire/NS_Fire_Burst", "FX_Fire_Burst", "NiagaraSystem"
            ),
            "/Game/VFX/Fire/Materials/M_Fire_Core": UEAssetInfo(
                "/Game/VFX/Fire/Materials/M_Fire_Core", "M_Fire_Core", "Material"
            ),
            "/Game/VFX/Fire/Textures/T_Fire_Noise": UEAssetInfo(
                "/Game/VFX/Fire/Textures/T_Fire_Noise", "T_Fire_Noise", "Texture2D", 2048, 4096
            ),
        }
        self._deps = {
            "/Game/VFX/Fire/NS_Fire_Burst": ["/Game/VFX/Fire/Materials/M_Fire_Core", "/Engine/BasicShapes/Plane"],
            "/Game/VFX/Fire/Materials/M_Fire_Core": [
                "/Game/VFX/Fire/Textures/T_Fire_Noise",
                "/Game/VFX/Fire/Textures/T_Fire_DeletedMask",
            ],
            "/Game/VFX/Fire/Textures/T_Fire_Noise": [],
        }

    def list_assets_under_path(self, content_path: str) -> list[UEAssetInfo]:
        return [v for k, v in self._catalog.items() if k.startswith(content_path)]

    def get_asset_info(self, package_name: str) -> UEAssetInfo | None:
        return self._catalog.get(package_name)

    def get_hard_dependencies(self, package_name: str) -> list[str]:
        return [
            d for d in self._deps.get(package_name, [])
            if not d.startswith(("/Engine/", "/Script/"))
        ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export UE5 Niagara/Cascade dependencies to VFX Copilot JSON.")
    parser.add_argument("--content-path", default="/Game/VFX", help="UE content root path (default: /Game/VFX)")
    parser.add_argument("--out", required=True, help="Output JSON snapshot/bundle file path")
    parser.add_argument("--previous", default=None, help="Optional previous snapshot JSON to emit a delta bundle")
    parser.add_argument("--display-name", default=None, help="Optional bundle display name")
    parser.add_argument("--self-test", action="store_true", help="Run with mock UE5 AssetRegistry outside Unreal")
    args = parser.parse_args(argv)

    if args.self_test:
        bridge: UEAssetRegistryBridge = _SelfTestMockBridge()
        content_path = "/Game/VFX"
    else:
        try:
            bridge = LiveUnrealBridge()
        except ImportError:
            sys.stderr.write(
                "ERROR: Python module 'unreal' not found. Run this script inside Unreal Engine 5 Editor "
                "(Tools -> Execute Python Script or UnrealEditor-Cmd.exe -run=pythonscript), "
                "or pass --self-test to verify offline.\n"
            )
            return 2
        content_path = args.content_path

    current_snapshot = extract_snapshot_from_ue_bridge(bridge, content_path=content_path)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if args.previous:
        prev_raw = json.loads(Path(args.previous).read_text(encoding="utf-8-sig"))
        prev_snapshot = prev_raw.get("current", prev_raw)
        output_obj: dict[str, Any] = {
            "display_name": args.display_name or out_path.stem,
            "previous": prev_snapshot,
            "current": current_snapshot,
        }
    else:
        output_obj = {
            "display_name": args.display_name or out_path.stem,
            **current_snapshot,
        }

    out_path.write_text(json.dumps(output_obj, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"exported": str(out_path), "deliver_count": len(current_snapshot["deliver"])}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
