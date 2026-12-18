# Trace 2.0 导出格式

[返回首页](../README.md)

[查看完整 JSON 示例](../examples/trace.json) · [生成示例的合成事件](../tests/demo.py)

## 导出轨迹

网页选中一轮交互，点击「执行时间线」右侧的「导出」，选择「本轮交互」或「整个会话」。导出包含本项目仍保留的所有匹配记录，不受页面分页或筛选影响。运行中的交互导出为当时的快照。

CLI 使用 SDK 的完整 `tr_…` 或 `s_…` 标识。可从网页导出窗口或 `agent-trace tail --json` 的 `trace.upsert` 中取得。示例中的标识需换成本机实际值。

```bash
agent-trace export --trace tr_938ec5d24aaf89725a22e950 -o turn.json
agent-trace export --session s_9e1bf3af345bae88581fb038 -o session.json
```

省略 `-o` 输出到标准输出。指定文件时只创建新文件，避免覆盖已有数据。CLI 可在查看器关闭时读取本机队列。已有查看器时读取最近已落库的快照。Python 代码先执行 `sdk.flush()`，再使用 `sdk.export(trace_id=tid)` 或 `sdk.export(session_id=sid)` 获得相同格式的字典。

## 字段定义

网页、命令行和 SDK 统一输出 Trace 2.0。历史记录不做迁移或补录。

UTF-8 单个 JSON 对象，所有引擎使用相同结构。时间使用 UTC ISO 8601 字符串。表中的「可空」表示允许 `null`，可选字段没有数据时可以缺省。**未知值不能当成 0**。各时段可能重叠，不能直接相加。

| 顶层字段 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- |
| `schema_version` | string | 是 | 导出格式版本，当前为 `2.0` |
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
| `task`、`final_answer` | string | 否 | 用户任务和明确标记的最终回答摘录 |
| `environment` | object | 否 | 采集进程的平台、架构和 Python 版本，远程工具的执行环境可能不同 |
| `model_steps` | array | 是 | 通过 `model_span_id` 引用模型节点，并列出工具、公开思考、输出和等待节点 ID |
| `file_changes` | array | 是 | 文件路径、动作、工具节点 ID 和来源。`reported` 是事件上报的变更，`tool_target` 是成功编辑或写入的目标，均未核验磁盘差异 |
| `coverage` | object | 是 | 模型步骤数、有用量的步骤数、关联到模型的工具数、有输出记录的工具数 |
| `spans` | array | 是 | 根节点、模型请求、工具、思考、正文等实际节点，仅包含收到的事件对应的节点 |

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
| `tool_name`、`target` | string | 否 | 工具名、命令或目标 |
| `public_summary`、`error` | string | 否 | 来源提供的公开思考摘要或助手正文、错误摘要 |
| `summary_source` | string | 否 | 思考节点的摘要来源。`provider` 对应公开摘要，`activity` 对应本机整理的步骤摘要 |
| `activity_summary` | string | 否 | 根据同一步骤可见记录整理的操作、结果或回复，与 `public_summary` 互斥 |
| `model_span_id`、`link_source` | string | 否 | 对应模型节点和关联来源。`message_id` 按消息标识匹配，`request_sequence` 按同一 Agent 的请求顺序关联，存在并发歧义 |
| `model_info` | object | 否 | 模型、提供方、Agent、结束原因、采样参数、首 Token 或首块耗时等来源提供的字段 |
| `input` | object | 否 | 允许的工具参数，如命令、目录、文件路径、查询词、超时和读取范围 |
| `output` | object | 否 | `stdout`、`stderr`、`result` 等可用片段。`truncated` 表示发生截断或省略。合并输出只放入 `result` |
| `changes` | array | 否 | 事件提供的文件路径与变更类型，最多 64 项 |
| `error_type`、`retry_reason` | string | 否 | 根据错误信息和退出状态分类，以及来源明确提供的重试原因 |

`model_steps[].input_context` 记录是否有任务文本，以及同一父节点下最近两次较早发起的工具调用 ID。这是便于回看的上下文索引，无法证明模型实际看到了哪些提示词或工具结果。按 ID 从 `spans` 读取具体数据，避免重复保存长文本。

`usage` 的可选键为 `turn`、`session`、`model.<摘要 ID>` 和 `model.unknown`。值与 `token_usage` 格式一致，均为可选非负整数 `input`、`output`、`cached`、`cache_write`、`reasoning`。不同作用域可能指向同一批 Token，不累加。单次请求的计数与模型节点的计数也可能重复。

`curl_requests[]` 必含字符串 `route`（default、direct、proxy）和 `status`（unknown、succeeded、failed、timeout）。可选字段为字符串 `target`（请求主机名）、数字 `timeout_s`（超时秒数）、整数 `http`（响应码）和 `exit_code`（该次调用的退出码）。
