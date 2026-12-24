# 特效资源发布前检查 · Agent 练习集

这是一套自建的模拟任务，用来验证工具选择、资源检查和信息不足时的处理。所有资源 ID、阈值、提问均为虚构。数据只含元信息，没有游戏素材、企业数据、比赛代码或实际 GPU 采样。可以在普通电脑上运行。

## 从第一题开始

打开 inputs/dev/tasks.json 的 D01。读取 inputs/dev/Ember.json 和 inputs/policy.json。当前版本的核心纹理缺失，拖尾纹理长边为 4096，超过移动端 2048 的示例上限。两个特效引用同一张缺失纹理，因此只报告一次。D01 的预期输出见 example.json。

在解压目录里用 Python 3.10 或更新版本运行。无第三方依赖。

```sh
python vfx_tools.py dev example.json
```

示例只答 D01，预期 correct=1、total=16、missing 有 15 项。将模型输出汇总成同格式的 JSON 数组，再替换 example.json。最终验收用 python vfx_tools.py holdout predictions.json。

## 输入和输出

- dev 有四个资源包、16 题。holdout 有两个独立资源包、8 题。按资源包分组，任务类型和依赖结构相似，适合功能回归。保留集只在定稿时使用。
- 传入用户问题、对应资源包和规则。只让模型访问 inputs，不提供 answers、题号的顺序信息或评测脚本。题号只由评测程序关联。可打乱任务顺序，逐题清空会话。
- 每条输出包含 id、action 和 items。items 是无重复字符串数组，大小写敏感，顺序任意。额外解释字段不参与评分。缺答计错。重复或陌生 ID 会被拒绝。
- audit 检查当前全部阻断项。delta 只列本次新增问题。这两类的 items 使用 missing:T_... 或 oversize:T_...。impact 返回依赖该纹理的全部 FX ID。
- ask_platform 代表需要追问目标平台。need_profile 代表需要运行时性能采样。两类都返回空数组，实际界面应向用户说明需要补充什么。静态清单不能证明 GPU 帧耗时。
- 对话层可以使用 vfx_tools.py 内的 audit(snapshot, platform)、delta(bundle, platform)、impact(snapshot, texture)。snapshot 为资源包中的 current 或 previous，platform 为 mobile 或 pc。把真实参数和调用结果留在日志里。资源包只读。

## 对照实验

1. 让模型直接查看同一份资源清单并回答，保存逐题输出。
2. 保持模型和题目不变，让 Agent 调用只读工具，展示结果和依赖路径。在同一批题上记录完全匹配数、误报、漏报、请求次数、输入与输出 token、端到端耗时。
3. 对需要工具的任务，再和直接操作检查脚本的方式比较。记录从用户提问到确认问题的时间和手动操作次数。模拟任务分数与真实团队节省工时分别报告。
4. 需要评估推理后端时，冻结已脱敏的请求序列、模型、硬件、解码参数和并发数。先预热，再交替测量不同配置。记录首次响应、总耗时、显存和输出正确性。不要把减少请求次数的收益归到 GPU 算子。

本套件只提供模拟资源、参考工具和判分器，未接入模型、引擎或前端。它不评判文字解释质量、工具执行过程及真实项目上线风险。
