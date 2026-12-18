"""Allowlisted diagnostic evidence. Never copy whole native payloads or process environments."""
import os
import re
import shlex
import sys

from .content import excerpt
from .facts import number, obj

INPUTS = {
    "command": ("command", "cmd"), "cwd": ("cwd", "workdir", "workDir"),
    "path": ("filePath", "file_path", "path"), "query": ("query",), "pattern": ("pattern",),
    "glob": ("glob",), "include": ("include",), "offset": ("offset",), "limit": ("limit",),
    "timeout": ("timeout",), "timeout_ms": ("timeout_ms",), "replace_all": ("replace_all", "replaceAll"),
}
ERRORS = (
    ("permission_denied", r"permission denied|access denied|EACCES|EPERM"),
    ("command_not_found", r"command not found|not recognized as .*command"),
    ("file_not_found", r"no such file|ENOENT|file not found"),
    ("timeout", r"timed? ?out|ETIMEDOUT"),
    ("rate_limit", r"rate.limit|too many requests"),
    ("connection_refused", r"ECONNREFUSED|connection refused"),
)


def text(value):
    """Select only explicit visible text blocks from a tool or user message."""
    if isinstance(value, list):
        value = "\n".join(b["text"] for b in value[:32] if isinstance(b, dict)
                          and b.get("type") in ("text", "input_text") and isinstance(b.get("text"), str)
                          and not b.get("synthetic") and not b.get("ignored"))
    return value if isinstance(value, str) else None


def environment():
    return {"platform": sys.platform, "architecture": os.uname().machine if hasattr(os, "uname") else None,
            "collector_python": ".".join(map(str, sys.version_info[:3]))}


def model_info(source):
    provider = source.get("provider") or source.get("providerID") or source.get("provider_id")
    model = source.get("model") or source.get("modelID") or source.get("model_id")
    if isinstance(model, dict):
        provider = model.get("providerID") or provider
        model = model.get("modelID") or model.get("name")
    result = {}
    for name, value in (("model", model), ("provider", provider),
                        ("finish_reason", source.get("finish_reason") or source.get("stop_reason")),
                        ("agent", source.get("agent"))):
        safe = excerpt(value, 128)
        if safe:
            result[name] = safe
    for name in ("temperature", "top_p", "max_tokens"):
        value = source.get(name, obj(source.get("parameters")).get(name))
        if type(value) in (int, float) and 0 <= value < 2**53:
            result[name] = value
    for name in ("time_to_first_token_ms", "time_to_first_chunk_ms"):
        value = number(source.get(name))
        if value is not None and value >= 0:
            result[name] = value
    return result


def _input(args, maximum):
    result = {}
    for field, keys in INPUTS.items():
        value = next((args[k] for k in keys if args.get(k) is not None), None)
        if field == "command" and isinstance(value, list) and all(isinstance(v, str) for v in value):
            value = shlex.join(value)
        if type(value) is bool or number(value) is not None:
            result[field] = value
        elif value and (safe := excerpt(value, maximum if field == "command" else min(maximum, 512))):
            result[field] = safe
    return result


def _output(item, policy):
    result = {}
    shortened = False
    combined = next((item[k] for k in ("output", "aggregated_output", "aggregatedOutput", "content", "result")
                     if item.get(k) is not None), None)
    for key, value in (("stdout", item.get("stdout")), ("stderr", item.get("stderr")), ("result", combined)):
        if isinstance(value, dict):
            value = value.get("text") or value.get("message") or value.get("content")
        value = text(value)
        if value is None:
            continue
        size = policy["error" if key == "stderr" else "result"]
        if len(value) > 65536:
            shortened = True
            continue
        safe = excerpt(value, size, log=True) or ""
        result[key] = safe
        shortened |= len(value.strip()) > size
    if result or shortened:
        result["truncated"] = shortened
    return result


def tool_evidence(item, args, status, code, policy, message):
    details = {}
    params = _input(args, policy["command"])
    if params:
        details["input"] = params
    if status in ("succeeded", "finished", "failed", "cancelled", "rejected"):
        output = _output(item, policy)
        if output:
            details["output"] = output
    if status in ("failed", "rejected", "cancelled"):
        message = message or details.get("output", {}).get("stderr") or details.get("output", {}).get("result")
        reason = next((label for label, pattern in ERRORS if re.search(pattern, message or "", re.I)), None)
        details["error_type"] = reason or (status if status != "failed" else
                                           "nonzero_exit" if code else "tool_error")
    changes = item.get("changes")
    if isinstance(changes, list):
        files = []
        for change in changes[:64]:
            change = obj(change)
            path = excerpt(change.get("path") or change.get("filePath"), min(policy["command"], 512))
            kind = change.get("kind", change.get("type"))
            if path:
                files.append({"path": path, "action": kind if kind in ("add", "delete", "update", "rename")
                              else "change"})
        if files:
            details["changes"] = files
    return details
