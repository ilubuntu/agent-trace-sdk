# Agent Trace SDK

实时查看 **OpenCode、Claude Code 和 Codex** 的执行过程。你照常启动 Agent，SDK 从已有事件流、插件或 Hooks 采集信息。任务调度、工具执行、权限审批和结果返回都由原系统负责。

## 能力与效果

- **跟踪正在执行的任务**。网页时间线中每次调用占一行。开始后实时更新耗时，结束后在原行补上结束时间、状态和可用的退出码。也可以在终端查看进度，或通过 Python 回调接到自己的应用里。
- **定位失败和重试**。按用户请求组织时间线，关联模型、工具和子 Agent。来源提供退出码或重试关系时，可以定位失败步骤，查看后续尝试。
- **统计调用和用量**。查看工具调用次数、已确认的失败与重试次数，以及来源提供的 Token 用量。只采集元数据，数据默认留在本机。

下图是使用模拟事件的实际 Web 查看器截图。选中的 OpenCode 任务执行了 4 次工具调用。第一次执行命令返回 `exit 1`，Agent 编辑文件后重试，返回 `exit 0`，整轮任务最终成功。

![左侧为三个引擎的任务列表，右侧为 OpenCode 的思考、工具失败和重试时间线](docs/images/live.png)

**能看到哪些信息取决于事件源。** 例如，实测 Codex 0.178.0 的 `PostToolUse` 没有提供结构化退出码，界面会显示「已结束」。图中的退出码和重试关系来自模拟数据。需要区分命令成败时，可接入现有的 Codex JSONL 事件流。详见[验证记录](VALIDATION.md)。

