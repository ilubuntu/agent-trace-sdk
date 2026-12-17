"""Fixture for measure_browser.cjs. All state lives in a private temporary directory."""
import os
import tempfile
import threading
import time
from contextlib import closing
from pathlib import Path

from agent_trace.native import decode
from agent_trace.relay import enqueue
from agent_trace.storage import Receiver, connect
from agent_trace.web import Viewer


def load(path, count):
    with Receiver(path) as receiver, Viewer(path) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        print(server.origin, flush=True)
        if input() != "start":
            return
        start = time.monotonic()
        for i in range(count):
            time.sleep(max(0, start + i * .01 - time.monotonic()))
            event = {"type": "item.updated", "thread_id": f"thread_{i % 10}",
                     "turn_id": f"turn_{i % 10}", "seq": i,
                     "item": {"id": "sample", "type": "command_execution"}}
            enqueue(path, decode("codex", event), "codex")
            if i % 1000 == 0:
                receiver.check()
        time.sleep(1)
        with closing(connect(path)) as db:
            totals = [db.execute("SELECT count(*) FROM " + table).fetchone()[0]
                      for table in ("facts", "traces", "spans")]
            print("facts, traces, spans", *totals, flush=True)
        input()
        server.shutdown()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        load(Path(directory) / "benchmark", int(os.environ.get("TRACE_TEST_SECONDS", 600)) * 100)
