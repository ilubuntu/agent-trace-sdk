# Agent Trace SDK

在本机实时查看 **OpenCode、Claude Code 和 Codex** 的执行轨迹。按会话回看每轮交互，查看模型耗时、Token 用量、工具参数和执行结果。

[CLI 接入](#cli-接入) · [Python 接入](#python-接入) · [实现原理](#实现原理) · [Trace 2.0 示例](examples/trace.json)

![示例时间线中，npm run build 返回 127，右侧详情显示找不到 tsc](docs/images/trace-content.png)

上图中，点击失败的 `npm run build` 就能看到退出码 `127` 和报错 `tsc: command not found`。需要进一步排查时，点击「分析此调用」，预览并确认后将相关轨迹发送给你配置的诊断模型。

> **轨迹默认不脱敏。** 命令、路径和输出中可能含有密钥或私有代码。分享文件或发送诊断前请检查内容。[采集范围与隐私](docs/usage.md#内容摘要与隐私)

## 安装

需要 Python 3.10+，CLI 支持 macOS 和 Linux。在 SDK 仓库根目录执行一次。

```bash
uv venv
source .venv/bin/activate
uv pip install .
```

新开终端时，在 SDK 目录重新执行 `source .venv/bin/activate` 即可。[使用 pip 安装](docs/usage.md#安装)

## CLI 接入

切换到**要观测的项目根目录**，按使用的 Agent 选择一条初始化命令。每个项目只需为对应引擎配置一次。

| Agent | 初始化命令 | 生效方式 |
| --- | --- | --- |
| OpenCode | `agent-trace init --agent opencode` | 重启 OpenCode 加载项目插件 |
| Claude Code | `agent-trace init --agent claude-code` | 允许项目 Hooks，开启新会话 |
| Codex | `agent-trace init --agent codex` | 信任项目，在 `/hooks` 或桌面端核对并批准 Hook |

在同一项目执行 `agent-trace live`，打开 [本机查看器](http://127.0.0.1:60628/)。在另一终端照常启动 Agent 并提交任务。

插件或 Hook 负责采集，`live` 负责展示。两者启动顺序不限。只看终端可以用 `agent-trace tail --follow`。[排查与卸载](docs/usage.md#3-检查接入或卸载)

## Python 接入

已有 Agent 事件流时，把原生事件字典交给 SDK。默认在进程内处理，无需启动查看器。

```python
from agent_trace import TraceSDK

def observe(events):
    with TraceSDK(project="demo") as sdk:
        sdk.on_change(lambda change: print(change.type, change.data))
        for event in events:
            sdk.ingest("codex", event)
        sdk.flush()
        return sdk.snapshot()
```

运行 `python examples/observe.py` 可离线体验一次工具调用从 `running` 变为 `succeeded`。[事件订阅与 Python API](docs/usage.md#代码接入)

## 实现原理

![项目插件或 Hook 通过 SQLite 队列记录轨迹，Python 接口使用内存队列。两条路径共用引擎适配器和状态归并逻辑。](docs/images/architecture.svg)

同一次工具调用的开始和结束事件按 ID 合并，页面在原行更新耗时、结果和退出码。缺少明确结果时显示「已结束」，成败未知。[实现细节与本机接口](docs/internals.md)

## 导出与诊断

- **导出**　点击时间线右侧的「导出」，选择本轮或整个会话。Trace 2.0 按 `session_id` 组织多轮 `turns[]`，每轮用 `spans[]` 记录模型、工具和回复等步骤。[字段定义与导出命令](docs/trace-format.md) · [完整 JSON](examples/trace.json)
- **诊断**　在「模型设置」填写独立的 Base URL、模型名和 API Key，可分析单次工具调用、一轮交互或整个会话。[配置与诊断示例](docs/usage.md#ai-诊断)

[时间线与计时规则](docs/usage.md#如何解读轨迹) · [测试与验证](VALIDATION.md)
