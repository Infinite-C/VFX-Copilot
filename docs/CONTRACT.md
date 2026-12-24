# 首版接口与业务规则

本页描述**待实现的应用契约**。当前提供的 Python 参考工具可以独立执行，尚无 HTTP 服务。以下路由和字段供前后端同步实现。

## 1. 数据与判定

资源包包含 `display_name`、`previous`、`current`。每个快照的 `deliver` 是本次交付的特效根节点，`assets` 是 ID 到对象的映射。沿 `refs` 从引用方访问被引用方。纹理的 `width`、`height` 以像素为单位。

| 操作 | 输入 | 输出 |
|---|---|---|
| `audit(snapshot, platform)` | 快照与 mobile 或 pc | 去重排序的阻断项 |
| `delta(bundle, platform)` | 同一资源包的前后快照、同一平台 | 新版阻断集合减去旧版集合 |
| `impact(snapshot, texture)` | 当前快照与目标纹理 ID | 所有能到达该纹理的交付 FX |
| `explain_path(snapshot, root, target)` | 根节点与目标 ID | 一条实际存在的最短引用路径，建议新增 |

- 只有从交付根可达的引用才参与检查。维护 visited 集合防止成环。每个根节点独立计算可达性，以免遗漏共享材质的影响范围。
- 已引用的目标在清单中不存在，产生 `missing:ID`。缺失目标仍然是有效路径的最后一项。引用方存在与否、资源在包中是否未使用，需分别处理。
- 纹理的任一边严格超过 `policy.json` 规定的上限，产生 `oversize:ID`。本例移动端为 2048，PC 为 4096，恰好等于阈值时通过。不得把这些虚构阈值当成行业规范。
- 同一资源的同一问题只报一次，列全受影响的 FX。比较版本时以问题类型和资源 ID 为键。旧问题被修复后不出现在新增列表。
- 清单损坏、缺少必要字段、尺寸非正数等属于输入错误，应在调用工具前提示，不能以零问题返回。参考函数接收的是已验证的快照。
- 返回的证据路径逐边检查。最短路径并列时按资源 ID 排序决定顺序。若路径极多，可先展示每个根的一条最短路径，附受影响特效总数。

## 2. 请求与会话

| 方法与路径 | 约定 |
|---|---|
| `GET /api/health` | 服务、规则集、运行模式及模型是否可用，不返回密钥 |
| `GET /api/bundles` | 已注册资源包的 ID、显示名、可用版本，默认只提供开发包 |
| `POST /api/runs` | 提交任务，校验后响应 202 与 run_id，重复 request_id 不重复执行 |
| `GET /api/runs/{run_id}` | 查询当前状态，流中断时恢复结果 |
| `GET /api/runs/{run_id}/events` | 订阅按序排列的 SSE 任务事件，允许迟到的订阅者补取已发生事件 |
| `POST /api/runs/{run_id}/cancel` | 请求取消，重复取消无副作用 |
| `GET /api/runs/{run_id}/report` | 已完成的检查可导出 Markdown 格式的报告，未完成时返回 409 |

示例请求如下。用户已选择资源包，平台可由本轮明确选择、问题内容或上一轮合法状态提供。按钮操作可传 action，普通提问留空。

```json
{
  "request_id": "demo-001",
  "session_id": "demo-session",
  "bundle": "Ember",
  "platform": "mobile",
  "question": "余烬改动后，手游包发版前还有哪些资源规则没通过？",
  "action": null,
  "texture": null,
  "mode": "offline"
}
```

**会话策略**

1. 当前问题中明确提出的更改优先于旧会话状态。若同一轮的两个显式参数冲突，先问清楚再执行。切换资源包时清除旧纹理、旧路径与未完成追问。
2. 只保存完成该任务所需的结构化状态。缺少平台且两端结论不同，返回 ask_platform，保留待完成意图。用户仅回复“手游”时继续原任务。影响范围查询无需平台。
3. 若仅有资源清单却问帧耗时、掉帧归因或 GPU 实测收益，返回 need_profile。建议采集的字段包括平台、设备、测试场景、版本号、同场景前后帧耗时及相关分析记录。
4. 模糊指代涉及多项资源时，展示候选供用户选择。工具执行前验证资源属于当前包或引用集合。拒绝任意文件路径和未知工具，不根据用户文本执行系统命令。
5. 只读工具执行失败时显式报错。对相同状态、同一工具和同一参数的无效重复调用及时停止，避免无限重试。建议单次最多 3 次工具调用、1 次可重试的临时故障重试。

## 3. 结构化结果

以下是完整的移动端样例。结果按 ID 去重，证据按根节点展开。模型可补充便于理解的建议，但不能替换原始证据。

```json
{
  "run_id": "demo-run-1",
  "state": "completed",
  "action": "audit",
  "bundle": "Ember",
  "platform": "mobile",
  "items": ["missing:T_Ember_Core", "oversize:T_Ember_Trail"],
  "evidence": [
    {
      "item": "missing:T_Ember_Core",
      "paths": [
        ["FX_Ember_Burst", "M_Ember_Main", "T_Ember_Core"],
        ["FX_Ember_Loop", "M_Ember_Main", "T_Ember_Core"]
      ]
    },
    {
      "item": "oversize:T_Ember_Trail",
      "width": 2048,
      "height": 4096,
      "limit_px": 2048,
      "paths": [["FX_Ember_Loop", "M_Ember_Trail", "T_Ember_Trail"]]
    }
  ],
  "summary": "发现 2 个阻断项，涉及 2 个特效。",
  "mode": "offline"
}
```

`impact` 的 items 只含 FX ID。两种追问的 items 为空数组，summary 给出下一步，不能渲染成绿色的检查通过。离线判分只提取 `id, action, items`，其中 id 由评测器关联，不发给模型。

## 4. 流式事件与异常

事件最小字段为 run_id、seq、type、payload。seq 在同一任务内严格递增。正常顺序为 accepted → planned → tool_started → tool_finished → completed。多个工具可重复中间两步。允许以 clarification、failed、cancelled 结束，且同一 run_id 只有一个终态。追问结束本次请求，用户补充后按同一 session_id 创建新请求。

- 订阅断开时保留最近事件，重连按序号去重，必要时查询任务状态。断线不应重新调用模型。取消后丢弃迟到的旧结果，避免覆盖新任务。
- 缺失资源包或未知任务返回 404，非法参数返回 422，重复 ID 携带不同请求返回 409。失败事件给出可读说明、错误码、是否可重试和请求 ID。
- 区分工具异常、超时、未配置模型和输入错误。用户可主动切回离线模式。模型不可用时不能静默伪造成功。
- 日志记录动作、请求 ID、工具名、耗时、状态、错误码、模型调用次数及可获取的 token 用量。缺失用量记 null。不得记录密钥、原始模型隐藏推理或完整私有文件。
- 资源只读。缓存键至少包含资源包、快照内容摘要、规则版本、动作及参数。模拟模式用临时目录保存报告，不覆盖输入。
