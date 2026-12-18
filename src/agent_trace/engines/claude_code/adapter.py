"""Claude Code hooks, message content blocks and streaming events."""
from ...diagnostic import text
from ...facts import ident, number, obj, status_of
from ..base import COMMON_HOOKS, Decoder
from .blocks import MessageBlocks


class ClaudeCode(Decoder):
    block_tracker = MessageBlocks
    engine = "claude-code"
    config = ".claude/settings.local.json"
    executable = "claude"
    package = "@anthropic-ai/claude-code"
    hooks = COMMON_HOOKS + ("PostToolUseFailure",)
    tool_start = "tool_progress_only"

    def decode_event(self, raw: dict, t: str) -> None:
        msg = obj(raw.get("message"))
        if t == "system" and raw.get("subtype") == "init":
            self.add("begin")
        elif t in ("assistant", "user"):
            blocks = msg.get("content")
            mid = msg.get("id") if t == "assistant" else None
            if t == "user" and text(blocks):
                self.detail(self.add("active"), task=blocks)
            for index, block in enumerate(blocks if isinstance(blocks, list) else []):
                block = obj(block)
                if block.get("type") == "tool_use":
                    self.tool(block.get("id"), block.get("name"), "requested", inputs=block.get("input"), step_id=mid)
                elif block.get("type") == "tool_result":
                    self.tool(block.get("tool_use_id"), None, status_of(block, "succeeded"), block)
                elif t == "assistant" and block.get("type") in ("thinking", "redacted_thinking"):
                    self.add("thinking_summary", msg.get("id"), kind="reasoning", name="reasoning",
                             status="finished", index=index, step_id=ident(mid), visible=block if block["type"] == "thinking" else None)
                elif t == "assistant" and block.get("type") == "text" and block.get("text"):
                    self.add("text_summary", msg.get("id"), kind="output", name="output",
                             status="finished", index=index, step_id=ident(mid), visible=block)
            counts = self.usage(msg.get("usage"), "model", msg.get("id"))
            if mid:
                model = self.add("span", mid, kind="model", name="model_step", status="finished")
                self.detail(model, model=msg)
                if counts:
                    model["token_usage"] = counts
        elif t == "tool_progress":
            self.tool(raw.get("tool_use_id"), raw.get("tool_name"), "running")
        elif t == "result":
            self.usage(raw.get("usage"))
            success = raw.get("subtype") == "success" and not raw.get("is_error")
            end = self.add("end", status="succeeded" if success else "failed")
            if success:
                self.detail(end, answer=raw.get("result"))
        elif t == "stream_event":
            event = obj(raw.get("event"))
            block = obj(event.get("content_block"))
            if block.get("type") == "tool_use":
                self.tool(block.get("id"), block.get("name"), "requested", inputs=block.get("input"))
            elif event.get("type") == "message_start":
                self.add("message_start", obj(event.get("message")).get("id"))
            elif event.get("type") == "content_block_start" and block.get("type") in ("thinking", "redacted_thinking"):
                self.add("thinking_start", kind="reasoning", name="reasoning", status="running",
                         index=number(event.get("index")), visible=block if block["type"] == "thinking" else None)
            elif event.get("type") == "content_block_start" and block.get("type") == "text":
                self.add("text_start", kind="output", name="output", status="running", index=number(event.get("index")), visible=block)
            elif event.get("type") == "content_block_stop":
                self.add("block_stop", kind="reasoning", name="reasoning", status="finished",
                         index=number(event.get("index")))
        elif t not in ("system", "rate_limit_event", "auth_status"):
            self.add("gap", reason="unknown_event")
