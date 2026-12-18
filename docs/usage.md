# 接入与使用

[返回首页](../README.md)

[安装](#安装) · [代码接入](#代码接入) · [CLI 接入](#cli-接入) · [采集范围](#内容摘要与隐私) · [时间线](#如何解读轨迹) · [导出](trace-format.md) · [AI 诊断](#ai-诊断)

## 安装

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

在 SDK 源码根目录运行[示例程序](../examples/observe.py)。它模拟一次 Codex 工具调用，无需模型账号。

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

### Python 接口速查

| 方法 | 用途 |
|---|---|
| `ingest(agent, event, stream=...)` | 提取允许采集的字段后立即尝试入队。无效事件、队列已满或实例关闭时返回 `False` |
| `attach(agent, source, stream=...)` | 订阅可广播的来源，返回 `detach()`。解除监听后，已入队事件仍可处理 |
| `on_event(callback)` | 订阅标准 `Event`，调用 `event.to_dict()` 可序列化。返回取消函数 |
| `on_change(callback)` | 订阅 `trace.upsert`、`span.upsert`、`usage.updated` 和 `capture.gap`。按 ID 和版本更新 UI |
| `export(trace_id=…)` 或 `export(session_id=…)` | 返回单轮或整个会话的 Trace 2.0 字典 |
| `add_exporter(callback)` | 每个输出端独立队列，失败最多重试两次。输出端应按 `event_id` 幂等 |
| `flush(timeout_ms=1000)` | 等待已入队的事件和回调，返回 `pending` 和 `diagnostics`。超时不取消业务任务 |
| `snapshot()`、`snapshot(trace_id)` | 分别返回当前任务列表或指定任务及其节点的副本。需要一致的测试结果时先 `flush` |
| `capabilities()` | 返回适配器的静态能力说明。具体宿主是否成功加载需看 `doctor` 和实际事件 |
| `close()` | 释放本实例的监听器并限时排空队列。支持 `with TraceSDK(...) as sdk` |

SDK 默认内存驻留，项目名应使用非敏感别名。回调和输出端分别运行在后台线程，应用如需切换到自己的 UI 或 asyncio 线程，应使用框架的线程安全调度接口。订阅者应尽快返回。超出容量时记录诊断并允许丢失，SDK 不重放模型请求。

## CLI 接入

适用于直接使用 Agent 的开发者。下面以 Codex 为例。**切换到希望观测的目标项目根目录**，后续命令都在该目录执行。也可以通过 `--project 目录` 指定项目。

### 1. 注册项目插件或 Hooks

初始化后会自动采集任务内容及工具输入输出，请先阅读[采集范围与隐私说明](#内容摘要与隐私)。先预览变更，再为实际使用的引擎执行一次初始化。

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

## 内容摘要与隐私

SDK、项目 Hook 和 OpenCode 插件统一采集详细轨迹。接入后即生效，无需额外开启。**采集内容不自动脱敏，命令、路径、请求地址和输出中的凭据也会保留。** 请在可信项目中使用。CLI 将轨迹保存在本机，Python SDK 在内存中处理。只有在网页上确认发送后，外部诊断模型才会收到预览过的轨迹。

`agent-trace capture` 查看当前项目的字符上限。可以只设置需要调整的选项，其他值保持不变。每项允许 1 至 16000 字。以下第二行列出了全部默认值。

```bash
agent-trace capture
agent-trace capture --task 4000 --reasoning 500 --output 4000 --command 4000 --result 4000 --error 8000
```

`--task` 限制任务文本，`--reasoning` 限制公开摘要和本机整理的步骤摘要，`--output` 限制每段助手正文和最终回答，`--command` 限制命令，其余文本参数另有 512 字上限。`--result` 分别限制标准输出和工具结果，`--error` 限制标准错误、错误信息和重试原因。字符上限至少 64 时，超限的工具输出和错误摘录保留开头与末尾。只采集公开摘要，不采集隐藏推理。不会读取整套环境变量或自动扫描源码仓库。

- 修改字数上限从下一条事件生效。升级 SDK 后重启 `agent-trace live`。OpenCode 项目还需执行 `agent-trace init --agent opencode` 并重启 OpenCode。
- Python 实例可使用 `TraceSDK("demo", content_limits={"result": 2000})` 单独调整，独立于项目 CLI 配置。事件订阅、导出端和快照使用相同的采集规则。
- 工具与可见摘要在本地提取。OpenCode 仅将选定字段送入本机进程管道。入队前按字符上限截断文本，超过 65,536 字的单个文本字段直接略过。思考节点优先展示来源提供的「公开摘要」，例如 OpenCode 的 `reasoning` 片段中的 `part.summary`。支持字符串和公开的 `summary_text` 数组。
- 来源没有给出摘要时，SDK 用同一父节点、同一模型步骤内该段思考结束后到下一段思考开始前的工具记录和助手回复整理「步骤摘要」。例如「运行 npm test 失败（退出码 127），command not found」。优先列出失败操作，最多列 3 项、240 字，设置更小的 `--reasoning` 会进一步截断。工具结果到达后摘要会更新，公开摘要到达后优先展示公开摘要。
- 步骤摘要只描述执行记录，在本机生成，不请求外部模型。没有关联证据时不生成摘要。
- **本机数据库、网页、导出文件和诊断预览均可能含明文密钥、私有代码及业务信息。** 分享文件或发送给模型前请逐项检查。可在网页删除已结束的交互，另行处理已下载文件。若需停止采集，请卸载对应项目的插件或 Hook。

| 事件源 | 工具和错误 | 公开摘要和正文 |
| --- | --- | --- |
| OpenCode | 新版插件的命令、文件或查询目标、工具错误 | 只取明确的 `summary`，跳过推理原文。助手正文需能关联到助手消息 |
| Claude Code | 项目 Hook 的工具输入、失败信息，或 SDK 接收的工具块 | SDK 收到助手消息块时，可取公开摘要和文本。仅有工具 Hook 时通常缺失。不读 `thinking` 原文或加密块 |
| Codex | Hook 与当前轮次结构化记录合并，可补命令、退出码和错误行 | 只读取结构化片段的公开摘要与助手正文。仅有模型请求统计时无法补出文本 |

## 如何解读轨迹

- 左侧按会话（Session）分组，展开后每一行代表一次交互（Trace）。会话和交互都显示 SDK 的摘要 ID，悬停查看完整摘要。小屏点击「切换会话」。列表按最近更新排序，每轮显示开始时间，缺少时显示最近事件时间。
- 点击交互或会话旁的垃圾桶并确认，可删除本项目的一轮或整个会话的轨迹。运行中的交互及所在会话暂不能删除，已结束的其他轮次仍可单独删除。删除不可撤销，不影响原生 Agent 会话和将来的采集。
- 时间线下方按角色展示用户任务、模型、思考、工具和助手回复。工具输入与结果在同一行。勾选「自动换行」可阅读长文本，勾选「起止时间」可在列表中查看毫秒时间。请求编号表示本轮内的模型步骤顺序，关联依据见详情。仅在事件提供首 Token 耗时时展示平均 TTFT。
- 点选一行，在右侧查看「概述」「参数」「结果」「计时」「JSON」。未上报的数据会显示提示。用户任务和没有独立节点的最终回答取自交互字段，不计入耗时。小屏上详情覆盖列表，点击关闭按钮或按 Esc 返回。
- 点击时间线色段可定位明细。圆点表示单个时间点，斜纹表示正在执行，红色表示失败或拒绝。并行调用重叠时优先显示失败，重复点击同一位置可切换查看。
- 各项占比按本轮总耗时计算，运行中实时更新。同类并行区间只计一次，工具耗时包含失败调用。跨类重叠会单独提示，比例之和可能超过 100%。仅有时间点的事件不参与计算，缺失时长时显示「—」。
- 点击「全部步骤」可同时查看模型思考和工具调用。匹配任一勾选类型的步骤都会保留，工具调用包含执行命令。点菜单里的「全部步骤」只清除类型限制，点「重置」还会清除搜索、状态和排序。
- 在明细上方搜索步骤、任务、命令、工具结果或用途，例如 `git status`、`运行测试`。搜索和状态筛选会进一步缩小结果范围。筛选会淡化未匹配的色段，顶部统计仍覆盖整轮交互。点击「耗时」可依次切换为从长到短、从短到长、原始时间顺序。
- 「模型思考」按时间编号，旁边显示可搜索的「公开摘要」或「步骤摘要」。点击节点可看详情。缺少模型步骤关联时，网页可用「随后…」提示同一 Agent 后续的可见动作。能匹配模型步骤时还会显示该步的思考 Token 总数。同一步内多段思考共享这个总数。网页不读取思考正文，也不推断模型意图。
- 查看器隐藏 OpenCode 的 `model_step` 节点，保留其上报的思考 Token 数并在图例旁合计。思考时段只取自 `reasoning` 事件，不用 Token 数估算时长。仅调整网页显示时重启 `agent-trace live` 即可。
- 代码接入可识别 Codex 的 `reasoning`、`agent_message` 条目和 Claude Code 的 `thinking`、`text` 流式内容块。普通 Hook 可能只上报模型请求或工具调用。Codex 请求前后 Hook 配对后显示「模型请求」整体耗时，包含生成时间。

### Codex 如何补充轨迹

已有项目升级后执行 `agent-trace init --agent codex`。原有的 11 个命令保持不变，仅追加 [SessionEnd](https://learn.chatgpt.com/docs/hooks#sessionend)。在 Codex 的 `/hooks` 中核对并信任新增命令，重新打开会话，重启运行中的 `agent-trace live` 或 `tail --follow`。

项目 Hook 会校验 Codex 提供的 `cwd`。解析符号链接后，只有项目目录和子目录内的事件才能进入该项目队列。若旧客户端省略 `cwd`，继续使用项目 Hook 自身绑定的队列。一个项目可以包含多个独立会话。

正常结束以 `Stop` 或 `Interrupt` 为准。主会话关闭时，若当前轮次仍在运行，`SessionEnd` 让时间线停止计时，并显示「已结束，执行结果未知」。未完成的步骤不补造耗时或退出码。切换窗口或长时间无事件不会触发 SDK 超时结束。若进程被强制终止，宿主可能无法发送任何结束事件。

![Codex 实测轨迹。两次模型请求之间执行一次 wc 命令，思考和正文输出分别计时](images/codex.png)

| 记录 | 页面含义 |
|---|---|
| 模型请求 | 按请求 ID 和尝试序号配对。每次请求展示可用的输入、输出、缓存和思考 Token。缓存属于输入，思考属于输出 |
| 首段前 | 从请求前 Hook 到同一 Agent 在请求区间内首个有起点的思考或正文片段。包含调度和等待，不能据此推断网络耗时或精确首 Token 延迟 |
| 思考、正文输出 | 从已完成的结构化片段补录起止时间。没有片段就保留未知，不能用 Token 数推算时间。模型请求本身包含生成时间，页面标明重叠 |
| 工具 | 请求、授权与结果按调用 ID 合并。授权缺少 ID 时只匹配唯一候选。命令完成记录提供实际时间和退出码。未获得实际起点时，可展开查看包含授权等待的请求到回调时长 |

本机 Codex Hook 只在回调时读取 `transcript_path` 指向的当前会话文件。首次以文件末尾为起点，随后每次最多读取新增内容的最后 1 MiB，超限时标记 `codex_item_limit`。核对会话和轮次后按当前策略提取 `item_completed` 的允许字段。临时会话、文件不可用、超出读取范围或结束回调后才写入的片段可能缺失。本机记录摘要标识、读取位置和有字数上限的文本片段。Python 的 `sdk.ingest` 不会根据输入路径打开文件。

### OpenCode 各阶段如何计时

| 阶段 | 计时依据 |
|---|---|
| 等待响应 | 主请求的 `chat.headers` 到同一助手消息的 `step-start`。可能包含请求准备、网络传输、服务端排队和重试，无法单独测量 DNS、建连、TLS 或首个 Token 延迟 |
| 思考、正文输出 | 分别取 `reasoning` 和助手 `text` 片段的起止时间。同时记录来源提供的公开摘要和助手正文片段 |
| 工具 | 实际执行开始到结束，按并行区间的并集统计 |
| 其他 | 本轮总耗时扣除以上时间区间的并集。相邻工具之间未被事件覆盖的时间也计入这里 |

升级后重新运行 `agent-trace init --agent opencode`，重启 OpenCode 和 `agent-trace live`。新交互开始采集等待响应和正文输出，无需配置代理。

### 事件与状态

- 一次顶层用户请求对应一条 Trace，根 Agent、模型、工具和可关联的子任务对应各自的 Span。缺少可靠 ID 时，部分调用无法配对。避免从多个无关联的来源重复上报。
- `requested`、`waiting` 和 `running` 分别表示已请求、等待授权和已确认执行。只有结果时，开始时间为空。`finished` 表示已结束但无法判断成败，失败计数为 0 仅说明未观察到明确的失败。
- 输入和输出 Token 分别优先展示本轮总量。若某一项缺失，页面会合计本轮有独立 ID 的模型调用明细，并标出明细条数。会话累计值不参与计算。没有可用数据时显示 `—`。
- 只有来源明确提供 `retry_of` 或尝试号时，SDK 才能识别重试。
- 时间线优先显示命令摘录。可搜索已识别的命令和用途，例如 `git status` 和「查看工作区状态」。列表来自命令文本，条件分支可能没有执行。
- 含有 `curl` 的步骤按顺序保留重复调用，最多解析 16 条。展开可查看各次调用的目标、网络选项、超时上限、HTTP 状态和 curl 退出码。请求明细显示主机名，完整 URL 可能出现在命令和输出中。默认网络表示未指定代理选项，不能据此断定请求经过了代理。
- `Shell 0` 表示整段命令正常退出。查看器还会识别 `curl: (28)` 等错误、`-w 'http=%{http_code}'` 等带标签的状态码和紧随 curl 的 `echo "exit=$?"`。超时、失败退出、HTTP 000 或 4xx/5xx 会将该工具调用记为失败，同一工具只计一次。输出缺失或无法对应时显示「结果未知」。这项统计按可识别的命令和输出计算，不覆盖重定向、重试等底层请求。
- 页面按游标载入本项目保留的交互，明细每页最多显示 250 个节点，可翻页。搜索和筛选覆盖所选交互的全部可见步骤。原生 ID 做摘要，工具名映射到固定类别。任务与工具参数、输出和错误均按上述限制记录。SDK 不扫描历史会话。

## AI 诊断

1. 在查看器右上角打开「模型设置」。填写独立分析模型的 Base URL、模型名、API Key，点击「保存」。例如服务地址为 `https://example.com/v1`，后端会追加 `/chat/completions`。更换地址必须重新输入密钥。不会修改 Agent 的模型配置。
2. 点击「测试已保存配置」。仅发送固定的 `Reply OK.`，用于检测 OpenAI 兼容的非流式响应。分析模型还需能按提示输出结构化 JSON。
3. 展开工具并选择「分析此调用」，或在时间线点击「AI 诊断」选择本轮、整个会话。工具范围包含选中的 `span` 和 `context`。上下文包含任务、采集环境、关联模型和可见片段、同轮同一父节点下前后各最多两次工具调用、相关文件变更和明确关联的后续重试。相邻调用可能并行。`recovered` 仅在已确认重试成功时为 true，已知重试均失败或被拒时为 false，证据不足为 null。其余范围使用[完整导出格式](trace-format.md)。
4. 检查目标地址、模型与预览 JSON。点击「确认发送并分析」才会将预览中的数据作为用户消息发送，同时附带固定诊断指令。预览五分钟内有效，确认一次后失效。轨迹或配置变化后需重新预览。单次数据上限 512 KiB，超过时请缩小范围。实际上下文容量和费用取决于所选服务。
5. 查看原因、判断依据、修复建议、置信度和证据局限。整轮及会话分析还会关注瓶颈、重复调用、重试及上下文使用。结果是模型判断，不能替代原始证据。分析结果只在当前窗口展示，不写回轨迹。

![发送前查看工具节点与目标模型](images/trace-preview.png)

![本机模拟模型根据退出码和错误行返回的示例诊断](images/trace-diagnosis.png)

远程服务要求 HTTPS。仅回环地址允许 HTTP。模型配置按项目隔离，放在 `~/.agent-trace/models/` 的当前用户专用文件中，文件权限为 `0600`，**密钥以明文存储，未接入系统钥匙串**。已保存密钥不会回传网页或写入轨迹、导出文件及请求日志。使用「清除配置」可移除本机保存的配置。请只配置可信服务，避免在共享账号下使用。确认发送后，数据还受第三方服务的处理与留存政策约束。
