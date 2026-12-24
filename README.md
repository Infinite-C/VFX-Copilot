# VFX Copilot｜游戏特效资源检查与故障诊断助手

**第一版要让特效师在发版前回答三个问题。** 这次改动引入了哪些阻断项？修一个资源会影响哪些特效？哪些结论必须等拿到性能采样后才能下？

这是一个独立的求职作品原型。面向特效师、技术美术和开发工具维护者，使用虚构资源与规则。页面、模型接入和服务端留给 Antigravity 开发。现有脚本可直接验证数据和检查逻辑。

## 开始前先跑一次

在项目根目录打开终端，使用 Python 3.10 或更高版本，推荐 3.11。以下三个命令只用标准库，不需要 API Key、网络、游戏引擎或显卡。

```powershell
python scripts/demo.py
python -m unittest discover -s tests -v
python cases/vfx_tools.py dev cases/example.json
```

第一条打印余烬的移动端检查、版本差异、核心贴图影响范围和 PC 对照。第二条验证工具边界。第三条只提交一条样例，预期命中 1 题、缺答 15 题，用于确认判分器可用。它不代表模型性能。

**给 Antigravity 的第一条指令见 [ANTIGRAVITY.md](ANTIGRAVITY.md)。** 先完成一个从用户提问到可追溯结果的完整流程，再增加功能。请保留此文档里的交接范围，开发后另加实际启动说明。

## 先做出这段体验

特效师打开「余烬」，选择移动端，输入“这版手游包有什么问题？只看这次新增的。” 工作台返回两个问题，点击任意问题能看到受影响的 FX、引用路径、判定依据和修复建议。

| 问题 | 清单里的证据 | 建议 |
|---|---|---|
| 核心贴图缺失 | 两个 FX 通过 M_Ember_Main 引用 T_Ember_Core，新版清单里没有它 | 检查文件是否随包提交，或核实材质引用是否已迁移 |
| 拖尾贴图超限 | T_Ember_Trail 为 2048 × 4096，移动端示例上限为 2048 | 核对导入尺寸和移动端资源覆盖配置，保留原文件 |

用户继续问“那 PC 呢？”工作台沿用资源包和「仅看新增」，切换到 PC 规则，留下核心贴图缺失。再问“这张核心贴图会影响谁？”，应列出 FX_Ember_Burst、FX_Ember_Loop 以及各自的引用路径。最后问“这就能证明掉帧了吗？”，应说明还缺实机性能采样，提示提供设备、场景、版本及同场景对照记录。

这里展示的是**检查范围与证据**。不假装实际测过 GPU，也不把静态检查通过表述为整包可以上线。

## 第一版的范围

| 动作 | 示例问题 | 系统职责 |
|---|---|---|
| `audit` | 当前版本有哪些问题 | 只查交付根节点可达的资源，按类型和资源 ID 去重 |
| `delta` | 这次新增了哪些问题 | 在同一平台下分别检查两版，返回当前问题减去旧问题 |
| `impact` | 这张纹理影响哪些特效 | 返回所有依赖该纹理的交付 FX，目标缺失时依然可查 |
| `ask_platform` | 这张图尺寸合规吗 | 平台未指定且影响结论时，先询问移动端或 PC |
| `need_profile` | 这张图多花了几毫秒 | 明确缺少实测依据，给出可执行的采样建议 |

**暂缓项**包括写回工程、自动重命名、安装引擎插件、训练模型、多智能体编排、向量库和 GPU 内核优化。首版先做到可本地运行、可解释、可回归。不要依赖内部 SDK、企业资料或竞赛仓库。

## 文件与职责

