"""Pure allow-list decoders. Also loaded by the isolated project hook."""
import hashlib
import json
import time

AGENTS = ("opencode", "codex", "claude-code")
TOOLS = {
    "bash": "shell", "shell": "shell", "exec_command": "shell",
    "command_execution": "shell", "commandexecution": "shell",
    "read": "read", "readfile": "read", "edit": "edit", "write": "write",
    "apply_patch": "edit", "file_change": "edit", "filechange": "edit",
    "grep": "search", "glob": "search", "search": "search", "websearch": "search",
    "web_search": "search", "webfetch": "fetch", "task": "delegate",
    "agent": "delegate", "collab_tool_call": "delegate",
    "mcp_tool_call": "mcp", "mcptoolcall": "mcp", "todo": "plan", "todowrite": "plan",
}
TERMINAL = {"succeeded", "failed", "cancelled", "rejected", "finished"}
STATUS = {
    "completed": "succeeded", "success": "succeeded", "succeeded": "succeeded",
    "failed": "failed", "error": "failed", "rejected": "rejected", "denied": "rejected",
    "interrupted": "cancelled", "cancelled": "cancelled", "canceled": "cancelled",
    "running": "running", "in_progress": "running", "inprogress": "running",
    "pending": "requested", "requested": "requested", "waiting": "waiting",
}

# Fixed command names and descriptions. curl metadata is filtered separately.
COMMANDS = {
    "cat": "读取文件", "head": "查看文件开头", "tail": "查看文件末尾", "ls": "列出目录",
    "pwd": "查看当前目录", "cd": "切换目录", "find": "查找文件", "fd": "查找文件",
    "rg": "搜索文本", "grep": "匹配文本", "sed": "处理文本", "awk": "处理文本",
    "wc": "统计内容", "sort": "排序", "diff": "对比文件", "jq": "处理 JSON",
    "echo": "输出文本", "printf": "格式化输出", "test": "检查条件", "which": "查找程序",
    "mkdir": "创建目录", "cp": "复制文件", "mv": "移动文件", "rm": "删除文件",
    "touch": "创建文件或更新时间", "curl": "发送请求", "wget": "下载资源",
    "git": "Git 操作", "git rev-parse": "查询仓库信息", "git status": "查看工作区状态",
    "git diff": "查看代码差异", "git log": "查看提交记录", "git show": "查看提交内容",
    "git branch": "管理分支", "git add": "暂存改动", "git commit": "提交改动",
    "git clone": "克隆仓库", "git pull": "拉取代码", "git push": "推送代码",
    "python": "运行 Python", "python3": "运行 Python", "pytest": "运行测试",
    "python -m pytest": "运行测试", "python -m unittest": "运行单元测试",
    "python3 -m pytest": "运行测试", "python3 -m unittest": "运行单元测试",
    "uv": "管理 Python 环境", "uv run": "运行项目命令", "pip": "管理 Python 依赖",
    "node": "运行 Node.js", "node --test": "运行测试", "npm": "管理 Node.js 项目",
    "npm install": "安装依赖", "npm test": "运行测试", "npm run build": "构建项目",
    "pnpm": "运行 pnpm", "npx": "运行 npm 工具", "bun": "运行 Bun",
    "make": "执行构建任务", "cmake": "配置或构建工程", "cargo": "运行 Cargo",
    "cargo test": "运行测试", "go test": "运行测试", "gradlew": "运行 Gradle 任务",
    "hdc": "操作鸿蒙设备", "hvigorw": "运行鸿蒙构建任务", "adb": "操作安卓设备",
    "agent-trace": "管理轨迹采集", "opencode": "运行 OpenCode",
}


def command_summary(text, names=None, *, parts=None) -> dict[str, str]:
    """Classify familiar commands without running the shell or retaining user text."""
    if isinstance(names, list):
        # OpenCode's plugin already filters commands before writing to the pipe.
        keys = [key for key in names[:16] if isinstance(key, str) and key in COMMANDS]
    elif isinstance(text, str) and text:
        if parts is None:
            parts = _command_parts(text)
        keys = [key for words in parts for key in _command_prefix(words)]
    else:
        return {}
    useful = [key for key in keys if key not in ("cd", "echo", "printf")]
    return {key: COMMANDS[key] for key in list(dict.fromkeys(useful or keys))[:6]}


