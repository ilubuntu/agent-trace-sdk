"""Length-bounded diagnostic excerpts. Text may contain sensitive data."""
import json
import re
from pathlib import Path

DEFAULTS = {"reasoning": 500, "command": 4000, "error": 8000, "output": 4000,
            "task": 4000, "result": 4000}

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")


def limits(values=None):
    result = {**DEFAULTS, **(values or {})}
    if result.keys() != DEFAULTS.keys() or any(type(v) is not int or not 1 <= v <= 16000 for v in result.values()):
        raise ValueError("capture limits must be integers between 1 and 16000")
    return result


def read_policy(directory):
    path = Path(directory) / "capture.json"
    try:
        if not path.is_symlink() and path.stat().st_size <= 2048:
            return limits(json.loads(path.read_text()))
    except (OSError, ValueError, TypeError, RecursionError):
        pass
    return limits()


def save_policy(directory, values):
    from .install import _save
    from .storage import initialize

    result = limits(values)
    initialize(directory)
    _save(directory / "capture.json", json.dumps(result))
    return result


def excerpt(value, maximum, *, log=False):
    if not isinstance(value, str) or len(value) > 65536:
        return None
    if log:
        value = "\n".join(_CONTROL.sub(" ", line) for line in value.splitlines())
    else:
        value = _CONTROL.sub(" ", value)
    value = value.strip()
    if len(value) > maximum:
        # Compiler diagnostics often end with a causal error.
        if log and maximum >= 64:
            head = maximum // 3
            value = value[:head] + "\n…\n" + value[-(maximum - head - 3):]
        else:
            value = value[:maximum - 1] + "…"
    return value or None


def public_text(value, kind):
    if isinstance(value, list):
        parts = []
        for block in value[:12]:
            if kind == "summary_text" and isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == kind and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return " ".join(parts)
    return value


def tool_details(label, args, item, status, policy):
    command = args.get("command") or args.get("cmd")
    if isinstance(command, list) and all(isinstance(v, str) for v in command):
        import shlex
        command = shlex.join(command)
    target = command or next((args[k] for k in ("pattern", "query", "file_path", "filePath", "path")
                              if isinstance(args.get(k), str)), None)
    error = item.get("error")
    if isinstance(error, dict):
        error = error.get("message")
    if not error and status in {"failed", "rejected"}:
        error = item.get("stderr") or item.get("message")
        if not error:
            output = (item.get("aggregated_output") or item.get("aggregatedOutput")
                      or item.get("output") or item.get("content"))
            if isinstance(output, str) and len(output) <= 65536:
                error = next((line for line in output.splitlines()
                              if re.search(r"(?i)error:|not found|no such file|permission denied", line)), None)
    fields = {"tool_name": excerpt(label, 64), "target": excerpt(target, policy["command"]),
              "error": excerpt(error, policy["error"], log=True)}
    return {k: v for k, v in fields.items() if v}