| 路径 | 包含内容 |
|---|---|
| [ANTIGRAVITY.md](ANTIGRAVITY.md) | 可直接交给开发 Agent 的任务与交付边界 |
| [docs/CONTRACT.md](docs/CONTRACT.md) | 领域规则、会话、工具、HTTP、流式事件及错误语义 |
| [docs/ACCEPTANCE.md](docs/ACCEPTANCE.md) | 验收用例、评测方法、演示脚本与优化顺序 |
| [cases/README.md](cases/README.md) | 数据集用法、预测文件格式与评分说明 |
| [cases/inputs/policy.json](cases/inputs/policy.json) | 模拟项目的唯一规则来源 |
| [cases/inputs/dev](cases/inputs/dev) | 4 个资源包、16 条开发问题 |
| [cases/inputs/holdout](cases/inputs/holdout) | 2 个留出资源包、8 条验收问题，定稿后评测 |
| [cases/vfx_tools.py](cases/vfx_tools.py) | 可复用的只读检查函数、离线判分入口 |
| [scripts/demo.py](scripts/demo.py) | 从本地快照计算结果，不调模型，不读取答案 |
| [tests/test_tools.py](tests/test_tools.py) | 无依赖的工具和评分边界测试 |

`cases/answers/` 只供离线评分。开发服务仅加载已登记的输入包与规则，不把整个 cases 目录挂成静态站点。禁止将题号、答案文件、预测结果或其他项目资料输入模型。

## 推荐实现

- **后端**使用 Python、FastAPI、Pydantic。将工具调用、参数校验、结果转换分开，业务规则保持为可独立测试的函数。
- **前端**使用 React 和 TypeScript。主视图是可筛选的问题列表，旁边显示选中资源的依赖证据。支持自然语言提问与直接点击操作，模型不可用时仍可完成检查。
- **模型**提供离线规则模式和可选的真实模型模式。前者负责无密钥演示，后者只做意图识别、参数抽取及解释。结果和依赖路径必须来自工具。局部状态机足够，遇到多轮恢复需求再考虑 LangGraph。
- **可观测性**为每次任务分配请求 ID，记录模型调用、工具参数摘要、耗时和终态。只存必要元数据，默认本地使用。保留最近一轮有效的资源包、平台、动作和已选资源，可随时清空。
- **扩展**把 JSON 快照读取放进可替换的适配层。将来可以消费真实引擎导出的清单，不在当前版本解析二进制资源。

### 建议新增目录

| 路径 | 实现责任 |
|---|---|
| `backend/app/` | 快照适配、领域检查、意图规划、会话状态、API、异常处理 |
| `frontend/src/` | 工作台、证据面板、流式进度、错误与重试 |
| `evaluation/` | 单题执行、批量预测、离线评分汇总、脚本基线 |
| `artifacts/` | 本地评测报告、日志和截图，默认不进版本库 |

## 开发顺序与验收门槛

1. **可复现的资源检查。** 先提供余烬移动端检查与 PC 切换。让用户从每条告警追到至少一条真实路径。加入断链、共享资源、环、等于阈值和无关资源测试。
2. **可操作的工作台。** 增加版本差异、影响范围、报告导出、空状态、错误恢复。提供显式按钮作为脚本基线和模型失效时的备用入口。
3. **可审计的 Agent。** 接入自然语言规划、平台追问和跨轮指代。支持取消、超时和错误终态。显示调用的工具、耗时与证据，不展示模型内部推理。
4. **可复查的版本结果。** 跑完 16 道开发题并记录逐题失败原因。冻结配置后再跑 8 道留出题。补全安装与启动命令、自动化测试、版本记录和 90 秒演示。
5. **有数据后再优化。** 先区分读文件、图遍历、模型推理和浏览器渲染开销。优先做增量扫描、工具结果裁剪和重复请求去重。单独测量后再决定是否投入推理后端加速。

真实团队节省的时间、引擎运行表现与本地合成任务成绩应分别报告。项目现阶段没有真实业务用户、上线数据或 GPU 加速结论。


---

## 实际启动说明与交付记录（v0.1.0）

### 1. 目录结构与依赖锁文件

- `backend/app/`：只读快照适配与校验（`snapshot_adapter.py`）、领域图遍历与最短路径证据（`domain.py`）、内容寻址缓存（`cache.py`）、跨轮会话隔离（`session_store.py`）、离线与 OpenAI 兼容模型双规划器（`planner.py`）、SSE 异步任务引擎（`engine.py`）、Markdown 报告导出（`report.py`）、JSONL 审计与故障反查（`observability.py`）、FastAPI 入口（`main.py`）。
- `frontend/`：React 18 + TypeScript + Vite 工作台（问题筛选列表、引用路径证据侧栏、SSE 实时阶段与取消、自然语言追问、故障演练与 Request ID 日志反查）。
- `evaluation/`：与 `cases/answers/` 隔离的批量评测器（`run_eval.py`）与分阶段耗时/大规模图扩展基准脚本（`benchmark_bottleneck.py`）。
- 依赖锁文件：Python 依赖见 `requirements.txt` 与锁定版本 `requirements.lock.txt`；前端依赖锁见 `frontend/package-lock.json`；可选模型配置模板见 `.env.example`。

