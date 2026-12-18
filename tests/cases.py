import json
import os
import shlex
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_trace import TraceSDK
from agent_trace.install import CONFIG
from agent_trace.storage import storage_path


class Bus:
    def __init__(self):
        self.listeners = []

    def subscribe(self, callback):
        self.listeners.append(callback)
        return lambda: self.listeners.remove(callback)

    def emit(self, event):
        for callback in self.listeners[:]:
            callback(event)


def item(stage, call="x", **extra):
    return {"type": "item." + stage, "item": {"type": "command_execution", "id": call, **extra}}


class SDKCase(unittest.TestCase):
    def setUp(self):
        self.sdk = TraceSDK("test")
        self.addCleanup(self.sdk.close)
        self.events = []
        self.changes = []
        self.sdk.on_event(self.events.append)
        self.sdk.on_change(self.changes.append)

    def feed(self, *events, engine="codex", stream="default"):
        for event in events:
            self.assertTrue(self.sdk.ingest(engine, event, stream=stream))
        report = self.sdk.flush()
        self.assertEqual(report["pending"], 0)
        self.assertNotIn("decode_failed", report["diagnostics"])

    def state(self, index=0):
        tid = self.sdk.snapshot()[index]["trace_id"]
        s = self.sdk.snapshot(tid)
        return s["trace"], [x for x in s["spans"] if x["parent_span_id"]]


def wait_until(check, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(.02)
    raise AssertionError("timed out waiting for local receiver")


class ProjectCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name) / "project with 'quote"
        self.project.mkdir()
        env = patch.dict(os.environ, AGENT_TRACE_HOME=str(Path(temp.name) / "data"))
        env.start()
        self.addCleanup(env.stop)
        self.path = storage_path(self.project)

    def hook(self, event, engine="claude-code"):
        data = json.loads((self.project / CONFIG[engine]).read_text())
        command = data["hooks"][event["hook_event_name"]][-1]["hooks"][0]["command"]
        return subprocess.run(shlex.split(command), input=json.dumps(event), cwd=self.project,
                              capture_output=True, text=True, check=True, timeout=3)
