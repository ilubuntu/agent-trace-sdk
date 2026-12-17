"""Opt-in smoke benchmark. Uses a synthetic, non-model fixture in an isolated directory."""
import json
import os
import shlex
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from statistics import quantiles
from unittest.mock import patch

from agent_trace import TraceSDK
from agent_trace.install import configure, CONFIG


def measure(path):
    with TraceSDK("probe") as sdk:
        ready = threading.Event()
        sdk.on_change(lambda c: ready.set() if c.data.get("name") == "shell" else None)
        t0 = time.monotonic()
        sdk.ingest("codex", {"type": "item.started", "item": {"type": "command_execution", "id": "tool"}})
        assert ready.wait(1)
        print("Running event after %.2f ms" % ((time.monotonic() - t0) * 1000), flush=True)
        time.sleep(max(0, 5 - (time.monotonic() - t0)))
        sdk.ingest("codex", {"type": "item.completed", "item": {
            "type": "command_execution", "id": "tool", "exit_code": 0}})
        assert not sdk.flush()["pending"]
        trace = sdk.snapshot()[0]
        spans = sdk.snapshot(trace["trace_id"])["spans"]
        assert trace["tools"] == 1 and spans[-1]["status"] == "succeeded"
        print("5s tool updated in place")
    configure(path, "claude-code")
    settings = json.loads((path / CONFIG["claude-code"]).read_text())
    command = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    times = []
    for i in range(80):
        data = json.dumps({"hook_event_name": "PreToolUse", "tool_use_id": str(i), "tool_name": "Read"})
        start = time.perf_counter()
        subprocess.run(shlex.split(command), input=data, text=True, check=True, cwd=path)
        times.append((time.perf_counter() - start) * 1000)
    print("Hook relay process p95 %.2f ms" % quantiles(times, n=100)[94])
    configure(path, "opencode")
    code = """
    import {AgentTrace} from "./.opencode/plugins/agent-trace.js"
    const plugin=await AgentTrace(), times=[]
    for (let i=0; i<200; i++) {
      let start=performance.now()
      await plugin["tool.execute.before"]({sessionID:"x",callID:String(i),tool:"read"})
      times.push(performance.now()-start)
    }
    console.log("Plugin callback p95",times.sort((a,b)=>a-b)[189].toFixed(3),"ms")
    """
    subprocess.run(["node", "--input-type=module", "-e", code], check=True, cwd=path)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, AGENT_TRACE_HOME=d):
        project = Path(d) / "test"
        project.mkdir()
        measure(project)
