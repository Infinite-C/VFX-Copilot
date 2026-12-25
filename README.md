# VFX Copilot · 游戏特效资源检查助手

**发版前，哪些贴图出了问题，改动会影响哪些特效？** 在工作台选择资源包和目标平台，就能对比两版清单，筛出新增问题，沿特效、材质和贴图的引用关系定位原因。

下面是「余烬」手游包的一次增量检查。核心贴图缺失，两个特效都在使用它。左侧清单只报一次，右侧保留两条引用链，方便特效师逐条核对。

![手游版新增两个问题，右侧展示从两个交付特效经材质到缺失贴图的最短引用链](docs/images/ember-delta.png)

**使用范围**　示例基于虚构的 JSON 资源快照和平台规则。工作台只读，不直接解析引擎二进制资产，也不会写回工程。静态检查可以发现缺失和尺寸超限，判断实际掉帧原因仍需采样。

## 用四次提问体验工作台

选择「余烬（Ember）」和「移动端」，保持默认的离线规则模式。

| 提问 | 如何核对结果 |
| --- | --- |
| 这版手游包有什么问题？只看这次新增的。 | 核心贴图 `T_Ember_Core` 缺失。拖尾贴图 `T_Ember_Trail` 长边为 4096 px，超过示例手游上限 2048 px。 |
| 那 PC 呢？ | 沿用增量检查。PC 上限为 4096 px，拖尾贴图刚好达标，只剩核心贴图缺失。 |
| 这张核心贴图会影响谁？ | 找到 `FX_Ember_Burst` 和 `FX_Ember_Loop`。即使贴图已缺失，也能从引用关系找到使用方。 |
| 这就能证明掉帧了吗？ | 返回需要补充的实机采样信息，保留静态检查结论。 |

检查结果可导出为 Markdown 报告。切换到「霜环（Frost）」后，若没有指定平台且两个平台的判断不同，工作台会先询问平台，再继续原检查。

## 快速开始

只想看样例结果时，在仓库根目录使用 Python 运行以下命令。脚本直接读取[余烬快照](cases/inputs/dev/Ember.json)，无需安装第三方依赖，也不会调用模型。

```powershell
python scripts/demo.py
```

### 启动网页

推荐使用 Python 3.11 和 Node.js 18 或更高版本。以下命令适用于 Windows PowerShell，两个终端都从仓库根目录开始。首次安装需要联网，后续启动可跳过安装步骤。