def _command_parts(text, *, unwrap=True):
    import shlex

    parts = []
    lexer = shlex.shlex(text[:8192].split("<<", 1)[0], posix=True, punctuation_chars=";&|\n")
    lexer.whitespace_split = True
    lexer.whitespace = " \t\r"
    words = []
    try:
        for token in lexer:
            if token and not token.strip(";&|\n"):
                if words:
                    parts.append(words)
                    words = []
                if len(parts) >= 64:
                    break
            else:
                words.append(token)
    except ValueError:
        return parts
    if words:
        parts.append(words)
    if unwrap and len(parts) == 1 and len(parts[0]) >= 3:
        program, flag, script = parts[0][:3]
        if program.rsplit("/", 1)[-1] in ("sh", "zsh", "bash") and flag in ("-c", "-lc"):
            return _command_parts(script, unwrap=False)
    return parts


def _command_prefix(words):
    program = words[0].rsplit("/", 1)[-1]
    if program == "git" and words[1:2] == ["-C"]:
        words = [program, *words[3:]]
    for length in range(min(3, len(words)), 0, -1):
        key = " ".join([program, *words[1:length]])
        if key in COMMANDS:
            return [key]
    return []


def _curl_requests(item, parts, code, terminal):
    if __package__:
        from . import curlmeta
    else:  # Isolated relay.py process
        import curlmeta

    info = obj(item.get("curl_info"))
    if info:
        calls = info.get("calls")
        evidence = info.get("observations")
        last_exit, single = info.get("last_exit") is True, info.get("single") is True
    else:
        calls = [curlmeta.curl_call(w) for w in parts if w[0].rsplit("/", 1)[-1] == "curl"]
        output = item.get("output") or item.get("aggregated_output") or obj(item.get("metadata")).get("output")
        if not output:
            output = "\n".join(x for x in (item.get("stderr"), item.get("stdout")) if isinstance(x, str))
        evidence = curlmeta.signals(output)
        single = len(parts) == 1
        last_exit = (len(parts) > 1 and parts[-2][0].rsplit("/", 1)[-1] == "curl" and
                     parts[-1][0] == "echo" and len(parts[-1]) == 2 and
                     parts[-1][1].lower() in ("exit=$?", "curl_exit=$?", "exit_code=$?"))
    return curlmeta.summarize(calls, evidence if terminal else [], last_exit=last_exit,
                              single=single, shell_code=code if terminal else None)


def digest(*values):
    return hashlib.sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:24]


def ident(value):
    if isinstance(value, (str, int)) and value != "":
        return digest(str(value))
    return None


def obj(value):
    return value if isinstance(value, dict) else {}


def number(*values):
    return next((v for v in values if type(v) is int and -(2**53) < v < 2**53), None)


def status_of(item, default="finished"):
    if item.get("is_error") or item.get("isError") or item.get("error") or item.get("success") is False:
        return "failed"
    code = number(item.get("exit_code"), item.get("exitCode"), item.get("exit"))
    st = STATUS.get(str(item.get("status", "")).lower(), default)
    if code is not None and st not in {"cancelled", "rejected"}:
        return "succeeded" if code == 0 else "failed"
    return st


def tool_name(value):
    key = str(value or "").lower()
    return "mcp" if key.startswith("mcp__") else TOOLS.get(key, "tool")


