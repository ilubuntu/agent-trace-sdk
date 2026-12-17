# 0.1.0 验证记录

首轮验证于 2026-12-16 完成，2026-12-17 补测了 Codex 项目 Hook。环境为 macOS arm64、Python 3.14.3、Node.js 22.23.0。此记录区分真实进程接入和受控输入。

## 真实 CLI 与模拟模型联调

各引擎分别使用隔离的临时 HOME、配置目录和新项目。接入前后使用相同命令与提示词，模型接口全部指向本机测试服务，固定返回 OK。未使用个人模型账号，也未配置用户现有项目。

| CLI | 原命令 | 前后结果 | 能确认的采集能力 |
|---|---|---|---|
| Claude Code 2.1.87 | `claude -p --model claude-sonnet-4-5 --no-session-persistence "Return OK only."` | 均退出 0，回复 OK | 项目 Hook 收到会话、输入和停止，合并为一轮 |
| OpenCode 1.19.6 | `opencode run --format json "Return OK only."` | 均退出 0，回复 OK | 项目插件收到会话、用户消息、步骤、用量和结束。重复的用户消息只生成一个任务 |
| Codex 0.178.0 | `codex exec --skip-git-repo-check --json "Return OK only."` | 均退出 0，回复 OK | 真实 JSONL 输入 SDK 后只有一个成功任务。首轮未收到 Hook 回调，次日已通过隔离对照验证，详见下节 |

OpenCode 首次在禁止外网的临时环境里加载项目插件时曾超时。将隔离环境的包注册表指向回环夹具后重测通过。用户侧若插件启动慢，需检查宿主依赖和网络。

## Codex 自动 Hook 对照验证（2026-12-17）

在新的临时项目和隔离的 `CODEX_HOME` 中，通过 `agent-trace init --agent codex` 安装 SDK 生成的项目配置。真实 Codex CLI 0.178.0 连接回环地址上的模拟模型服务，分别执行只读命令 `printf TRACE_TEST_OK` 和 `test 1 = 2`。每条命令均对比以下两种配置，唯一变动是临时环境中受信任的 Hook 定义。SDK 接收端仅接收项目 Hook 事件，原生 JSONL 用于独立核对。

| 检查项 | A 组，仅信任项目 | B 组，另信任 7 类已核对的测试 Hook |
|---|---|---|
| Codex App Server 的 `hooks/list` | 识别 11 类，均为 `untrusted`，无配置错误 | 7 类 `trusted`，其余 4 类保留 `untrusted` |
| 每个任务的回调 | 0 次 | 9 次，任务退出前已收到事件 |
| 每个任务的 SDK 结果 | 无新增轨迹 | 1 条 Trace，包含 1 个根节点、2 个模型节点、1 个工具节点及 2 条用量记录 |
| 原生任务结果 | Codex 进程退出 0，最终回复 OK | 与 A 组一致 |

每个任务收到 `SessionStart`、`UserPromptSubmit`、`PreToolUse`、`PostToolUse`、`Stop` 各 1 次，`PreModelRequest` 和 `PostModelRequest` 各 2 次。两次模型返回分别产生状态和用量，所以 9 次 Hook 回调对应 11 条标准化记录。测试结束后恢复了临时信任设置，未改动用户日常环境。

**工具退出码的限制**　本次两条命令的 JSONL `item.completed.item.exit_code` 分别为 0 和 1。两次 [PostToolUse](https://learn.chatgpt.com/docs/hooks#posttooluse) 的 `tool_response` 均为字符串，没有结构化退出码。SDK 将这两个工具节点都标为 `finished`，退出码留空。此时失败数为 0 只说明没有明确的失败证据。需要判断成败时，可由已有 JSONL 读取方把原生 item 事件交给 SDK，避免对相同调用重复上报。

**实际接入**　在目标项目中用 Codex 的 `/hooks` 核对并信任所需的具体命令，按宿主要求重开会话。执行一次任务后检查 `agent-trace doctor --agent codex` 的最近事件时间和 `agent-trace tail --follow`。配置已写入与宿主已授权是独立状态，详见[官方信任说明](https://learn.chatgpt.com/docs/hooks#review-and-trust-hooks)。

本轮未实测审批、子 Agent 和中断 4 类 Hook。尚未验证真实付费模型、全部宿主版本、Windows 或所有权限组合。

## 受控事件与本机观测

从源码构建 wheel 并在临时虚拟环境中重新安装后，27 项自动化测试全部通过，包含两项需要回环端口的 HTTP 测试。安装包中的最小示例也已运行，结束时没有待分发消息或错误诊断。

- `python -m unittest discover -s tests -v` 覆盖独立嵌入、单次读取、取消监听、回调异常、跨轮次关联、重试、并发子任务、开销过载、项目隔离、离线恢复、配置合并与冲突、本机网页直接访问、跨站请求拦截和 SSE 断线重连。
- `python tests/measure.py` 使用持续 5 秒的模拟工具。开始事件约 0.20 毫秒后可见，结束时同一节点更新为成功。80 次短命令 Hook 的进程耗时 P95 为 22.86 毫秒，200 次 OpenCode 插件回调入队 P95 为 0.003 毫秒。两项为观测程序自身耗时，未包含宿主调度或实际模型响应。
- 真实 Chrome 页面配合模拟 Codex 输入，10 个活动会话、总计每秒 100 条事件、持续 600 秒。数据库记录 60,000 条事件，形成 10 条任务和 20 个节点。浏览器观察到 60,000 个列表版本。以同机时钟从适配器观测时间计至 DOM 列表更新后的下一次动画帧，P95 为 81 毫秒，最大值 111 毫秒。该测量不包含引擎发布事件前的等待时间。
- 浏览器压力脚本为 `node tests/measure_browser.cjs`。需本机 Chrome 和可由 Node 加载的 Playwright，使用已安装 SDK 的 Python 运行。可通过 `PYTHON` 指定解释器，设置 `TRACE_TEST_SECONDS=5` 做短时复测。压测只使用临时目录和本机回环地址。

## 已知边界

P0 和 P1 共用 Python 解析和节点处理逻辑。CLI 的配置写入、实际宿主加载和事件到达是三个阶段。若采集源不提供真实开始、失败原因或 Token，界面会显示有限状态或未知。负载测试的输入是高频元数据更新，不能据此推断任意复杂项目的延迟。