**终端一 · FastAPI 服务**

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock.txt
.\.venv\Scripts\python.exe -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000
```

**终端二 · React 工作台**

```powershell
Set-Location frontend
npm.cmd ci
npm.cmd run dev
```

打开 [本地工作台](http://127.0.0.1:5173/)。接口说明见运行中的 [FastAPI 文档](http://127.0.0.1:8000/docs)。

### 规划模式与配置

| 模式 | 运行条件 | 适用场景 |
| --- | --- | --- |
| 离线规则（默认） | 普通电脑，无需独显、模型密钥或游戏引擎 | 快速检查和回归测试 |
| 本地模型 | Ollama、vLLM 或 LM Studio 提供的 OpenAI 兼容接口 | 在本地解析自然语言 |
| 云端模型 | 兼容接口、模型名和后端密钥 | 使用允许外发的输入验证意图识别 |

本地推理的内存预算取决于量化方式、上下文长度和并发量。可先按 4-bit 量化的 7B/8B 模型约 8 GB 显存、35B 模型约 24 GB 显存或 32 GB 统一内存估算。35B 模型使用 FP16 时可从 72 GB 显存起评估。以上为容量估算，实际配置以部署环境为准。

<details>
<summary>配置本地或云端模型</summary>

可复制 [.env.example](.env.example) 为项目根目录下的 `.env`。进程环境变量优先于文件配置。修改后重启后端，并在工作台选择模型模式。

本地示例沿用项目中的 `qwen4:35b` 配置名，请替换为本机已安装的模型标签。显式配置回环地址时无需云端密钥。本地接口默认超时 90 秒。

```powershell
$env:VFX_LLM_BASE_URL="http://127.0.0.1:11434/v1"
$env:VFX_LLM_MODEL="qwen4:35b"
$env:VFX_LLM_TIMEOUT_S="90"
```

云端模式在后端设置 `VFX_LLM_BASE_URL`、`VFX_LLM_MODEL` 和 `VFX_LLM_API_KEY`。不要将密钥写入前端或提交到仓库。只使用允许发送给所选服务的内容。

</details>

## 从提问到可核对的结论

1. [规划器](backend/app/planner.py)用离线规则或模型提取意图和参数。[会话管理](backend/app/session_store.py)记录当前资源包、平台和选中对象，切换资源包时隔离旧指代。
2. [快照适配器](backend/app/snapshot_adapter.py)校验输入。[检查工具](backend/app/domain.py)从交付特效出发，按[平台规则](cases/inputs/policy.json)检查可达资源。增量为同一平台下本版问题集合减去上一版问题集合。
3. 对每个受影响的特效，用广度优先搜索（BFS）还原最短引用链，逐边校验。共享资源按问题类型和资源 ID 去重，环形引用通过访问记录终止遍历。
4. [任务引擎](backend/app/engine.py)通过 SSE 推送进度。[前端](frontend/src/App.tsx)支持按事件序号恢复、取消与重试。模型负责规划，问题清单与引用路径由只读工具计算。

### 演练一次故障

打开工具栏的「诊断」，点击「注入一次超时」。用请求 ID 查看日志，确认失败阶段，再去掉故障注入重试。也可以在仓库根目录用下面的命令查询，将 `req-example` 换成实际请求 ID 或运行 ID。

```powershell
.\.venv\Scripts\python.exe -m backend.app.main diagnose req-example
```

![工具超时后，按请求 ID 在工作台查找对应诊断记录](docs/images/timeout-diagnosis.png)

## 测试与已知限制

| 验证范围 | 结果 | 说明 |
| --- | --- | --- |
| 后端自动化测试 | 34 项通过 | 覆盖图遍历、真实贴图头解析、UE5 导出、CLI/MCP、接口、SSE、取消与故障恢复 |
| 离线规则 · 开发集 | 16 / 16 | 自建模拟任务，用于回归 |
| 离线规则 · 留出集 | 6 / 8 | v0.1.0 冻结配置后的首次评测 |
| 真实模型端到端评测 | 暂无实测分数 | 模拟响应测试仅验证协议、参数和异常处理 |

离线规则的两个已知误判分别是把「桌面还是手机还没定」判成平台冲突，以及把间接询问「两版对比后本次才出现的问题」判成全量检查。样本量有限，成绩仅适用于这组模拟任务。

<details>
<summary>复现测试、评分与前端构建</summary>

在仓库根目录使用未设置模型环境变量的终端执行测试。环境变量会覆盖测试传入的模型配置，空字符串也会生效。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe evaluation/run_eval.py dev --mode offline
.\.venv\Scripts\python.exe cases/vfx_tools.py dev artifacts/dev_offline_predictions.json
```

留出集复核前先保存已有结果并冻结配置。真实模型评测使用 `--mode llm`，确认本轮状态为 `completed` 后再计分。

```powershell
.\.venv\Scripts\python.exe evaluation/run_eval.py holdout --mode offline
.\.venv\Scripts\python.exe cases/vfx_tools.py holdout artifacts/holdout_offline_predictions.json
.\.venv\Scripts\python.exe evaluation/benchmark_bottleneck.py
Set-Location frontend
npm.cmd run build
```

合成图脚本中的完整证据构建与候选路径搜索计时范围不同，不能据此推算工作台端到端加速倍数。

</details>

[UE5 / CLI Skill / MCP 接入](integrations/README.md) · [任务与评分](cases/README.md) · [验收用例](docs/ACCEPTANCE.md) · [接口实现](backend/app/main.py) · [初版需求与开发交接记录](https://github.com/Infinite-C/VFX-Copilot/blob/8d676978ea1e220193c539fd1a4d08167da1302c/README.md)