def decode(engine: str, raw: dict, *, stream="default", channel="sdk") -> list[dict]:
    """Return sanitized facts. Never keep raw dictionaries, text, paths or arguments."""
    if engine not in AGENTS or not isinstance(raw, dict):
        raise ValueError("unsupported engine or event")
    t = raw.get("hook_event_name") or raw.get("type")
    if not isinstance(t, str):
        raise ValueError("missing event type")
    nonce = time.time_ns()
    now = nonce // 1_000_000
    stamp = number(raw.get("timestamp"), raw.get("timestamp_ms"))
    if stamp is not None and 1_000_000_000 <= stamp < 10_000_000_000:
        stamp *= 1000
    session = raw.get("sessionID") or raw.get("session_id") or raw.get("thread_id") or raw.get("threadId")
    turn = raw.get("turn_id") or obj(raw.get("turn")).get("id")
    parent = raw.get("parent_tool_use_id") or raw.get("parent_call_id")
    agent_id = raw.get("agent_id")
    seq = number(raw.get("seq"), raw.get("sequence_number"))
    eid = raw.get("event_id") or raw.get("uuid")
    out = []

    def add(op, native=None, *, kind="agent", name="agent", status=None, at=None, **extra):
        out.append(dict(engine=engine, channel=channel, nonce=nonce, stream=ident(stream), session=ident(session),
                        turn=ident(turn), parent=ident(parent), agent_id=ident(agent_id),
                        native=ident(native), eid=ident(eid), seq=seq, op=op, kind=kind, name=name,
                        status=status, observed=now, at=number(at, stamp),
                        retry=ident(raw.get("retry_of")), attempt=number(raw.get("attempt")),
                        **extra))

    def tool(cid, label, state, data=None, at=None, *, inputs=None):
        item = obj(data)
        code = number(item.get("exit_code"), item.get("exitCode"), item.get("exit"),
                      obj(item.get("metadata")).get("exit"))
        if code is not None and state in TERMINAL and state not in {"cancelled", "rejected"}:
            state = "failed" if code else "succeeded"
        name = tool_name(label)
        summary = {}
        requests = None
        if name == "shell":
            args = obj(inputs) if inputs is not None else (obj(item.get("input")) or item)
            command = args.get("command") or args.get("cmd")
            parts = _command_parts(command) if isinstance(command, str) else []
            summary = command_summary(command, item.get("command_names") if engine == "opencode" else None, parts=parts)
            if "curl" in summary:
                requests = _curl_requests(item, parts, code, state in TERMINAL)
                if requests and state in TERMINAL and state not in {"cancelled", "rejected"}:
                    if any(r["status"] in ("failed", "timeout") for r in requests):
                        state = "failed"
                    elif state == "succeeded" and any(r["status"] == "unknown" for r in requests):
                        state = "finished"
        add("span", cid, kind="tool", name=name, status=state, code=code, at=at,
            commands=summary or None, curl_requests=requests)

    def usage(data, scope="turn", native=None, mode="cumulative"):
        data = obj(data)
        if data.get("mode") == "delta":
            mode = "delta"
        counts = {}
        for key, variants in (("input", ("input", "input_tokens", "inputTokens")),
                              ("output", ("output", "output_tokens", "outputTokens")),
                              ("cached", ("cached_input_tokens", "cache_read_input_tokens", "cachedInputTokens"))):
            n = number(*(data.get(v) for v in variants))
            if n is not None and n >= 0:
                counts[key] = n
        if counts:
            add("usage", native, scope=scope, counts=counts, mode=mode)

    if raw.get("hook_event_name"):
        cid = raw.get("tool_use_id") or raw.get("call_id")
        if t == "SessionStart":
            add("session")
        elif t == "UserPromptSubmit":
            add("begin")
        elif t in ("Stop", "Interrupt", "StopFailure"):
            add("end", status={"Interrupt": "cancelled", "StopFailure": "failed"}.get(t, "finished"))
        elif t in ("SubagentStart", "SubagentStop"):
            agent_id = raw.get("parent_agent_id")
            add("span", raw.get("agent_id"), name="subagent",
                status="running" if t == "SubagentStart" else "finished")
        elif t in ("PreToolUse", "PermissionRequest", "PostToolUse", "PostToolUseFailure", "PermissionDenied"):
            data = obj(raw.get("tool_response"))
            state = {"PreToolUse": "requested", "PermissionRequest": "waiting",
                     "PostToolUseFailure": "failed", "PermissionDenied": "rejected"}.get(t)
            tool(cid, raw.get("tool_name"), state or status_of(data), data, inputs=obj(raw.get("tool_input")))
        elif t in ("PreModelRequest", "PostModelRequest"):
            mid = raw.get("request_id") or raw.get("model_request_id")
            add("span", mid, kind="model", name="model",
                status="running" if t == "PreModelRequest" else status_of(raw))
            usage(raw.get("token_usage") or raw.get("usage"), "model", mid or nonce)
        else:
            add("gap", reason="unknown_hook")
        return out

    if engine == "codex":
        t = t.replace("/", ".")
        item = obj(raw.get("item"))
        if t == "thread.started":
            session = session or obj(raw.get("thread")).get("id")
            add("session")
        elif t == "turn.started":
            add("begin")
        elif t in ("turn.completed", "turn.failed"):
            usage(raw.get("usage"))
            add("end", status="failed" if t == "turn.failed" else status_of(obj(raw.get("turn")), "succeeded"))
        elif t == "thread.tokenUsage.updated":
            data = obj(raw.get("tokenUsage"))
            usage(data.get("total"), "session")
            usage(data.get("last"), "model", raw.get("request_id"))
        elif t in ("item.started", "item.updated", "item.completed"):
            label = str(item.get("type", "")).lower()
            if label in TOOLS or label in {"dynamictoolcall", "collabagenttoolcall"}:
                state = status_of(item) if t == "item.completed" else "running"
                tool(item.get("id"), label, state, item)
            elif label == "reasoning" and t != "item.updated":
                add("span", item.get("id"), kind="reasoning", name="reasoning",
                    status="finished" if t == "item.completed" else "running")
            elif label == "error":
                # Codex can emit a model metadata warning before the first turn.
                add("notice", reason="source_notice")
            elif label not in {"reasoning", "agent_message", "agentmessage", "plan", "usermessage",
                               "todo_list", "contextcompaction"}:
                add("gap", reason="unknown_item")
        elif t == "error":
            add("gap", reason="source_error")
        elif "delta" not in t.lower():
            add("gap", reason="unknown_event")

    elif engine == "claude-code":
        msg = obj(raw.get("message"))
        if t == "system" and raw.get("subtype") == "init":
            add("begin")
        elif t in ("assistant", "user"):
            blocks = msg.get("content")
            for index, block in enumerate(blocks if isinstance(blocks, list) else []):
                block = obj(block)
                if block.get("type") == "tool_use":
                    tool(block.get("id"), block.get("name"), "requested", inputs=block.get("input"))
                elif block.get("type") == "tool_result":
                    tool(block.get("tool_use_id"), None, status_of(block, "succeeded"))
                elif t == "assistant" and block.get("type") in ("thinking", "redacted_thinking"):
                    add("thinking_summary", msg.get("id"), kind="reasoning", name="reasoning",
                        status="finished", index=index)
            usage(msg.get("usage"), "model", msg.get("id"))
        elif t == "tool_progress":
            tool(raw.get("tool_use_id"), raw.get("tool_name"), "running")
        elif t == "result":
            usage(raw.get("usage"))
            add("end", status="succeeded" if raw.get("subtype") == "success" and not raw.get("is_error") else "failed")
        elif t == "stream_event":
            event = obj(raw.get("event"))
            block = obj(event.get("content_block"))
            if block.get("type") == "tool_use":
                tool(block.get("id"), block.get("name"), "requested", inputs=block.get("input"))
            elif event.get("type") == "message_start":
                add("message_start", obj(event.get("message")).get("id"))
            elif event.get("type") == "content_block_start" and block.get("type") in ("thinking", "redacted_thinking"):
                add("thinking_start", kind="reasoning", name="reasoning", status="running",
                    index=number(event.get("index")))
            elif event.get("type") == "content_block_stop":
                add("block_stop", kind="reasoning", name="reasoning", status="finished",
                    index=number(event.get("index")))
        elif t not in ("system", "rate_limit_event", "auth_status"):
            add("gap", reason="unknown_event")

    else:
        props = obj(raw.get("properties"))
        info = obj(props.get("info"))
        part = obj(props.get("part") or raw.get("part"))
        state = obj(part.get("state"))
        session = session or props.get("sessionID") or part.get("sessionID") or info.get("sessionID")
        if t == "session.created":
            session = info.get("id") or session
            add("session", parent_session=ident(info.get("parentID")))
        elif t == "message.updated" and info.get("role") == "user":
            add("begin", info.get("id"))
        elif t == "session.idle" or t == "session.error":
            add("end", status="failed" if t == "session.error" else "finished")
        elif t in ("tool.execute.before", "tool.execute.after"):
            tool(raw.get("callID"), raw.get("tool"),
                 "requested" if t.endswith("before") else status_of(raw), raw, inputs=raw.get("args"))
        elif t in ("tool_use", "message.part.updated") and part.get("type", "tool") == "tool":
            st = status_of(state, "finished" if t == "tool_use" else "requested")
            cid = part.get("callID") or part.get("id")
            times = obj(state.get("time"))
            if st in TERMINAL and number(times.get("start")) is not None:
                tool(cid, part.get("tool"), "running", at=times["start"], inputs=state.get("input"))
            tool(cid, part.get("tool"), st, state, times.get("end" if st in TERMINAL else "start"))
        elif t == "reasoning" or part.get("type") == "reasoning":
            times = obj(part.get("time"))
            start, end = number(times.get("start")), number(times.get("end"))
            rid = part.get("id") or eid or nonce
            if start is not None or (end is None and t != "reasoning"):
                add("span", rid, kind="reasoning", name="reasoning", status="running", at=start)
            if end is not None or t == "reasoning":
                add("span", rid, kind="reasoning", name="reasoning", status="finished", at=end)
        elif t == "step_start" or part.get("type") == "step-start":
            add("active", at=props.get("time"))
            if part.get("messageID"):
                add("span", part["messageID"], kind="model", name="model_step", status="running", at=props.get("time"))
        elif t == "step_finish" or part.get("type") == "step-finish":
            if part.get("messageID"):
                count = number(obj(part.get("tokens")).get("reasoning"))
                add("span", part["messageID"], kind="model", name="model_step", status="finished", at=props.get("time"),
                    reasoning_tokens=count if count is not None and count >= 0 else None)
            usage(part.get("tokens"), "model", part.get("id"))
            if t == "step_finish" and part.get("reason") == "stop":
                add("end", status="finished")
        elif t == "error":
            add("end", status="failed")
        elif t not in ("message.part.updated", "message.updated", "text",
                       "session.status", "message.part.delta", "session.updated"):
            add("gap", reason="unknown_event")
    return out