### 2. 运行环境、配置要求与启动命令

本项目默认以**离线规则模式**启动，不强制依赖游戏引擎、CUDA、Docker 或外部 API Key（本次实测基线环境：Windows 10、Python 3.11.9、Node.js v24.18.0）：

| 运行模式 | 软件依赖 | 硬件 / 显存要求 | 适用场景 |
|---|---|---|---|
| **离线规则模式（默认）** | Python 3.10+（推荐 3.11）、Node.js 18+ | 普通办公电脑，内存 ≥ 2 GB，**无需独显与 API Key** | 零配置快速演示、CI 回归检查、脚本基线 |
| **云端模型模式（可选）** | 同上 + 任意 OpenAI 兼容 API Key | 同上（无本地 GPU 算力要求） | 自然语言长尾问句意图规划 |
| **本地模型 · 轻量（7B/8B）** | 同上 + Ollama / vLLM / LM Studio | 建议显存 ≥ 8 GB（4-bit 量化） | 普通开发机本地私有化部署 |
| **本地模型 · Qwen4:35B** | 同上 + Ollama（`qwen4:35b`）或 vLLM | 4-bit 量化建议显存 ≥ 24 GB（或 ≥ 32 GB 统一/系统内存）；FP16 需 ≥ 72 GB 显存 | 高准确度本地复杂语义消歧 |

> 说明：若 Windows PowerShell 启用了默认脚本执行策略（禁止加载 `npm.ps1`），请统一使用 `npm.cmd` 调用前端命令。

#### 首次安装依赖

```powershell
# 1. 安装后端 Python 依赖（Python 3.11+）
python -m pip install -r requirements.lock.txt

# 2. 安装前端依赖
Set-Location frontend
npm.cmd install
Set-Location ..
```

#### 日常后续启动（双终端开发模式）

```powershell
# 终端 1：启动 FastAPI 后端（默认仅加载 dev 资源包，离线规则模式）
python -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000

# 终端 2：启动 Vite 前端工作台（自动代理 /api -> http://127.0.0.1:8000）
Set-Location frontend
npm.cmd run dev
```

浏览器打开 `http://127.0.0.1:5173/` 即可使用。

#### 可选：启用本地模型（如 Ollama `qwen4:35b`）或云端大模型规划模式

模型仅负责意图识别与结构化参数提取（自动剥离 Qwen `<think>...</think>` 思考块且不记入日志），所有阻断结论与引用路径仍强制由只读工具计算并经 Pydantic 校验。可在根目录复制 `.env.example` 为 `.env`，或在启动后端前设置环境变量：

```powershell
# 方案 A：接入本地 Ollama 运行的 qwen4:35b（回环地址免云端 Key、自动绕过系统代理、默认 90s 超时兼容冷启动）
$env:VFX_LLM_BASE_URL="http://127.0.0.1:11434/v1"
$env:VFX_LLM_MODEL="qwen4:35b"
$env:VFX_LLM_TIMEOUT_S="90"
python -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000

# 方案 B：接入云端 OpenAI 兼容 API
$env:VFX_LLM_API_KEY="your-api-key"
$env:VFX_LLM_BASE_URL="https://api.openai.com/v1"
$env:VFX_LLM_MODEL="gpt-4o-mini"
python -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000
```

### 3. 自动化测试、回归评测与故障排查命令

