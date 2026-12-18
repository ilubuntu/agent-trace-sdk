"""OpenCode plugin and JSONL events."""
from ...facts import TERMINAL, ident, number, obj, status_of
from ..base import Decoder


class OpenCode(Decoder):
    engine = "opencode"
    config = ".opencode/plugins/agent-trace.js"
    executable = "opencode"
    package = "opencode-ai"
    channel = "plugin"
    tool_start = "part_running"

    @staticmethod
    def render_plugin(command):
        import json
        from pathlib import Path
        from ...commands import COMMANDS
        from ...curlmeta import SIGNAL

        template = Path(__file__).with_name("plugin.mjs").read_text()
        for name, value in (("COMMANDS", list(COMMANDS)), ("SIGNAL", SIGNAL), ("RELAY", command)):
            template = template.replace(f"__{name}__", json.dumps(value))
        return template

    def shell_command(self, args, item):
        command, _ = super().shell_command(args, item)
        return command, item.get("command_names")

    def decode_event(self, raw: dict, t: str) -> None:
        props = obj(raw.get("properties"))
        info = obj(props.get("info"))
        part = obj(props.get("part") or raw.get("part"))
        state = obj(part.get("state"))
        self.session = self.session or props.get("sessionID") or part.get("sessionID") or info.get("sessionID")
        if t == "session.created":
            self.session = info.get("id") or self.session
            self.add("session", parent_session=ident(info.get("parentID")))
        elif t == "message.updated" and info.get("role") == "user":
            self.detail(self.add("begin", info.get("id")), task=info.get("prompt") or info.get("parts"))
        elif t == "session.idle" or t == "session.error":
            self.add("end", status="failed" if t == "session.error" else "finished")
        elif t == "model.wait" and raw.get("messageID"):
            self.add("span", raw["messageID"], kind="model_wait", name="model_wait", status="running")
        elif t in ("tool.execute.before", "tool.execute.after"):
            self.tool(raw.get("callID"), raw.get("tool"),
                      "requested" if t.endswith("before") else status_of(raw), raw, inputs=raw.get("args"))
        elif t in ("tool_use", "message.part.updated") and part.get("type", "tool") == "tool":
            st = status_of(state, "finished" if t == "tool_use" else "requested")
            cid = part.get("callID") or part.get("id")
            times = obj(state.get("time"))
            if st in TERMINAL and number(times.get("start")) is not None:
                self.tool(cid, part.get("tool"), "running", at=times["start"], inputs=state.get("input"),
                          step_id=part.get("messageID"))
            self.tool(cid, part.get("tool"), st, state, times.get("end" if st in TERMINAL else "start"),
                      step_id=part.get("messageID"))
        elif t == "text" or part.get("type") == "text":
            times = obj(part.get("time"))
            start, end = number(times.get("start")), number(times.get("end"))
            if part.get("id") and start is not None and not (part.get("synthetic") or part.get("ignored")):
                self.add("span", part["id"], kind="output", name="output", status="running", at=start)
                if end is not None or t == "text":
                    self.add("span", part["id"], kind="output", name="output", status="finished", at=end, visible=part)
        elif t == "reasoning" or part.get("type") == "reasoning":
            times = obj(part.get("time"))
            start, end = number(times.get("start")), number(times.get("end"))
            rid = part.get("id") or self.eid or self.nonce
            if start is not None or (end is None and t != "reasoning"):
                self.add("span", rid, kind="reasoning", name="reasoning", status="running", at=start, visible=part)
            if end is not None or t == "reasoning":
                self.add("span", rid, kind="reasoning", name="reasoning", status="finished", at=end, visible=part)
        elif t == "step_start" or part.get("type") == "step-start":
            self.add("active", at=props.get("time"))
            if part.get("messageID"):
                wait_start = number(part.get("waitStart"))
                if wait_start is not None:
                    self.add("span", part["messageID"], kind="model_wait", name="model_wait",
                             status="running", at=wait_start)
                    self.add("span", part["messageID"], kind="model_wait", name="model_wait",
                             status="finished", at=props.get("time"))
                model = self.add("span", part["messageID"], kind="model", name="model_step",
                                 status="running", at=props.get("time"))
                self.detail(model, model=part)
        elif t == "step_finish" or part.get("type") == "step-finish":
            if part.get("messageID"):
                count = number(obj(part.get("tokens")).get("reasoning"))
                model = self.add("span", part["messageID"], kind="model", name="model_step",
                                 status="finished", at=props.get("time"),
                                 reasoning_tokens=count if count is not None and count >= 0 else None)
                self.detail(model, model={**part, "finish_reason": part.get("reason")})
            counts = self.usage(part.get("tokens"), "model", part.get("id"))
            if part.get("messageID") and counts:
                model["token_usage"] = dict(counts)
                if model.get("reasoning_tokens") is not None:
                    model["token_usage"]["reasoning"] = count
            if t == "step_finish" and part.get("reason") == "stop":
                self.add("end", status="finished")
        elif t == "error":
            self.add("end", status="failed")
        elif t not in ("message.part.updated", "message.updated", "text",
                       "session.status", "message.part.delta", "session.updated"):
            self.add("gap", reason="unknown_event")
        message = part.get("messageID") or raw.get("messageID")
        if message:
            for fact in self.out:
                if fact["kind"] in ("output", "reasoning", "model_wait"):
                    fact["step_id"] = ident(message)
