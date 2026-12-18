"""Codex project hooks, CLI JSONL, app server events and transcript items."""
import os

from ...facts import TOOLS, digest, number, obj, status_of
from ..base import COMMON_HOOKS, Decoder


def project_matches(directory, cwd):
    # An internal Codex thread can inherit another project's hooks. Compare
    # canonical ancestors with the project digest before opening any transcript.
    if not isinstance(cwd, str) or not os.path.isabs(cwd):
        return False
    current = os.path.realpath(cwd)
    project = os.path.basename(os.path.normpath(directory))
    while digest(current) != project:
        parent = os.path.dirname(current)
        if parent == current:
            return False
        current = parent
    return True


class Codex(Decoder):
    engine = "codex"
    config = ".codex/hooks.json"
    executable = "codex"
    package = "@openai/codex"
    hooks = COMMON_HOOKS + ("Interrupt", "PreModelRequest", "PostModelRequest", "SessionEnd")
    tool_start = "item_started_or_completed_timing"
    hint = "Review project trust and /hooks in Codex. Start a fresh session."
    link_model_steps = True
    transcript_source = "codex_item"

    @staticmethod
    def refresh_snapshots(db, tid, trace, nodes):
        # An older viewer may have received new hook facts. Repair its cached
        # snapshots on restart without replaying SSE notifications.
        import json

        if trace.get("end_reason"):
            payload = json.dumps(trace, separators=(",", ":"))
            db.execute("UPDATE traces SET data=? WHERE tid=? AND data<>?", (payload, tid, payload))
        for sid, node in nodes.items():
            if any(k in node for k in ("timing_source", "token_usage", "permission_at", "step_id", "incomplete")):
                payload = json.dumps(node, separators=(",", ":"))
                db.execute("UPDATE spans SET data=? WHERE sid=? AND tid=? AND data<>?",
                           (payload, sid, tid, payload))

    @staticmethod
    def accepts(directory, raw):
        return "cwd" not in raw or project_matches(directory, raw["cwd"])

    @staticmethod
    def supplement(db, raw, policy):
        if not raw.get("transcript_path"):
            return [], None
        from functools import partial
        from .items import checkpoint, collect
        extra, cursor = collect(db, raw, policy)
        return extra, partial(checkpoint, db, cursor) if cursor else None

    def shell_command(self, args, item):
        command, _ = super().shell_command(args, item)
        if isinstance(command, list) and all(isinstance(v, str) for v in command):
            import shlex
            command = shlex.join(command[:64])
        return command, None

    def hook_response(self, response):
        # A string alone cannot establish a command exit status.
        return {"output": response} if isinstance(response, str) else obj(response)

    def decode_hook(self, raw: dict, t: str) -> None:
        if t == "SessionEnd":
            # The reducer checks whether this session has an outstanding turn.
            if self.session and not self.agent_id:
                self.add("end", status="finished", reason="session_end")
            return
        if t in ("PreModelRequest", "PostModelRequest"):
            self.attempt = number(raw.get("attempt_number"), self.attempt)
        super().decode_hook(raw, t)
        if t == "PermissionRequest" and not (raw.get("tool_use_id") or raw.get("call_id")):
            self.out[-1]["permission_point"] = True

    def decode_event(self, raw: dict, t: str) -> None:
        t = t.replace("/", ".")
        if t == "event_msg":
            payload = obj(raw.get("payload"))
            if payload.get("type") != "item_completed":
                return
            self.session, self.turn = payload.get("thread_id"), payload.get("turn_id")
            item = obj(payload.get("item"))
            start, end = number(payload.get("started_at_ms")), number(payload.get("completed_at_ms"))
            label = str(item.get("type", "")).lower()
            key = item.get("id")
            if not key or not self.session or not self.turn or end is None or end <= 0:
                return
            if start is not None and not 0 < start <= end:
                start = None
            if label in ("reasoning", "agentmessage", "agent_message"):
                name = "reasoning" if label == "reasoning" else "output"
                if start is not None:
                    self.add("span", key, kind=name, name=name, status="running", at=start)
                self.add("span", key, kind=name, name=name, status="finished", at=end, visible=item)
            elif label in TOOLS:
                if start is not None:
                    self.tool(key, label, "running", at=start)
                self.tool(key, label, status_of(item), item, end)
            return
        item = obj(raw.get("item"))
        if t == "thread.started":
            self.session = self.session or obj(raw.get("thread")).get("id")
            self.add("session")
        elif t == "turn.started":
            self.add("begin")
        elif t in ("turn.completed", "turn.failed"):
            self.usage(raw.get("usage"))
            self.add("end", status="failed" if t == "turn.failed" else status_of(obj(raw.get("turn")), "succeeded"))
        elif t == "thread.tokenUsage.updated":
            data = obj(raw.get("tokenUsage"))
            self.usage(data.get("total"), "session")
            self.usage(data.get("last"), "model", raw.get("request_id"))
        elif t in ("item.started", "item.updated", "item.completed"):
            label = str(item.get("type", "")).lower()
            if label in TOOLS:
                state = status_of(item) if t == "item.completed" else "running"
                self.tool(item.get("id"), label, state, item)
            elif label == "reasoning" and t != "item.updated":
                self.add("span", item.get("id"), kind="reasoning", name="reasoning",
                         status="finished" if t == "item.completed" else "running", visible=item)
            elif label in ("agent_message", "agentmessage") and t != "item.updated":
                self.add("span", item.get("id"), kind="output", name="output",
                         status="finished" if t == "item.completed" else "running", visible=item)
            elif label == "error":
                # Codex can emit a model metadata warning before the first turn.
                self.add("notice", reason="source_notice")
            # Codex CLI emits tool_call around the typed item for the same invocation.
            elif label not in {"tool_call", "toolcall", "reasoning", "agent_message", "agentmessage", "plan", "usermessage",
                               "todo_list", "contextcompaction"}:
                self.add("gap", reason="unknown_item")
        elif t == "error":
            self.add("gap", reason="source_error")
        elif "delta" not in t.lower():
            self.add("gap", reason="unknown_event")
