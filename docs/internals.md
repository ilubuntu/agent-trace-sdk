# 实现原理与本机接口

[返回首页](../README.md)

![两种接入方式共用事件解析和状态归并逻辑](images/architecture.svg)

## 一次工具调用如何更新到时间线

以 `npm run build` 为例，Agent 仍负责执行命令。SDK 根据调用 ID 把开始和结束事件合并到同一个节点。

1. **接收事件**。Python 应用通过 [TraceSDK](../src/agent_trace/core.py) 转交或订阅原生事件。CLI 接入时，项目插件或 Hook 将选定字段交给 [relay](../src/agent_trace/relay.py)。
2. **解析与排队**。两条路径都调用 `native.decode`，由引擎适配器提取标准字段并限制文本长度。Python 将记录放进进程内队列，CLI 写入项目的 `queue.db`。
3. **更新状态**。`Reducer.apply` 按会话、轮次和调用标识关联事件。开始时创建 `running` 节点，结束时用同一个 `span_id` 更新版本、耗时和结果。例如收到退出码 127 时标记为 `failed`。只有结束信号、无法判定成败时保留 `finished`。
4. **通知订阅者**。Python 应用通过 `on_change` 收到 `span.upsert`。CLI 的 `Receiver` 把变化和快照写入 `state.db`，网页先读取快照，再用 SSE 接收增量。关闭网页不影响 Agent 执行。
5. **按需导出或诊断**。[导出模块](../src/agent_trace/export.py) 从快照生成 [Trace 2.0](trace-format.md)。网页发起[诊断](usage.md#ai-诊断)时，[分析模块](../src/agent_trace/analysis.py) 先生成预览，用户确认后才发送轨迹。

## 本机数据与读取协议

本机状态位于 `~/.agent-trace/<项目路径摘要>/`。可在安装和查看前统一设置 `AGENT_TRACE_HOME`。目录仅限当前用户，跨进程写入通过 SQLite WAL 队列，Unix 域套接字负责唤醒接收端。套接字不可用时回退短轮询。队列默认上限 32 MiB，发生可检测的丢失时记录 `capture.gap`。接收端在事件日志、节点快照和变更记录提交后才确认队列。启动时清理超过 7 天的事件日志并按需重建视图。运行中内存保留当前实例已接收的轨迹，长驻进程需关注内存。

查看器仅监听 `127.0.0.1`，并检查浏览器请求的来源。能连接该端口的本机进程可以读取轨迹，包括已采集的内容摘要。本机进程也可构造删除请求，请在可信环境中运行。

| 接口 | 返回 |
|---|---|
| `GET /v1/projects/{项目摘要}/traces?limit=100` | 列表与游标，下一页用 `before=next_before` |
| `GET /v1/projects/{项目摘要}/events?after=0` | 项目 SSE 增量 |
| `GET /v1/projects/{项目摘要}/export/trace/{交互摘要}` | 单轮 Trace 2.0 JSON |
| `GET /v1/projects/{项目摘要}/export/session/{会话摘要}` | 整个会话的 Trace 2.0 JSON |
| `GET /v1/traces/{id}/snapshot` | 任务树与一致性游标 |
| `GET /v1/traces/{id}/events?after=…` | 单任务 SSE 增量，断线后优先采用 `Last-Event-ID` |
| `GET /v1/spans/{id}` | 节点详情 |
| `DELETE /v1/projects/{项目摘要}/traces/{交互摘要}` | 删除单轮交互 |
| `DELETE /v1/projects/{项目摘要}/sessions/{会话摘要}` | 删除确认时的全部轮次 |

删除要求同源 Origin 和 JSON 请求体，内容为目标交互 ID 到版本号的映射。若轮次或版本变化，或有运行中的交互，返回 409。成功后清除对应快照、事件明细和变更记录，发送 `trace.deleted` 通知。保留短期删除标记，防止迟到事件恢复已删除的交互。

游标失效时收到 `stream.reset`，应关闭旧订阅并重新请求快照。Web API 不提供工具执行、审批或取消入口。

导出接口为 `GET /v1/projects/{项目摘要}/export/{trace或session}/{ID}`。分析接口为同源 `POST /v1/projects/{项目摘要}/analysis/{动作}`，动作包括 `settings`、`save`、`test`、`preview` 和 `analyze`。分析需要一次性预览令牌和显式确认。

## 代码结构

三个引擎都从 [engines](../src/agent_trace/engines/__init__.py) 注册。代码接入和 CLI 接入共用同一个引擎适配器。

| 引擎 | 入口 | 引擎专属逻辑 | 测试 |
| --- | --- | --- | --- |
| OpenCode | [opencode/adapter.py](../src/agent_trace/engines/opencode/adapter.py) | [插件模板](../src/agent_trace/engines/opencode/plugin.mjs)、消息片段、等待时间和工具事件 | [test_opencode.py](../tests/test_opencode.py) |
| Claude Code | [claude_code/adapter.py](../src/agent_trace/engines/claude_code/adapter.py) | Hook、流式事件、[消息块配对和去重](../src/agent_trace/engines/claude_code/blocks.py) | [test_claude_code.py](../tests/test_claude_code.py) |
| Codex | [codex/adapter.py](../src/agent_trace/engines/codex/adapter.py) | 项目范围过滤、模型请求、会话关闭、[当前轮次的结构化记录补读](../src/agent_trace/engines/codex/items.py) | [test_codex.py](../tests/test_codex.py) |

[native.py](../src/agent_trace/native.py) 按引擎分发事件。[base.py](../src/agent_trace/engines/base.py) 定义适配器接口和通用 Hook 处理逻辑，[facts.py](../src/agent_trace/facts.py) 提取允许记录的字段，[diagnostic.py](../src/agent_trace/diagnostic.py) 整理工具证据和错误分类。[state.py](../src/agent_trace/state.py) 将事件合并成轨迹，CLI 通过 [storage.py](../src/agent_trace/storage.py) 保存和回放轨迹。

## 测试与验证

```bash
python -m unittest discover -s tests -v
python tests/measure.py
```

安装后运行。自动测试使用临时目录和合成事件。Web 测试需要本机回环监听，受限时会显式跳过。插件执行测试和开销脚本需要 Node.js 22。`measure.py` 检查持续 5 秒的工具及 Hook 进程和插件回调耗时。已安装 Chrome 和 Playwright 时，可以运行 `node --test tests/test_viewer.cjs tests/test_analysis.cjs` 验证时间线和 Token 显示。详见 [验证记录](../VALIDATION.md)。

TypeScript 原生绑定、IDE 扩展、ATIF、OTLP 和自动远端归档留待后续版本。