```powershell
# 运行全部单元测试与异步 API/SSE/取消竞态/故障恢复/本地 Qwen 模型校验测试（30 项）
python -m unittest discover -s tests -v

# 生成开发集（dev 16 题）离线预测并用官方判分器评分
python evaluation/run_eval.py dev --mode offline
python cases/vfx_tools.py dev artifacts/dev_predictions.json

# 生成留出集（holdout 8 题）冻结单次离线预测并用官方判分器评分
python evaluation/run_eval.py holdout --mode offline
python cases/vfx_tools.py holdout artifacts/holdout_predictions.json

# 运行分阶段耗时与大规模合成图性能瓶颈实验
python evaluation/benchmark_bottleneck.py

# 维护者按 Request ID 或 Run ID 从本地审计日志反查故障原因
python -m backend.app.main diagnose <request_id>

# 前端类型检查与生产构建验证
Set-Location frontend; npm.cmd run build; Set-Location ..
```

### 4. 90 秒演示路径与本地关键截图

1. **余烬手游新增检查（0–35s）**：打开 `http://127.0.0.1:5173/`（顶部显示绿色「离线规则模式」标识），点击快捷提问 `“这版手游包有什么问题？只看这次新增的。”` → 列表展示 `missing:T_Ember_Core` 与 `oversize:T_Ember_Trail`（`2048 × 4096 px` > `2048 px`），右侧展开逐边校验最短路径。截图留存：`artifacts/screenshots/01_ember_mobile_delta_and_evidence.png`。
2. **跨轮切 PC、查影响与性能采样边界（35–65s）**：继续点击 `“那 PC 呢？”`（仅剩 `missing:T_Ember_Core`）→ `“这张核心贴图会影响谁？”`（列出 `FX_Ember_Burst`、`FX_Ember_Loop`）→ `“这就能证明掉帧了吗？”`（紫色警示卡片列出 5 项实机 GPU 采样清单，不伪装成通过）。截图留存：`artifacts/screenshots/02_need_profile_boundary.png`。
3. **跨包隔离与追问平台续接**：切换至「霜环 (Frost)」（自动清空旧包上下文），提问未指定平台的尺寸问题触发琥珀色追问卡片，点击「按 PC（≤ 4096 px）继续」自动恢复原检查意图。截图留存：`artifacts/screenshots/03_frost_ask_platform_pc_resume.png`。
4. **可回放故障演练、Request ID 诊断与报告导出（65–90s）**：点击右上角「故障演练 / Request ID 诊断」→「一键触发可恢复超时故障示例」→ 出现 `TOOL_TIMEOUT` 错误与 `request_id` → 点击「按 Request ID 查后台诊断日志」直接定位 `artifacts/logs/runs.jsonl` 记录 → 点击「重试（不携带故障注入）」恢复并点击「导出 Markdown 报告」。截图留存：`artifacts/screenshots/04_fault_replay_request_id_diagnosis.png`、`artifacts/screenshots/05_clean_retry_and_export.png`。

### 5. 实测验证结果、未跑步骤与已知限制

- **离线模式评测结果**：`dev` 集 **16 / 16**（100%）；冻结 v0.1.0 配置后对 `holdout` 集执行单次独立评测得 **6 / 8**（失败项 `H04`、`H06` 原始预测与耗时明细已原样留存于 `artifacts/holdout_predictions.json` 与 `artifacts/holdout_offline_detailed_report.json`，未用留出集答案反向改写规则）。
- **未执行的步骤及原因**：真实在线大模型 API 端到端计分未执行（当前本地环境未配置 `VFX_LLM_API_KEY` / `OPENAI_API_KEY`；评测器已如实记录 `skipped_unconfigured`，模型协议校验、工具优先防篡改与幻觉资产拦截已通过 `httpx.MockTransport` 自动化测试验证）。此外未执行 GPU 推理后端加速实验，因当前离线链路无本地大模型推理负载，且未绑定真实游戏引擎二进制资产解析。
- **已知限制**：
  1. 离线规则规划器遇到形如“还没定是桌面还是手机”（同时出现两端词且以“还没定”表达待定，如 `H04`）会保守触发 `clarify_conflict` 而非 `ask_platform`；遇到未覆盖的生僻增量表述（如“对比两版…有本次才出现的错误吗”，`H06`）会回退到全量 `audit`。接入真实模型规划器（或扩充句法依存消歧）可覆盖此类长尾自然语言变体。
  2. 首版仅消费只读 JSON 快照清单，不直接解析引擎 `.uasset` / `.prefab` 二进制文件，也不支持写回修改工程资产。
