"""A host-owned single-consumer stream. No network or credentials required."""
import time
from agent_trace import TraceSDK


def host_stream():
    yield {"type": "thread.started", "thread_id": "demo"}
    yield {"type": "turn.started"}
    yield {"type": "item.started", "item": {"type": "command_execution", "id": "check"}}
    time.sleep(5)  # Stand-in for slow work owned by the application.
    yield {"type": "item.completed", "item": {"type": "command_execution", "id": "check", "exit_code": 0}}
    yield {"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 4}}


def update(change):
    if change.type == "span.upsert":
        data = change.data
        print(data["name"], data["status"], data["span_id"], flush=True)


if __name__ == "__main__":
    with TraceSDK(project="example") as sdk:
        sdk.on_change(update)
        for raw in host_stream():
            sdk.ingest("codex", raw)
            # Continue processing the same raw event here.
        print(sdk.flush())
        print(sdk.snapshot())