| 你现在如何使用 Agent | 推荐接入方式 | 在哪里看轨迹 |
|---|---|---|
| 已有 Python 应用或执行器，能拿到 Agent 事件 | [代码接入](#代码接入) | 进程内回调、任务快照、自建面板 |
| 平时直接在终端使用 Agent | [CLI 接入](#cli-接入) | 本机 Web 查看器或终端 |

两种方式共用事件解析和状态管理逻辑。代码接入时，SDK 默认将轨迹保存在应用内存中。CLI 接入时，`agent-trace live` 读取项目插件和 Hooks 写入的本机数据。同一事件源选择一种方式即可。

### 安装

0.1.0 需要 Python 3.10+，无第三方运行时依赖。CLI 适用于 macOS 和 Linux，已在 macOS 验证。Windows 尚未适配。

在 **`agent-trace-sdk/` 源码根目录**执行一次安装。已有 Python 项目虚拟环境时，激活该环境后直接执行安装命令即可。

```bash
uv venv
source .venv/bin/activate
uv pip install .
```

也可以使用 Python 自带的 `venv` 和 `pip`，两组命令任选一组。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
```

`source .venv/bin/activate` 会将虚拟环境的 `bin` 目录加入当前终端的 `PATH`。此后切换到其他目录也能使用 `agent-trace`。新开终端时，若要调用 `agent-trace`，需要重新激活该环境，或直接使用它的可执行文件路径。

## 代码接入

适用于已经能读取 Agent 事件的应用。只需引入 Python 库，无需启动本机服务。引擎名可选 `codex`、`claude-code` 或 `opencode`。

### 先看一个 5 秒示例

在 SDK 源码根目录运行[示例程序](examples/observe.py)。它模拟一次 Codex 工具调用，无需模型账号。

```bash
python examples/observe.py
```

终端会先输出前两行，约 5 秒后输出后两行。下面省略了后续诊断和快照，并缩短了节点 ID。

```text
agent running   sp_f570…
shell running   sp_7683…
shell succeeded sp_7683…
agent succeeded sp_f570…
```

两条 `shell` 记录的 ID 相同，表示一次工具调用从运行中变为成功。在自己的界面中按 `span_id` 更新同一行即可。

### 已有读取循环，用 `ingest` 转交事件

下面的 `events` 是业务已经取得的异步字典流。保留原来的读取循环和 `handle_event`，每次读取后把同一条事件交给 SDK。

```python
from agent_trace import TraceSDK

def show_progress(change):
    if change.type == "span.upsert":
        node = change.data
        print(node["span_id"], node["name"], node["status"])

async def consume(events, handle_event):
    with TraceSDK(project="auth-demo") as sdk:
        sdk.on_change(show_progress)
        async for raw in events:
            sdk.ingest("codex", raw, stream="worker-1")
            await handle_event(raw)
        sdk.flush()
        return sdk.snapshot()
```

原生事件应为 Python 字典。已有 JSONL 可逐行用 `json.loads` 解析。可接入的事件包括 [Codex 的流式事件](https://github.com/openai/codex/blob/main/sdk/typescript/README.md)、Claude Code 的 `tool_use` 和 `tool_result` 消息，以及 OpenCode 的工具和会话事件。每条并发流使用不同且稳定的 `stream`，以便关联后续可能省略线程 ID 的事件。SDK 不会再次读取原始流。

### 已有事件总线，用 `attach` 订阅

如果业务提供 `source.subscribe(callback)`，且该方法会返回取消函数，可注册一次监听。业务继续按原有方式运行，结束时只移除 SDK 的订阅。

```python
from agent_trace import TraceSDK

sdk = TraceSDK(project="auth-demo")
sdk.on_event(lambda event: print(event.type, event.span_id))

def enable_tracing(source):
    return sdk.attach(agent="codex", source=source, stream="worker-1")
```

应用初始化时调用 `detach = enable_tracing(source)`。停止观测时执行 `detach()`，应用退出时执行 `sdk.close()`。同一来源不需要再调用 `ingest`。

## CLI 接入

适用于直接使用 Agent 的开发者。下面以 Codex 为例。**切换到希望观测的目标项目根目录**，后续命令都在该目录执行。也可以通过 `--project 目录` 指定项目。

### 1. 注册项目插件或 Hooks

先预览变更，再为实际使用的引擎执行一次初始化。

```bash
agent-trace init --agent codex --dry-run
agent-trace init --agent codex
```

使用 Claude Code 或 OpenCode 时，将 `codex` 分别换成 `claude-code` 或 `opencode`。同一个项目可以按需接入多个引擎。

| 引擎 | 项目配置 | 接入条件 |
|---|---|---|
| OpenCode | `.opencode/plugins/agent-trace.js` | 使用 [V1 插件回调](https://opencode.ai/docs/build/plugins/migrate-v1/)。宿主可能安装自己的插件依赖。尚未对 V2 单独验证 |
| Claude Code | `.claude/settings.local.json` | 开启[项目 Hooks](https://code.claude.com/docs/en/hooks)，允许项目配置加载，新会话生效 |
| Codex | `.codex/hooks.json` | 项目须受信任，在宿主 `/hooks` 或桌面端 Hooks 设置中核对并批准具体命令。遵循 [Codex Hook 信任机制](https://learn.chatgpt.com/docs/hooks)，本工具不会代为授权 |

**Codex 用户请先检查 `/hooks`。** 信任项目后，还要逐项核对需要启用的 Hook 命令并授权。只写入配置时，Codex 仍可能跳过所有回调。

### 2. 打开查看器，照常使用 Agent

在终端 A 启动本机查看器，打开 [http://127.0.0.1:60628/](http://127.0.0.1:60628/) 即可查看轨迹。默认地址固定，重启后可以继续使用同一个书签。

```bash
agent-trace live
```

在终端 B 进入同一个目标项目，用原来的命令启动 Agent，例如 `codex`、`claude` 或 `opencode`。提交一条任务后，网页会在收到事件时更新。点击节点可查看关联信息。

如果端口已占用，查看器会提示并退出。同时查看多个项目时，可以在另一个项目中运行 `agent-trace live --port 60629`。使用 `--port 0` 可由系统分配可用端口。

如果只想在终端跟踪进度，可在终端 A 直接运行以下命令。

```bash
agent-trace tail --follow
```

`tail` 默认从最近 50 条变化开始读取。`--trace ID` 限定单条轨迹，`agent-trace tail --json --after 0` 输出保留期内的完整变更。`live` 和 `tail --follow` 可同时运行。停止查看器不会停止 Agent，所有读取端退出后，新的事件会暂存至下一次读取。

### 3. 检查接入或卸载

```bash
agent-trace doctor --agent codex
```

- `configured: true` 说明项目配置与 SDK 写入的内容一致。
- `host: events_observed` 说明曾收到该入口的事件。结合 `last_event_unix` 核对最近事件时间。
- 若配置已写入但没有事件，先检查项目路径、插件加载和 Hook 授权，再新开一个 Agent 会话。如果宿主无法提供可用 Hook，可改用[代码接入](#代码接入)。

项目配置绑定安装时的 Python 解释器。**移动或删除虚拟环境之前**，在每个已接入的目标项目中卸载对应引擎。以下命令保留历史轨迹。

```bash
agent-trace uninstall --agent codex
```

升级 SDK 后，在接入 OpenCode 的项目里重新运行 `agent-trace init --agent opencode` 可以更新 SDK 管理的插件。重启 OpenCode 让新插件生效。配置工具合并现有 Hook 数组并保留其他条目。已有 JSON 配置必须是标准 JSON，写入时会重新排版。工具拒绝重复键、符号链接、同名非托管插件和已修改的托管条目。生成的本地配置含绝对路径，请勿提交到源码仓库。

## Python 接口速查

| 方法 | 用途 |
|---|---|
| `ingest(agent, event, stream=...)` | 提取允许采集的字段后立即尝试入队。无效事件、队列已满或实例关闭时返回 `False` |
| `attach(agent, source, stream=...)` | 订阅可广播的来源，返回 `detach()`。解除监听后，已入队事件仍可处理 |
| `on_event(callback)` | 订阅标准 `Event`，调用 `event.to_dict()` 可序列化。返回取消函数 |
| `on_change(callback)` | 订阅 `trace.upsert`、`span.upsert`、`usage.updated` 和 `capture.gap`。按 ID 和版本更新 UI |
| `add_exporter(callback)` | 每个输出端独立队列，失败最多重试两次。输出端应按 `event_id` 幂等 |
| `flush(timeout_ms=1000)` | 等待已入队的事件和回调，返回 `pending` 和 `diagnostics`。超时不取消业务任务 |
| `snapshot()`、`snapshot(trace_id)` | 分别返回当前任务列表或指定任务及其节点的副本。需要一致的测试结果时先 `flush` |
| `capabilities()` | 返回适配器的静态能力说明。具体宿主是否成功加载需看 `doctor` 和实际事件 |
| `close()` | 释放本实例的监听器并限时排空队列。支持 `with TraceSDK(...) as sdk` |

SDK 默认内存驻留，项目名应使用非敏感别名。回调和输出端分别运行在后台线程，应用如需切换到自己的 UI 或 asyncio 线程，应使用框架的线程安全调度接口。订阅者应尽快返回。超出容量时记录诊断并允许丢失，SDK 不重放模型请求。

## 如何解读轨迹

- 时间线用一条色带展示思考（紫）、工具（绿）和失败或拒绝（红）。灰色表示没有思考或工具执行记录的时段。圆点表示单个时间点，斜纹表示正在执行。点击色段可定位明细。并行调用重叠时优先显示失败，重复点击同一位置可切换查看。
- 在明细上方搜索步骤、命令或用途，例如 `git status`、`运行测试`。可同时筛选步骤类型和执行状态。筛选会淡化未匹配的色段，顶部统计仍覆盖整个任务。点击「耗时」可依次切换为从长到短、从短到长、原始时间顺序。小屏使用「切换任务」打开任务列表。
- 查看器隐藏 OpenCode 的 `model_step` 节点，保留其上报的思考 Token 数并在图例旁合计。思考时段只取自 `reasoning` 事件，不用 Token 数估算时长。仅调整网页显示时重启 `agent-trace live` 即可。若旧版插件过滤了思考事件，需要更新 SDK、重新执行 `agent-trace init --agent opencode` 并重启 OpenCode，旧记录无法补回。
- 代码接入可识别 Codex 的 `reasoning` 条目和 Claude Code 的 `thinking` 内容块。仅收到结束事件时，耗时显示 `—`。普通 Hook 可能只上报模型请求或工具调用。未收到思考事件时会明确提示，SDK 不记录思考正文。

- 一次顶层用户请求对应一条 Trace，根 Agent、模型、工具和可关联的子任务对应各自的 Span。缺少可靠 ID 时，部分调用无法配对。避免从多个无关联的来源重复上报。
- `requested`、`waiting` 和 `running` 分别表示已请求、等待授权和已确认执行。只有结果时，开始时间为空。`finished` 表示已结束但无法判断成败，失败计数为 0 仅说明未观察到明确的失败。
- 输入和输出 Token 分别优先展示本轮总量。若某一项缺失，页面会合计本轮有独立 ID 的模型调用明细，并标出明细条数。会话累计值不参与计算。没有可用数据时显示 `—`。
- 只有来源明确提供 `retry_of` 或尝试号时，SDK 才能识别重试。
- 时间线在步骤旁显示可识别的命令和用途，例如 `git status · 查看工作区状态`。组合命令最多展示 6 个不同的常用命令，悬停或展开可查看用途。列表来自命令文本，条件分支可能没有执行。
- 含有 `curl` 的步骤按顺序保留重复调用，最多解析 16 条。展开可查看各次调用的目标、网络选项、超时上限、HTTP 状态和 curl 退出码。仅预设的公共域名直接显示，其他主机显示短摘要。默认网络表示未指定代理选项，不能据此断定请求经过了代理。
- `Shell 0` 表示整段命令正常退出。查看器还会识别 `curl: (28)` 等错误、`-w 'http=%{http_code}'` 等带标签的状态码和紧随 curl 的 `echo "exit=$?"`。超时、失败退出、HTTP 000 或 4xx/5xx 会将该工具调用记为失败，同一工具只计一次。输出缺失或无法对应时显示「结果未知」。这项统计按可识别的命令和输出计算，不覆盖重定向、重试等底层请求。
- 页面显示最近 100 个任务，明细每页最多显示 250 个节点，可翻页。搜索和筛选覆盖所选任务的全部可见步骤。仅支持 `capture="metadata"`。原生 ID 做摘要，工具名映射到固定类别，丢弃提示词、命令正文、参数、输出、路径、推理内容和文件差异。SDK 不扫描历史会话。

## 本机数据与读取协议

本机状态位于 `~/.agent-trace/<项目路径摘要>/`。可在安装和查看前统一设置 `AGENT_TRACE_HOME`。目录仅限当前用户，跨进程写入通过 SQLite WAL 队列，Unix 域套接字负责唤醒接收端。套接字不可用时回退短轮询。队列默认上限 32 MiB，发生可检测的丢失时记录 `capture.gap`。接收端在事件日志、节点快照和变更记录提交后才确认队列。启动时清理超过 7 天的事件日志并按需重建视图。运行中内存保留当前实例已接收的轨迹，长驻进程需关注内存。

查看器仅监听 `127.0.0.1`，并检查浏览器请求的来源。服务运行期间，能连接该端口的本机进程都可以通过以下只读接口读取本项目的轨迹元数据。

| 接口 | 返回 |
|---|---|
| `GET /v1/projects/{项目摘要}/traces?limit=100` | 列表与游标，下一页用 `before=next_before` |
| `GET /v1/projects/{项目摘要}/events?after=0` | 项目 SSE 增量 |
| `GET /v1/traces/{id}/snapshot` | 任务树与一致性游标 |
| `GET /v1/traces/{id}/events?after=…` | 单任务 SSE 增量，断线后优先采用 `Last-Event-ID` |
| `GET /v1/spans/{id}` | 节点详情 |

游标失效时收到 `stream.reset`，应关闭旧订阅并重新请求快照。Web API 不提供工具执行、审批或取消入口。

## 测试与验证

```bash
python -m unittest discover -s tests -v
python tests/measure.py
```

安装后运行。自动测试使用临时目录和合成事件。Web 测试需要本机回环监听，受限时会显式跳过。插件执行测试和开销脚本需要 Node.js 22。`measure.py` 检查持续 5 秒的工具及 Hook 进程和插件回调耗时。已安装 Chrome 和 Playwright 时，可以运行 `node --test tests/test_viewer.cjs` 验证时间线和 Token 显示。详见 [验证记录](VALIDATION.md)。

TypeScript 原生绑定、IDE 扩展、ATIF、OTLP 和远端上传留待后续版本。
