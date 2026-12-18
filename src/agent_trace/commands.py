"""Classify shell activity without retaining arbitrary commands or output."""
from . import curlmeta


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


def curl_requests(item, parts, code, terminal):
    info = item.get("curl_info")
    if isinstance(info, dict) and info:
        calls = info.get("calls")
        evidence = info.get("observations")
        last_exit, single = info.get("last_exit") is True, info.get("single") is True
    else:
        calls = [curlmeta.curl_call(w) for w in parts if w[0].rsplit("/", 1)[-1] == "curl"]
        metadata = item.get("metadata")
        output = item.get("output") or item.get("aggregated_output")
        if not output and isinstance(metadata, dict):
            output = metadata.get("output")
        if not output:
            output = "\n".join(x for x in (item.get("stderr"), item.get("stdout")) if isinstance(x, str))
        evidence = curlmeta.signals(output)
        single = len(parts) == 1
        last_exit = (len(parts) > 1 and parts[-2][0].rsplit("/", 1)[-1] == "curl" and
                     parts[-1][0] == "echo" and len(parts[-1]) == 2 and
                     parts[-1][1].lower() in ("exit=$?", "curl_exit=$?", "exit_code=$?"))
    return curlmeta.summarize(calls, evidence if terminal else [], last_exit=last_exit,
                              single=single, shell_code=code if terminal else None)
