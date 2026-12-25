---
name: vfx-asset-audit
description: >-
  Audits game VFX assets (Unreal Engine 5 Niagara/Cascade exported dependency snapshots,
  local PNG/TGA/DDS/JPEG/BMP texture directories, or registered VFX bundles) for missing
  references, platform texture size violations, version regressions (delta), and texture
  modification impact chains. Activate this skill whenever the user asks to check VFX
  textures or effects before release, compare two VFX snapshots, export dependencies from
  UE5 Python, trace which effects reference a texture, or diagnose VFX frame drops.
---

# VFX Asset Audit Skill

Always compute blocking issues, pixel dimensions, and dependency paths through the deterministic CLI (`python -m backend.cli`) or the `vfx_*` MCP tools. Never guess texture resolutions, reference chains, or GPU frame times.

## 1. Exporting Live Dependencies from Unreal Engine 5 (Optional)

When inspecting a real UE5 project (`NiagaraSystem` / `ParticleSystem`), run [export_vfx_snapshot.py](../../../integrations/ue5/export_vfx_snapshot.py) inside UE5's Python environment or headless commandlet:

```powershell
# Headless UE5 commandlet export
UnrealEditor-Cmd.exe "D:/Project/MyGame.uproject" -run=pythonscript -script="integrations/ue5/export_vfx_snapshot.py -- --content-path /Game/VFX --out artifacts/ue5_current.json"

# Offline self-test without UE5 installed
python integrations/ue5/export_vfx_snapshot.py --self-test --out artifacts/ue5_selftest.json
```

To build a two-version bundle for `delta`, pass `--previous path/to/ue5_prev.json` during export or pass `--previous` directly to `backend.cli delta`.

## 2. Running Deterministic Checks (`backend.cli` or MCP Tools)

Run commands from the repository root (`python` requires 3.10+, standard library only for CLI/MCP):

1. **Inspect real local texture files (`.png`, `.tga`, `.dds`, `.jpg`, `.bmp`)**:
   ```powershell
   python -m backend.cli inspect-textures <file_or_dir> [--platform mobile|pc]
   ```
2. **Full release blocker check (`audit`)**:
   ```powershell
   python -m backend.cli audit <bundle_or_json_or_dir> [--platform mobile|pc] [--format json|markdown]
   ```
3. **Newly introduced blockers only (`delta`)**:
   ```powershell
   python -m backend.cli delta <bundle_or_curr_json_or_dir> [--previous <prev_json_or_dir>] [--platform mobile|pc]
   ```
4. **Upstream FX impact of a texture (`impact`)**:
   ```powershell
   python -m backend.cli impact <bundle_or_json_or_dir> --texture <T_Asset_ID>
   ```

If the `vfx-copilot` MCP server is active, prefer calling `vfx_audit`, `vfx_delta`, `vfx_impact`, and `vfx_inspect_textures` directly.

## 3. Mandatory Domain Guardrails

1. **Platform sensitivity (`ask_platform`)**: If the user did not specify `mobile` vs `pc`, omit `--platform`. When the tool returns `"action": "ask_platform"`, ask the user to choose `mobile` or `pc` before declaring compliance.
2. **Delivery reachability**: Only assets reachable from `deliver` roots count as release blockers. Unused/spare textures (`impact` returns `[]`) do not block release.
3. **Runtime GPU performance boundary (`need_profile`)**: Static asset manifests and texture pixel sizes **cannot** prove runtime FPS drops or millisecond GPU savings. When asked about frame drops or GPU milliseconds, state clearly that runtime profiling is required and ask for:
   - Target platform and hardware device / GPU model
   - Fixed reproduction scene, camera, and concurrent emitter count
   - Baseline vs current build version in the same scene
   - Measured GPU frame / pass timings (`stat gpu`, Unreal Insights, RenderDoc, or Unity/Snapdragon Profiler captures)
