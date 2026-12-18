"""Adapter contract and common project hook events."""
from ..content import excerpt
from ..diagnostic import model_info, text
from ..facts import FactBuilder, digest, obj, status_of

COMMON_HOOKS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PermissionRequest",
                "PostToolUse", "SubagentStart", "SubagentStop", "Stop")


class Decoder(FactBuilder):
    """Declare one engine's integration and normalize its native events."""

    engine: str
    config: str
    executable: str
    package: str
    tool_start: str
    hooks = ()
    channel = "hook"
    hint = "Verify project trust and plugin settings. Start a fresh session."
    link_model_steps = False
    transcript_source = None
    block_tracker = None

    @staticmethod
    def accepts(directory, raw):
        return True

    @staticmethod
    def supplement(db, raw, policy):
        """Return earlier facts and an optional checkpoint for the same transaction."""
        return [], None

    def __init__(self, raw: dict, stream: str, channel: str):
        super().__init__(self.engine, raw, stream, channel)

    def decode_event(self, raw: dict, t: str) -> None:
        raise NotImplementedError

    def hook_response(self, response):
        if isinstance(response, str):
            return {"output": response}
        return obj(response)

    def detail(self, fact, *, task=None, answer=None, model=None):
        for key, value, limit in (("task", task, "task"), ("final_answer", answer, "output")):
            safe = excerpt(text(value), self.policy[limit])
            if safe:
                fact[key] = safe
        if model and (info := model_info(model)):
            fact["model_info"] = info

    def decode_hook(self, raw: dict, t: str) -> None:
        cid = raw.get("tool_use_id") or raw.get("call_id")
        if t == "SessionStart":
            self.add("session")
        elif t == "UserPromptSubmit":
            self.detail(self.add("begin"), task=raw.get("prompt"))
        elif t in ("Stop", "Interrupt", "StopFailure"):
            end = self.add("end", status={"Interrupt": "cancelled", "StopFailure": "failed"}.get(t, "finished"))
            if t == "Stop":
                self.detail(end, answer=raw.get("last_assistant_message"))
        elif t in ("SubagentStart", "SubagentStop"):
            self.agent_id = raw.get("parent_agent_id")
            self.add("span", raw.get("agent_id"), name="subagent",
                     status="running" if t == "SubagentStart" else "finished")
        elif t in ("PreToolUse", "PermissionRequest", "PostToolUse", "PostToolUseFailure", "PermissionDenied"):
            data = self.hook_response(raw.get("tool_response"))
            state = {"PreToolUse": "requested", "PermissionRequest": "waiting",
                     "PostToolUseFailure": "failed", "PermissionDenied": "rejected"}.get(t)
            if t in ("PostToolUseFailure", "PermissionDenied"):
                data = dict(data, error=raw.get("error") or data.get("error"))
            inputs = obj(raw.get("tool_input"))
            if raw.get("cwd") and not any(k in inputs for k in ("cwd", "workdir", "workDir")):
                inputs = dict(inputs, cwd=raw["cwd"])
            self.tool(cid, raw.get("tool_name"), state or status_of(data), data, inputs=inputs)
        elif t in ("PreModelRequest", "PostModelRequest"):
            mid = raw.get("request_id") or raw.get("model_request_id")
            model = self.add("span", mid, kind="model", name="model",
                             status="running" if t == "PreModelRequest" else status_of(raw))
            self.detail(model, model=raw)
            # A retry can reuse its request ID, but each attempt has its own cost.
            usage_id = digest(mid, self.attempt) if mid and self.attempt is not None else mid or self.nonce
            counts = self.usage(raw.get("token_usage") or raw.get("usage"), "model", usage_id)
            if counts:
                model["token_usage"] = counts
                model["reasoning_tokens"] = counts.get("reasoning")
        else:
            self.add("gap", reason="unknown_hook")
