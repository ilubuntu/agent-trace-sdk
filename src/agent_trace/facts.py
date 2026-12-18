"""Allow-listed facts shared by the embedded SDK and the isolated relay."""
import hashlib
import json
import time

from .content import DEFAULTS, excerpt, public_text, tool_details
from .commands import _command_parts, command_summary, curl_requests

TOOLS = {
    "bash": "shell", "shell": "shell", "exec_command": "shell",
    "command_execution": "shell", "commandexecution": "shell",
    "read": "read", "readfile": "read", "edit": "edit", "write": "write",
    "apply_patch": "edit", "file_change": "edit", "filechange": "edit",
    "grep": "search", "glob": "search", "search": "search", "websearch": "search",
    "web_search": "search", "webfetch": "fetch", "task": "delegate",
    "agent": "delegate", "collab_tool_call": "delegate", "collabagenttoolcall": "delegate",
    "dynamictoolcall": "tool", "dynamic_tool_call": "tool",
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
    if item.get("status") in ("cancelled", "canceled", "interrupted", "rejected", "denied"):
        return STATUS[item["status"]]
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


class FactBuilder:
    """Build allowlisted fields that may cross the queue, one input record at a time."""

    policy = DEFAULTS

    def __init__(self, engine: str, raw: dict, stream: str, channel: str):
        self.engine = engine
        self.stream = ident(stream)
        self.source = channel
        self.retry = ident(raw.get("retry_of"))
        self.nonce = time.time_ns()
        self.now = self.nonce // 1_000_000
        self.stamp = number(raw.get("timestamp"), raw.get("timestamp_ms"))
        if self.stamp is not None and 1_000_000_000 <= self.stamp < 10_000_000_000:
            self.stamp *= 1000
        self.session = raw.get("sessionID") or raw.get("session_id") or raw.get("thread_id") or raw.get("threadId")
        self.turn = raw.get("turn_id") or obj(raw.get("turn")).get("id")
        self.parent = raw.get("parent_tool_use_id") or raw.get("parent_call_id")
        self.agent_id = raw.get("agent_id")
        self.seq = number(raw.get("seq"), raw.get("sequence_number"))
        self.eid = raw.get("event_id") or raw.get("uuid")
        self.attempt = number(raw.get("attempt"))
        self.out = []

    def add(self, op, native=None, *, kind="agent", name="agent", status=None, at=None, visible=None, **extra):
        if kind == "reasoning":
            extra["reasoning_limit"] = self.policy["reasoning"]
        if visible and kind in ("reasoning", "output"):
            if kind == "reasoning":
                text = public_text(visible.get("summary"), "summary_text")
            else:
                text = visible.get("text") or public_text(visible.get("content"), "output_text")
            summary = excerpt(text, self.policy[kind])
            if summary:
                extra["public_summary"] = summary
        fact = dict(engine=self.engine, channel=self.source, nonce=self.nonce, stream=self.stream,
                    session=ident(self.session), turn=ident(self.turn), parent=ident(self.parent),
                    agent_id=ident(self.agent_id), native=ident(native), eid=ident(self.eid),
                    seq=self.seq, op=op, kind=kind, name=name, status=status, observed=self.now,
                    at=number(at, self.stamp), retry=self.retry, attempt=self.attempt, **extra)
        self.out.append(fact)
        return fact

    def shell_command(self, args, item):
        return args.get("command") or args.get("cmd"), None

    def tool(self, cid, label, state, data=None, at=None, *, inputs=None, step_id=None):
        item = obj(data)
        code = number(item.get("exit_code"), item.get("exitCode"), item.get("exit"),
                      obj(item.get("metadata")).get("exit"))
        if code is not None and state in TERMINAL and state not in {"cancelled", "rejected"}:
            state = "failed" if code else "succeeded"
        name = tool_name(label)
        summary = {}
        requests = None
        args = obj(inputs) if inputs is not None else (obj(item.get("input")) or item)
        if name == "shell":
            command, names = self.shell_command(args, item)
            parts = _command_parts(command) if isinstance(command, str) else []
            summary = command_summary(command, names, parts=parts)
            if "curl" in summary:
                requests = curl_requests(item, parts, code, state in TERMINAL)
                if requests and state in TERMINAL and state not in {"cancelled", "rejected"}:
                    if any(r["status"] in ("failed", "timeout") for r in requests):
                        state = "failed"
                    elif state == "succeeded" and any(r["status"] == "unknown" for r in requests):
                        state = "finished"
        from .diagnostic import tool_evidence
        if inputs is None and not item.get("input") and obj(item.get("arguments")):
            args = item["arguments"]
        details = tool_details(label, args, item, state, self.policy)
        details.update(tool_evidence(item, args, state, code, self.policy, details.get("error")))
        return self.add("span", cid, kind="tool", name=name, status=state, code=code, at=at,
                        commands=summary or None, curl_requests=requests, step_id=ident(step_id), **details)

    def usage(self, data, scope="turn", native=None, mode="cumulative"):
        data = obj(data)
        if data.get("mode") == "delta":
            mode = "delta"
        counts = {}
        for key, variants in (("input", ("input", "input_tokens", "inputTokens")),
                              ("output", ("output", "output_tokens", "outputTokens")),
                              ("cached", ("cached_input_tokens", "cache_read_input_tokens", "cachedInputTokens")),
                              ("reasoning", ("reasoning_output_tokens", "reasoningOutputTokens", "reasoning_tokens"))):
            n = number(*(data.get(v) for v in variants))
            if n is not None and n >= 0:
                counts[key] = n
        cache = obj(data.get("cache"))
        for key, n in (("cached", number(cache.get("read"))),
                       ("cache_write", number(cache.get("write"), data.get("cache_creation_input_tokens")))):
            if n is not None and n >= 0:
                counts.setdefault(key, n)
        if "reasoning" not in counts:
            n = number(obj(data.get("output_tokens_details")).get("reasoning_tokens"))
            if n is not None and n >= 0:
                counts["reasoning"] = n
        if counts:
            self.add("usage", native, scope=scope, counts=counts, mode=mode)
        return counts
