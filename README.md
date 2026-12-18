# Agent Trace SDK

实时查看 **OpenCode、Claude Code 和 Codex** 的执行过程。你照常启动 Agent，SDK 从已有事件流、插件或 Hooks 采集信息。任务调度、工具执行、权限审批和结果返回都由原系统负责。

## 能力与效果

- **跟踪正在执行的任务**。网页时间线中每次调用占一行。开始后实时更新耗时，结束后在原行补上结束时间、状态和可用的退出码。也可以在终端查看进度，或通过 Python 回调接到自己的应用里。
- **定位失败和重试**。按用户请求组织时间线，关联模型、工具和子 Agent。来源提供退出码或重试关系时，可以定位失败步骤，查看后续尝试。
- **统计调用和用量**。查看工具调用次数、已确认的失败与重试次数，以及来源提供的 Token 用量。默认只采集元数据，数据留在本机。
- **[查看内容摘要](#内容摘要与隐私)**。按需开启公开摘要、工具命令、文件与错误详情，可调整采集字数。
- **[导出轨迹](#导出轨迹)**。网页、CLI 和 Python 可导出单轮或整场会话的独立 JSON。
- **[AI 诊断](#ai-诊断)**。自行配置独立模型，预览并确认后分析工具失败、重复调用和耗时。

下图是使用模拟事件的实际 Web 查看器截图。选中的 OpenCode 任务执行了 4 次工具调用。第一次执行命令返回 `exit 1`，Agent 编辑文件后重试，返回 `exit 0`，整轮任务最终成功。

![左侧按会话列出每轮交互，右侧展示 OpenCode 等待响应、思考、工具、工具间隔和正文输出的耗时占比](docs/images/live.png)

**能看到哪些信息取决于事件源。** Codex 的项目 Hook 可以结合当前轮次的结构化记录，补充命令退出码、思考和正文的起止时间。只收到工具输出字符串时，页面显示「已结束」，退出码留空。详见[验证记录](VALIDATION.md)。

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

## 内容摘要与隐私

默认模式为 `metadata`。它记录耗时、状态、固定工具类别和可识别的命令用途。要看命令参数、文件名、搜索目标、错误或公开摘要，在**目标项目**中主动开启内容采集。

```bash
agent-trace capture
agent-trace capture --mode content --reasoning 30 --command 100 --error 300 --output 50
agent-trace live
```

第一行仅查看配置。四个数字依次为公开思考摘要、命令或目标、错误、助手正文的默认字符上限，范围 1 至 2000，包含截断标记。原始工具名上限 64 字。再次设置时，未指定的长度沿用当前内容配置。运行 `agent-trace capture --mode metadata` 关闭新增内容，历史记录不会被清空或补录。网页顶部显示加载页面时的配置，切换后请刷新。

- Codex、Claude Code 的项目 Hook 从下一条事件开始读取策略。OpenCode 首次升级要在目标项目运行 `agent-trace init --agent opencode` 更新插件。安装新版插件或切换模式后重启 OpenCode。升级 SDK 后重启 `agent-trace live`。
- Python 实例单独设置，例如 `TraceSDK("demo", capture="content", content_limits={"command": 80})`。不读取项目 CLI 配置。事件订阅、导出端和快照也会收到已开启的摘要。
- 工具与可见摘要在本地提取。OpenCode 开启后仅将选定字段送入本机进程管道，接收端再次检查配置。入队前先处理凭据、URL、常见令牌、用户目录等，再截断。遇到敏感标记会保守地省略余下内容，超过 65,536 字的单个文本字段直接略过。没有公开摘要时，展开节点显示「未提供」。时间线的「随后…」仅描述实际发生的后续动作。
- **自动脱敏存在漏判和误判**。路径、私有代码片段、任意格式的密钥或业务数据仍可能出现在文本中。请在可信项目使用，分享文件或发送给模型前逐项检查。关闭后可在网页删除已结束的交互，另行处理已下载文件。

| 事件源 | 工具和错误 | 公开摘要和正文 |
| --- | --- | --- |
| OpenCode | 新版插件的命令、文件或查询目标、工具错误 | 只取明确的 `summary`，跳过推理原文。助手正文需能关联到助手消息 |
| Claude Code | 项目 Hook 的工具输入、失败信息，或 SDK 接收的工具块 | SDK 收到助手消息块时，可取公开摘要和文本。仅有工具 Hook 时通常缺失。不读 `thinking` 原文或加密块 |
| Codex | Hook 与当前轮次结构化记录合并，可补命令、退出码和错误行 | 只读取结构化片段的公开摘要与助手正文。仅有模型请求统计时无法补出文本 |

![开启内容模式后，时间线展示公开摘要和具体命令，展开失败工具可见错误和分析入口](docs/images/trace-content.png)

## 导出轨迹

网页选中一轮交互，点击「执行时间线」右侧的「导出」，选择「本轮交互」或「整个会话」。导出包含本项目仍保留的所有匹配记录，不受页面分页或筛选影响。运行中的交互导出为当时的快照。

CLI 使用 SDK 的完整 `tr_…` 或 `s_…` 标识。可从网页导出窗口或 `agent-trace tail --json` 的 `trace.upsert` 中取得。示例中的标识需换成本机实际值。

```bash
agent-trace export --trace tr_938ec5d24aaf89725a22e950 -o turn.json
agent-trace export --session s_9e1bf3af345bae88581fb038 -o session.json
```

省略 `-o` 输出到标准输出。指定文件时只创建新文件，避免覆盖已有数据。CLI 可在查看器关闭时读取本机队列。已有查看器时读取最近已落库的快照。Python 代码先执行 `sdk.flush()`，再使用 `sdk.export(trace_id=tid)` 或 `sdk.export(session_id=sid)` 获得相同格式的字典。

### JSON 格式 v1.0

UTF-8 单个 JSON 对象，所有引擎使用相同结构。时间使用 UTC ISO 8601 字符串。表中的「可空」表示允许 `null`，可选字段没有数据时可以缺省。**未知值不能当成 0**。各时段可能重叠，不能直接相加。

| 顶层字段 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- |
| `schema_version` | string | 是 | 导出格式版本，当前为 `1.0` |
| `scope` | string | 是 | `trace` 仅一轮，`session` 包含会话的多轮交互 |
| `engine` | string | 是 | `opencode`、`claude-code`、`codex`，传输缺口可为 `receiver` |
| `session_id` | string | 是 | 项目和引擎范围内的会话摘要 ID |
| `turns` | array | 是 | 按起点排列的交互列表，缺少起点的记录排在前面 |

| 每轮 `turns[]` | 类型 | 必填 | 含义 |
| --- | --- | --- | --- |
| `trace_id` | string | 是 | 单次交互 ID |
| `status` | string | 是 | 整轮状态，工具失败不一定导致整轮失败 |
| `started_at`、`ended_at` | string，可空 | 是 | 起止时间 |
| `duration_ms` | integer，可空 | 是 | 起止时间差。缺边界或顺序异常时为 null |
| `tools`、`failures`、`retries` | integer | 是 | 已识别的工具调用、工具失败、重试次数 |
| `usage` | object | 是 | 按作用域组织的 Token 计数，可为空对象 |
| `gaps` | string[] | 是 | 采集缺口原因列表 |
| `end_reason`、`error` | string | 否 | 兜底结束原因、来源提供的失败摘要 |
| `spans` | array | 是 | 根节点、模型请求、工具、思考、正文等实际节点，不含页面推算的间隔 |

| 每个 `spans[]` | 类型 | 必填 | 含义 |
| --- | --- | --- | --- |
| `span_id`、`parent_span_id` | string，父 ID 可空 | 是 | 节点 ID 和父 ID，根节点的父 ID 为 null |
| `kind`、`name` | string | 是 | 类型和标准名称，如 `tool/shell`、`model/model_step`、`reasoning/reasoning` |
| `status` | string | 是 | `requested`、`waiting`、`running`、`succeeded`、`failed`、`finished`、`cancelled`、`rejected`、`unknown` |
| `started_at`、`ended_at`、`duration_ms` | string、string、integer，均可空 | 是 | 实际可观察的执行边界及毫秒耗时，不以请求时间替代执行起点 |
| `requested_at`、`permission_at` | string，可空 | 否 | 请求和授权时间 |
| `exit_code` | integer，可空 | 否 | 命令退出码，0 代表成功退出 |
| `attempt`、`retry_of` | integer、string，可空 | 否 | 尝试序号、上一次尝试的节点 ID |
| `step_id`、`timing_source` | string | 否 | 模型步骤关联键和时间来源 |
| `incomplete` | boolean | 否 | 关闭时未收到结束事件 |
| `commands` | object | 否 | 可识别的命令名到中文用途的字符串映射 |
| `curl_requests` | object[] | 否 | 按顺序保存的请求观测值 |
| `token_usage`、`reasoning_tokens` | object、integer | 否 | 节点的 Token 计数、思考 Token 数 |
| `tool_name`、`target` | string | 否 | 脱敏后的工具名、命令或目标 |
| `public_summary`、`error` | string | 否 | 公开思考或助手正文摘要、错误摘要 |

`usage` 的可选键为 `turn`、`session`、`model.<摘要 ID>` 和 `model.unknown`。值与 `token_usage` 格式一致，均为可选非负整数 `input`、`output`、`cached`、`reasoning`。不同作用域可能指向同一批 Token，不累加。单次请求的计数与模型节点的计数也可能重复。

`curl_requests[]` 必含字符串 `route`（default、direct、proxy）和 `status`（unknown、succeeded、failed、timeout）。可选字段为字符串 `target`（公共主机或摘要）、数字 `timeout_s`（超时秒数）、整数 `http`（响应码）和 `exit_code`（该次调用的退出码）。

### 完整导出示例

下例由 [本地合成事件](tests/demo.py) 实际导出，包含模型请求、公开摘要、失败命令和正文。会话导出使用相同的 `turns` 结构。

```json
{
  "schema_version": "1.0",
  "scope": "trace",
  "engine": "codex",
  "session_id": "s_9e1bf3af345bae88581fb038",
  "turns": [
    {
      "trace_id": "tr_938ec5d24aaf89725a22e950",
      "status": "failed",
      "started_at": "2026-12-18T02:00:05.000Z",
      "ended_at": "2026-12-18T02:00:10.330Z",
      "usage": {
        "model.66a303296f032d50c6ee49ec": {
          "input": 1840,
          "output": 263,
          "reasoning": 0
        }
      },
      "tools": 1,
      "failures": 1,
      "retries": 0,
      "gaps": [],
      "duration_ms": 5330,
      "spans": [
        {
          "span_id": "sp_8d14b51e52f7672c26fbfb3d",
          "parent_span_id": null,
          "kind": "agent",
          "name": "agent",
          "status": "failed",
          "started_at": "2026-12-18T02:00:05.000Z",
          "ended_at": "2026-12-18T02:00:10.330Z",
          "duration_ms": 5330
        },
        {
          "span_id": "sp_842a3f0e06ee68b0a5a8f0de",
          "parent_span_id": "sp_8d14b51e52f7672c26fbfb3d",
          "kind": "model",
          "name": "model",
          "status": "succeeded",
          "requested_at": null,
          "started_at": "2026-12-18T02:00:05.050Z",
          "ended_at": "2026-12-18T02:00:07.150Z",
          "exit_code": null,
          "retry_of": null,
          "token_usage": {
            "input": 1840,
            "output": 263,
            "reasoning": 0
          },
          "reasoning_tokens": 0,
          "duration_ms": 2100
        },
        {
          "span_id": "sp_7fda6f2cf5a2769b717e2200",
          "parent_span_id": "sp_8d14b51e52f7672c26fbfb3d",
          "kind": "reasoning",
          "name": "reasoning",
          "status": "finished",
          "requested_at": null,
          "started_at": "2026-12-18T02:00:05.350Z",
          "ended_at": "2026-12-18T02:00:06.770Z",
          "exit_code": null,
          "retry_of": null,
          "public_summary": "检查构建脚本和 TypeScript 依赖",
          "duration_ms": 1420
        },
        {
          "span_id": "sp_b2cb77f79d3610263f413139",
          "parent_span_id": "sp_8d14b51e52f7672c26fbfb3d",
          "kind": "tool",
          "name": "shell",
          "status": "failed",
          "requested_at": null,
          "started_at": "2026-12-18T02:00:07.180Z",
          "ended_at": "2026-12-18T02:00:09.610Z",
          "exit_code": 127,
          "retry_of": null,
          "commands": {
            "npm run build": "构建项目"
          },
          "tool_name": "command_execution",
          "target": "npm run build",
          "error": "sh: tsc: command not found",
          "duration_ms": 2430
        },
        {
          "span_id": "sp_f8742fc4f8c8c3b80461f6a3",
          "parent_span_id": "sp_8d14b51e52f7672c26fbfb3d",
          "kind": "output",
          "name": "output",
          "status": "finished",
          "requested_at": null,
          "started_at": "2026-12-18T02:00:09.860Z",
          "ended_at": "2026-12-18T02:00:10.280Z",
          "exit_code": null,
          "retry_of": null,
          "public_summary": "构建失败。请检查本地的 TypeScript 依赖。",
          "duration_ms": 420
        }
      ]
    }
  ]
}
```

## AI 诊断

1. 在查看器右上角打开「模型设置」。填写独立分析模型的 Base URL、模型名、API Key，点击「保存」。例如服务地址为 `https://example.com/v1`，后端会追加 `/chat/completions`。更换地址必须重新输入密钥。不会修改 Agent 的模型配置。
2. 点击「测试已保存配置」。仅发送固定的 `Reply OK.`，用于检测 OpenAI 兼容的非流式响应。分析模型还需能按提示输出结构化 JSON。
3. 展开工具并选择「分析此调用」，或在时间线点击「AI 诊断」选择本轮、整个会话。工具范围只发送引擎名、范围及该工具节点。其余范围使用上面的完整导出格式。
4. 检查目标地址、模型与预览 JSON。点击「确认发送并分析」才会将预览中的数据作为用户消息发送，同时附带固定诊断指令。预览五分钟内有效，确认一次后失效。轨迹或配置变化后需重新预览。单次数据上限 512 KiB，超过时请缩小范围。实际上下文容量和费用取决于所选服务。
5. 查看原因、判断依据、修复建议、置信度和证据局限。整轮及会话分析还会关注瓶颈、重复调用、重试及上下文使用。结果是模型判断，不能替代原始证据。分析结果只在当前窗口展示，不写回轨迹。

![发送前查看脱敏后的工具节点与目标模型](docs/images/trace-preview.png)

![本机模拟模型根据退出码和错误行返回的示例诊断](docs/images/trace-diagnosis.png)

远程服务要求 HTTPS。仅回环地址允许 HTTP。模型配置按项目隔离，放在 `~/.agent-trace/models/` 的当前用户专用文件中，文件权限为 `0600`，**密钥以明文存储，未接入系统钥匙串**。已保存密钥不会回传网页或写入轨迹、导出文件及请求日志。使用「清除配置」可移除本机保存的配置。请只配置可信服务，避免在共享账号下使用。确认发送后，数据还受第三方服务的处理与留存政策约束。

## Python 接口速查

| 方法 | 用途 |
|---|---|
| `ingest(agent, event, stream=...)` | 提取允许采集的字段后立即尝试入队。无效事件、队列已满或实例关闭时返回 `False` |
| `attach(agent, source, stream=...)` | 订阅可广播的来源，返回 `detach()`。解除监听后，已入队事件仍可处理 |
| `on_event(callback)` | 订阅标准 `Event`，调用 `event.to_dict()` 可序列化。返回取消函数 |
| `on_change(callback)` | 订阅 `trace.upsert`、`span.upsert`、`usage.updated` 和 `capture.gap`。按 ID 和版本更新 UI |
| `export(trace_id=…)` 或 `export(session_id=…)` | 返回单轮或整个会话的版本化 JSON 字典 |
| `add_exporter(callback)` | 每个输出端独立队列，失败最多重试两次。输出端应按 `event_id` 幂等 |
| `flush(timeout_ms=1000)` | 等待已入队的事件和回调，返回 `pending` 和 `diagnostics`。超时不取消业务任务 |
| `snapshot()`、`snapshot(trace_id)` | 分别返回当前任务列表或指定任务及其节点的副本。需要一致的测试结果时先 `flush` |
| `capabilities()` | 返回适配器的静态能力说明。具体宿主是否成功加载需看 `doctor` 和实际事件 |
| `close()` | 释放本实例的监听器并限时排空队列。支持 `with TraceSDK(...) as sdk` |

SDK 默认内存驻留，项目名应使用非敏感别名。回调和输出端分别运行在后台线程，应用如需切换到自己的 UI 或 asyncio 线程，应使用框架的线程安全调度接口。订阅者应尽快返回。超出容量时记录诊断并允许丢失，SDK 不重放模型请求。

## 如何解读轨迹

- 左侧按会话（Session）分组，展开后每一行代表一次交互（Trace）。会话和交互都显示 SDK 的摘要 ID，悬停查看完整摘要。小屏点击「切换会话」。列表按最近更新排序，每轮显示开始时间，缺少时显示最近事件时间。
- 点击交互或会话旁的垃圾桶并确认，可删除本项目的一轮或整个会话的轨迹。运行中的交互及所在会话暂不能删除，已结束的其他轮次仍可单独删除。删除不可撤销，不影响原生 Agent 会话和将来的采集。
- 点击时间线色段可定位明细。圆点表示单个时间点，斜纹表示正在执行，红色表示失败或拒绝。并行调用重叠时优先显示失败，重复点击同一位置可切换查看。
- 各项占比按本轮总耗时计算，运行中实时更新。同类并行区间只计一次，工具耗时包含失败调用。跨类重叠会单独提示，比例之和可能超过 100%。仅有时间点的事件不参与计算，缺失时长时显示「—」。
- 点击「全部步骤」可[同时查看模型思考和工具调用](docs/images/step-filter.png)。匹配任一勾选类型的步骤都会保留，工具调用包含执行命令。点菜单里的「全部步骤」只清除类型限制，点「重置」还会清除搜索、状态和排序。
- 在明细上方搜索步骤、命令或用途，例如 `git status`、`运行测试`。搜索和状态筛选会进一步缩小结果范围。筛选会淡化未匹配的色段，顶部统计仍覆盖整轮交互。点击「耗时」可依次切换为从长到短、从短到长、原始时间顺序。
- 「模型思考」按时间编号，旁边显示同一 Agent 后续的可见动作，例如「随后搜索、运行测试」。说明根据完整轨迹生成，不受筛选和排序影响。能匹配模型步骤时还会显示该步的思考 Token 总数。同一步内多段思考共享这个总数。网页不读取思考正文，也不推断模型意图。
- 查看器隐藏 OpenCode 的 `model_step` 节点，保留其上报的思考 Token 数并在图例旁合计。思考时段只取自 `reasoning` 事件，不用 Token 数估算时长。仅调整网页显示时重启 `agent-trace live` 即可。若旧版插件过滤了思考事件，需要更新 SDK、重新执行 `agent-trace init --agent opencode` 并重启 OpenCode，旧记录无法补回。
- 代码接入可识别 Codex 的 `reasoning`、`agent_message` 条目和 Claude Code 的 `thinking`、`text` 流式内容块。普通 Hook 可能只上报模型请求或工具调用。Codex 请求前后 Hook 配对后显示「模型请求」整体耗时，包含生成时间。

### Codex 如何补充轨迹

已有项目升级后执行 `agent-trace init --agent codex`。原有的 11 个命令保持不变，仅追加 [SessionEnd](https://learn.chatgpt.com/docs/hooks#sessionend)。在 Codex 的 `/hooks` 中核对并信任新增命令，重新打开会话，重启运行中的 `agent-trace live` 或 `tail --follow`。

项目 Hook 会校验 Codex 提供的 `cwd`。解析符号链接后，只有项目目录和子目录内的事件才能进入该项目队列。若旧客户端省略 `cwd`，继续使用项目 Hook 自身绑定的队列。一个项目可以包含多个独立会话。

正常结束以 `Stop` 或 `Interrupt` 为准。主会话关闭时，若当前轮次仍在运行，`SessionEnd` 让时间线停止计时，并显示「已结束，执行结果未知」。未完成的步骤不补造耗时或退出码。切换窗口或长时间无事件不会触发 SDK 超时结束。若进程被强制终止，宿主可能无法发送任何结束事件。

![Codex 实测轨迹。两次模型请求之间执行一次 wc 命令，思考和正文输出分别计时](docs/images/codex.png)

| 记录 | 页面含义 |
|---|---|
| 模型请求 | 按请求 ID 和尝试序号配对。每次请求展示可用的输入、输出、缓存和思考 Token。缓存属于输入，思考属于输出 |
| 首段前 | 从请求前 Hook 到同一 Agent 在请求区间内首个有起点的思考或正文片段。包含调度和等待，不能据此推断网络耗时或精确首 Token 延迟 |
| 思考、正文输出 | 从已完成的结构化片段补录起止时间。没有片段就保留未知，不能用 Token 数推算时间。模型请求本身包含生成时间，页面标明重叠 |
| 工具 | 请求、授权与结果按调用 ID 合并。授权缺少 ID 时只匹配唯一候选。命令完成记录提供实际时间和退出码。未获得实际起点时，可展开查看包含授权等待的请求到回调时长 |

本机 Codex Hook 只在回调时读取 `transcript_path` 指向的当前会话文件。首次以文件末尾为起点，随后每次最多读取新增内容的最后 1 MiB，超限时标记 `codex_item_limit`。核对会话和轮次后按当前策略提取 `item_completed` 的允许字段。临时会话、文件不可用、超出读取范围或结束回调后才写入的片段可能缺失。默认仅存摘要标识、读取位置和过滤后的元数据。开启内容模式时还可存储有限的脱敏片段。Python 的 `sdk.ingest` 不会根据输入路径打开文件。

### OpenCode 各阶段如何计时

| 阶段 | 计时依据 |
|---|---|
| 等待响应 | 主请求的 `chat.headers` 到同一助手消息的 `step-start`。可能包含请求准备、网络传输、服务端排队和重试，无法单独测量 DNS、建连、TLS 或首个 Token 延迟 |
| 思考、正文输出 | 分别取 `reasoning` 和助手 `text` 片段的起止时间。默认只记录时间，内容模式可补充公开摘要和助手正文片段 |
| 工具 | 实际执行开始到结束，按并行区间的并集统计 |
| 工具间隔 | 查看器根据同一模型步骤内相邻工具的结束和开始时间推算，无法据此判定原因。旧记录有完整步骤边界时也能计算 |
| 其他 | 本轮总耗时扣除以上时间区间的并集。旧插件未采集的等待和输出无法补回 |

升级后重新运行 `agent-trace init --agent opencode`，重启 OpenCode 和 `agent-trace live`。新交互开始采集等待响应和正文输出，无需配置代理。

### 事件与状态

- 一次顶层用户请求对应一条 Trace，根 Agent、模型、工具和可关联的子任务对应各自的 Span。缺少可靠 ID 时，部分调用无法配对。避免从多个无关联的来源重复上报。
- `requested`、`waiting` 和 `running` 分别表示已请求、等待授权和已确认执行。只有结果时，开始时间为空。`finished` 表示已结束但无法判断成败，失败计数为 0 仅说明未观察到明确的失败。
- 输入和输出 Token 分别优先展示本轮总量。若某一项缺失，页面会合计本轮有独立 ID 的模型调用明细，并标出明细条数。会话累计值不参与计算。没有可用数据时显示 `—`。
- 只有来源明确提供 `retry_of` 或尝试号时，SDK 才能识别重试。
- 时间线在步骤旁显示可识别的命令和用途，例如 `git status · 查看工作区状态`。组合命令最多展示 6 个不同的常用命令，悬停或展开可查看用途。列表来自命令文本，条件分支可能没有执行。
- 含有 `curl` 的步骤按顺序保留重复调用，最多解析 16 条。展开可查看各次调用的目标、网络选项、超时上限、HTTP 状态和 curl 退出码。仅预设的公共域名直接显示，其他主机显示短摘要。默认网络表示未指定代理选项，不能据此断定请求经过了代理。
- `Shell 0` 表示整段命令正常退出。查看器还会识别 `curl: (28)` 等错误、`-w 'http=%{http_code}'` 等带标签的状态码和紧随 curl 的 `echo "exit=$?"`。超时、失败退出、HTTP 000 或 4xx/5xx 会将该工具调用记为失败，同一工具只计一次。输出缺失或无法对应时显示「结果未知」。这项统计按可识别的命令和输出计算，不覆盖重定向、重试等底层请求。
- 页面按游标载入本项目保留的交互，明细每页最多显示 250 个节点，可翻页。搜索和筛选覆盖所选交互的全部可见步骤。默认使用 `capture="metadata"`。原生 ID 做摘要，工具名映射到固定类别，丢弃提示词、命令正文、参数、输出、路径、推理内容和文件差异。SDK 不扫描历史会话。

## 本机数据与读取协议

本机状态位于 `~/.agent-trace/<项目路径摘要>/`。可在安装和查看前统一设置 `AGENT_TRACE_HOME`。目录仅限当前用户，跨进程写入通过 SQLite WAL 队列，Unix 域套接字负责唤醒接收端。套接字不可用时回退短轮询。队列默认上限 32 MiB，发生可检测的丢失时记录 `capture.gap`。接收端在事件日志、节点快照和变更记录提交后才确认队列。启动时清理超过 7 天的事件日志并按需重建视图。运行中内存保留当前实例已接收的轨迹，长驻进程需关注内存。

查看器仅监听 `127.0.0.1`，并检查浏览器请求的来源。能连接该端口的本机进程可以读取轨迹，包括已采集的内容摘要。本机进程也可构造删除请求，请在可信环境中运行。

| 接口 | 返回 |
|---|---|
| `GET /v1/projects/{项目摘要}/traces?limit=100` | 列表与游标，下一页用 `before=next_before` |
| `GET /v1/projects/{项目摘要}/events?after=0` | 项目 SSE 增量 |
| `GET /v1/traces/{id}/snapshot` | 任务树与一致性游标 |
| `GET /v1/traces/{id}/events?after=…` | 单任务 SSE 增量，断线后优先采用 `Last-Event-ID` |
| `GET /v1/spans/{id}` | 节点详情 |
| `DELETE /v1/projects/{项目摘要}/traces/{交互摘要}` | 删除单轮交互 |
| `DELETE /v1/projects/{项目摘要}/sessions/{会话摘要}` | 删除确认时的全部轮次 |

删除要求同源 Origin 和 JSON 请求体，内容为目标交互 ID 到版本号的映射。若轮次或版本变化，或有运行中的交互，返回 409。成功后清除对应快照、事件明细和变更记录，发送 `trace.deleted` 通知。保留短期删除标记，防止迟到事件恢复已删除的交互。

游标失效时收到 `stream.reset`，应关闭旧订阅并重新请求快照。Web API 不提供工具执行、审批或取消入口。

导出接口为 `GET /v1/projects/{项目摘要}/export/{trace或session}/{ID}`。分析接口为同源 `POST /v1/projects/{项目摘要}/analysis/{动作}`，动作包括 `settings`、`save`、`test`、`preview` 和 `analyze`。分析需要一次性预览令牌和显式确认。

## 代码结构

三个引擎都从 [engines](src/agent_trace/engines/__init__.py) 注册。代码接入和 CLI 接入共用同一个引擎适配器。

| 引擎 | 入口 | 引擎专属逻辑 | 测试 |
| --- | --- | --- | --- |
| OpenCode | [opencode/adapter.py](src/agent_trace/engines/opencode/adapter.py) | [插件模板](src/agent_trace/engines/opencode/plugin.mjs)、消息片段、等待时间和工具事件 | [test_opencode.py](tests/test_opencode.py) |
| Claude Code | [claude_code/adapter.py](src/agent_trace/engines/claude_code/adapter.py) | Hook、流式事件、[消息块配对和去重](src/agent_trace/engines/claude_code/blocks.py) | [test_claude_code.py](tests/test_claude_code.py) |
| Codex | [codex/adapter.py](src/agent_trace/engines/codex/adapter.py) | 项目范围过滤、模型请求、会话关闭、[当前轮次的结构化记录补读](src/agent_trace/engines/codex/items.py) | [test_codex.py](tests/test_codex.py) |

[native.py](src/agent_trace/native.py) 按引擎分发事件。[base.py](src/agent_trace/engines/base.py) 定义适配器接口和通用 Hook 处理逻辑，[facts.py](src/agent_trace/facts.py) 提取允许记录的元数据。[state.py](src/agent_trace/state.py) 将事件合并成轨迹，CLI 通过 [storage.py](src/agent_trace/storage.py) 保存和回放轨迹。

## 测试与验证

```bash
python -m unittest discover -s tests -v
python tests/measure.py
```

安装后运行。自动测试使用临时目录和合成事件。Web 测试需要本机回环监听，受限时会显式跳过。插件执行测试和开销脚本需要 Node.js 22。`measure.py` 检查持续 5 秒的工具及 Hook 进程和插件回调耗时。已安装 Chrome 和 Playwright 时，可以运行 `node --test tests/test_viewer.cjs tests/test_analysis.cjs` 验证时间线和 Token 显示。详见 [验证记录](VALIDATION.md)。

TypeScript 原生绑定、IDE 扩展、ATIF、OTLP 和自动远端归档留待后续版本。
