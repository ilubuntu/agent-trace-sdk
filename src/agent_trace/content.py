"""Opt-in excerpts. Apply conservative redaction before any display limit."""
import json
import re
from pathlib import Path

DEFAULTS = {"reasoning": 30, "command": 100, "error": 300, "output": 50}
# Drop the rest of the record at a credential or body marker. Quoting and
# multiline values make it unsafe to resume at the next whitespace.
_SENSITIVE = re.compile(
    r"""(?ix)(?:\b(?:authorization|cookie|bearer|password|passwd|pwd|secret|token|access[-_]?key|"""
    r"""api[-_]?key|private[-_]?key|credential|sessionid|签名|密钥|密码)\b|"""
    r"""\b[\w.-]{0,80}(?:token|secret|password|api[-_]?key|credential|access[-_]?key)[\w.-]{0,80}["']?\s*[:=]|"""
    r"""\b[A-Z_][A-Z0-9_]*=|(?<!\S)-(?:H|u|p|d|b|F|x)|"""
    r"""--(?:header|user|proxy|data|form|cookie|config)|-----BEGIN|"""
    r"""(?:https?|ftp|ssh)://|[\w.+-]{1,128}@[\w.-]+|(?:sk-|gh[pousr]_|github_pat_|AKIA|eyJ)[\w.-]+|"""
    r"""[a-z0-9_+/-]{28,}|<<|<think(?:ing)?\b|--(?:auth|key)\b|(?:密钥|令牌|密码|口令))""")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")


def limits(values=None):
    result = {**DEFAULTS, **(values or {})}
    if result.keys() != DEFAULTS.keys() or any(type(v) is not int or not 1 <= v <= 2000 for v in result.values()):
        raise ValueError("content limits must be integers between 1 and 2000")
    return result


def read_policy(directory):
    try:
        path = Path(directory) / "capture.json"
        if path.is_symlink() or path.stat().st_size > 2048:
            return None
        data = json.loads(path.read_text())
        if isinstance(data, dict) and data.get("mode") == "content" and isinstance(data.get("limits"), dict):
            return limits(data["limits"])
    except (OSError, ValueError, TypeError, RecursionError):
        pass
    return None


def save_policy(directory, mode, values):
    from .install import _save
    from .storage import initialize

    policy = {"mode": mode, "limits": limits(values)}
    initialize(directory)
    _save(directory / "capture.json", json.dumps(policy))
    return policy


def excerpt(value, maximum):
    if not isinstance(value, str) or len(value) > 65536:
        return None
    value = _CONTROL.sub(" ", value)
    marker = _SENSITIVE.search(value)
    if marker:
        value = value[:marker.start()] + "[已脱敏]"
    value = re.sub(r"/(?:Users|home)/[^/\s]+", "~", value)
    value = " ".join(value.split())
    if len(value) > maximum:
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
            output = item.get("aggregated_output") or item.get("output") or item.get("content")
            if isinstance(output, str) and len(output) <= 65536:
                error = next((line for line in output.splitlines()
                              if re.search(r"(?i)error:|not found|no such file|permission denied", line)), None)
    fields = {"tool_name": excerpt(label, 64), "target": excerpt(target, policy["command"]),
              "error": excerpt(error, policy["error"])}
    return {k: v for k, v in fields.items() if v}
