"""Dispatch native events to the same decoder for SDK and relay ingestion."""
from .commands import COMMANDS, command_summary
from .engines import AGENTS, ENGINES
from .facts import STATUS, TERMINAL, TOOLS, digest, ident, number, obj, status_of, tool_name

# Preserve the original import locations for clients of the native decoder.
__all__ = ["AGENTS", "COMMANDS", "STATUS", "TERMINAL", "TOOLS", "command_summary",
           "decode", "digest", "ident", "number", "obj", "status_of", "tool_name"]


def decode(engine: str, raw: dict, *, stream="default", channel="sdk", policy=None) -> list[dict]:
    """Return sanitized facts. Content excerpts require an explicit capture policy."""
    if engine not in ENGINES or not isinstance(raw, dict):
        raise ValueError("unsupported engine or event")
    t = raw.get("hook_event_name") or raw.get("type")
    if not isinstance(t, str):
        raise ValueError("missing event type")
    decoder = ENGINES[engine](raw, stream, channel)
    decoder.policy = policy
    if raw.get("hook_event_name"):
        decoder.decode_hook(raw, t)
    else:
        decoder.decode_event(raw, t)
    if policy and raw.get("error"):
        from .content import excerpt
        error = raw["error"]
        message = excerpt(error.get("message") if isinstance(error, dict) else error, policy["error"])
        if message:
            for fact in decoder.out:
                if fact["status"] == "failed":
                    fact.setdefault("error", message)
    return decoder.out
