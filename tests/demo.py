"""Synthetic viewer and loopback-only model for integration tests and README images."""
import json
import os
import sys
import tempfile
import threading
from contextlib import contextmanager, closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from agent_trace.relay import receive
from agent_trace.storage import Receiver, connect, initialize, snapshot
from agent_trace.web import Viewer

REPORT = dict(cause="构建脚本调用 tsc 时未找到可执行文件，导致本次构建失败。",
              evidence="npm run build 返回退出码 127，错误摘要为 sh: tsc: command not found。",
              advice="检查 package.json 中的 typescript 依赖，在项目目录安装开发依赖后重新构建。",
              confidence="高", limitations="未采集依赖清单，无法确认是依赖缺失还是 PATH 配置问题。")


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.records.append((self.path, self.headers.get("Authorization"), data))
        message = self.server.reply or json.dumps(REPORT, ensure_ascii=False)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"choices": [{"message": {"content": message}}]}).encode())


def seed(path):
    initialize(path)

    def emit(turn, ms, **event):
        record = dict(thread_id="demo", turn_id=turn, timestamp=1797559200000 + ms, **event)
        with patch("agent_trace.native.environment", return_value={"platform": "demo", "architecture": "test"}):
            receive(str(path), "codex", json.dumps(record))

    emit("one", 0, type="turn.started")
    emit("one", 1250, type="turn.completed", usage={"input_tokens": 0})
    emit("two", 5000, type="turn.started", prompt="运行构建，检查 TypeScript 依赖是否正常。")
    emit("two", 5050, hook_event_name="PreModelRequest", request_id="req", model="demo-model", temperature=0.2)
    emit("two", 5350, type="item.started", item={"id": "r", "type": "reasoning"})
    emit("two", 6770, type="item.completed", item={"id": "r", "type": "reasoning",
         "summary": [{"type": "summary_text", "text": "检查构建脚本和 TypeScript 依赖"}], "text": "PRIVATE_THOUGHT"})
    emit("two", 7150, hook_event_name="PostModelRequest", request_id="req", status="success",
         usage={"input_tokens": 1840, "output_tokens": 263, "reasoning_tokens": 0})
    emit("two", 7180, type="item.started", item={"id": "cmd", "type": "command_execution",
         "command": "npm run build"})
    emit("two", 9610, type="item.completed", item={"id": "cmd", "type": "command_execution",
         "stderr": "sh: tsc: command not found", "exit_code": 127})
    emit("two", 9860, type="item.started", item={"id": "out", "type": "agent_message"})
    emit("two", 10280, type="item.completed", item={"id": "out", "type": "agent_message",
         "phase": "final_answer", "text": "构建失败。请检查本地的 TypeScript 依赖。"})
    emit("two", 10330, type="turn.failed")


@contextmanager
def demo():
    with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, HOME=temp):
        path = Path(temp) / "demo"
        seed(path)
        with Receiver(path), Viewer(path) as viewer, ThreadingHTTPServer(("127.0.0.1", 0), Model) as model:
            model.records, model.reply = [], None
            for server in (viewer, model):
                threading.Thread(target=server.serve_forever, args=(.02,), daemon=True).start()
            try:
                with closing(connect(path)) as db:
                    trace = snapshot(db)["traces"][0]
                yield viewer, model, trace
            finally:
                viewer.shutdown()
                model.shutdown()


if __name__ == "__main__":
    with demo() as (viewer, model, trace):
        print(json.dumps(dict(origin=viewer.origin, url=f"http://127.0.0.1:{model.server_port}/v1")), flush=True)
        sys.stdin.readline()
