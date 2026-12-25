# UE5 Python、CLI Skill 与 MCP Agent 接入指南

除了独立 Web 工作台外，本仓库可直接作为 **AI Agent Skill** 与 **MCP 工具服务** 嵌入 UE5 管线、终端 Agent（Antigravity / Claude Code / Codex）和 VS Code（GitHub Copilot Agent / Cursor / Cline）。所有 CLI 与 MCP 入口仅依赖 Python 3.10+ 标准库，无需启动后端 Web 服务。

## 1. 三种输入源（无需手写固定 JSON）

`backend.cli` 与 `backend.mcp_server` 的 `target` 参数支持三类目标：

1. **UE5 导出的真实依赖快照 JSON**：在 UE5 Editor 或命令行使用 [export_vfx_snapshot.py](ue5/export_vfx_snapshot.py) 从 `AssetRegistry` 自动遍历 `NiagaraSystem` / `ParticleSystem` 的硬引用链与 `Texture2D` 有效尺寸（含 `MaxTextureSize` 限制及断链缺失包检测）：
   ```powershell
   UnrealEditor-Cmd.exe "D:/MyProject/MyGame.uproject" -run=pythonscript -script="integrations/ue5/export_vfx_snapshot.py -- --content-path /Game/VFX --out Saved/vfx_current.json"
   ```
   未安装 UE5 时可执行离线自检：
   ```powershell
   python integrations/ue5/export_vfx_snapshot.py --self-test --out artifacts/ue5_selftest.json
   ```
2. **本地贴图目录或单张贴图文件**：直接指向包含 `.png`、`.tga`、`.dds`、`.jpg`、`.bmp` 的文件夹或文件（自动解析二进制文件头宽高；若目录内附带 `vfx_links.json` 则自动合并材质引用拓扑）。
3. **内置练习资源包 ID**：如 `Ember`、`Frost`、`Gale`、`Ripple`。

## 2. 通用 CLI 调用（供终端、CI 与 Agent Skill 直接执行）

```powershell
# 直接读取本地贴图文件或文件夹像素尺寸并核对平台上限
python -m backend.cli inspect-textures path/to/textures --platform mobile

# 检查 UE5 导出快照或本地目录的全量阻断项（可输出 json 或 markdown）
python -m backend.cli audit artifacts/ue5_selftest.json --platform mobile
python -m backend.cli audit artifacts/ue5_selftest.json --platform pc --format markdown

# 对比前后两版快照，仅报本次新增阻断项
python -m backend.cli delta curr_snapshot.json --previous prev_snapshot.json --platform mobile

# 反查某张贴图（即使已缺失）影响哪些交付特效
python -m backend.cli impact artifacts/ue5_selftest.json --texture T_Fire_DeletedMask
```

## 3. 在 AI Agent 中直接调用

- **Workspace Skill（自动发现）**：仓库已内置 [.agents/skills/vfx-asset-audit/SKILL.md](../.agents/skills/vfx-asset-audit/SKILL.md)。支持 Agent Skills 规范的助手进入本工作区后会自动按需加载检查流程与静态/实机性能边界规则。
- **VS Code MCP Server**：仓库已内置 [.vscode/mcp.json](../.vscode/mcp.json)，在 VS Code 开启 MCP 支持后即可在 Agent 模式直接调用 `vfx_audit`、`vfx_delta`、`vfx_impact`、`vfx_inspect_textures` 四个只读工具。
- **其他 MCP 客户端（Antigravity `mcp_config.json` / Cursor / Claude Desktop）**：将以下配置加入客户端的 `mcpServers`：
  ```json
  {
    "mcpServers": {
      "vfx-copilot": {
        "command": "python",
        "args": ["-m", "backend.mcp_server"],
        "cwd": "C:/Users/86180/Desktop/VFX-Copilot"
      }
    }
  }
  ```
