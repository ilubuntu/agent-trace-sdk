import io
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from agent_trace import TraceSDK
from agent_trace.install import CONFIG, configure, doctor
from agent_trace.native import decode
from agent_trace.relay import enqueue, receive
from agent_trace.storage import Receiver, connect, initialize, snapshot, storage_path, updates


def wait_until(check, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(.02)
    raise AssertionError("timed out waiting for local receiver")


class Local(unittest.TestCase):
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

    def test_live_port_default_and_override(self):
        from agent_trace.cli import main
        for options, port in [([], 60628), (["--port", "60629"], 60629), (["--port", "0"], 0)]:
            with patch("agent_trace.cli.Receiver"), patch("agent_trace.web.Viewer", side_effect=KeyboardInterrupt) as viewer:
                self.assertEqual(main(["live", "--project", str(self.project), *options]), 0)
                viewer.assert_called_once_with(self.path, port)

    def test_init_updates_only_unmodified_managed_plugin(self):
        path = self.project / CONFIG["opencode"]
        with patch("agent_trace.install._plugin", return_value="// old plugin"):
            configure(self.project, "opencode")
        self.assertEqual(configure(self.project, "opencode", dry_run=True)["state"], "update")
        self.assertEqual(path.read_text(), "// old plugin")
        self.assertEqual(configure(self.project, "opencode")["state"], "update")
        self.assertEqual(configure(self.project, "opencode")["state"], "installed")
        path.write_text("// user edits")
        with self.assertRaises(ValueError):
            configure(self.project, "opencode")
        self.assertEqual(path.read_text(), "// user edits")

    def test_config_preserves_other_hooks_and_user_edits(self):
        for agent in ("codex", "claude-code"):
            cfg = self.project / CONFIG[agent]
            cfg.parent.mkdir()
            existing = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "other"}]}]},
                        "unrelated": 42}
            cfg.write_text(json.dumps(existing))
            configure(self.project, agent, dry_run=True)
            self.assertFalse((self.path / (agent + ".json")).exists())
            self.assertEqual(json.loads(cfg.read_text()), existing)
            configure(self.project, agent)
            configure(self.project, agent)
            managed = json.loads(cfg.read_text())
            self.assertEqual(len(managed["hooks"]["Stop"]), 2)
            self.assertTrue(doctor(self.project, agent)["configured"])
            managed["more"] = True
            cfg.write_text(json.dumps(managed))
            configure(self.project, agent, uninstall=True)
            self.assertEqual(json.loads(cfg.read_text()), dict(existing, more=True))

    def test_refuse_conflict_and_symlink(self):
        configure(self.project, "codex")
        config = self.project / CONFIG["codex"]
        config.write_text(config.read_text().replace('"timeout": 1', '"timeout": 2'))
        with self.assertRaises(ValueError):
            configure(self.project, "codex", uninstall=True)
        (self.project / ".claude").symlink_to(self.project / ".codex")
        with self.assertRaises(ValueError):
            configure(self.project, "claude-code")

    def test_cold_queue_recovery_cursor_replay_and_privacy(self):
        configure(self.project, "claude-code")
        secret = "synth-private-123"
        evt = dict(tool_use_id=secret, tool_name="Bash", session_id=secret, tool_input={"command": secret},
                   tool_response={"exit_code": 1, "text": secret})
        for kind in ("UserPromptSubmit", "PreToolUse"):
            r = self.hook(dict(evt, hook_event_name=kind))
            self.assertEqual((r.stdout, r.stderr), ("", ""))
        self.assertEqual(doctor(self.project, "claude-code")["host"], "events_observed")
        with Receiver(self.path), closing(connect(self.path)) as db:
            t = wait_until(lambda: next((x for x in snapshot(db)["traces"] if x["tools"]), None))
            state = snapshot(db, t["trace_id"])
            self.assertEqual(state["spans"][-1]["status"], "requested")
        self.hook(dict(evt, hook_event_name="PostToolUseFailure"))
        with Receiver(self.path), closing(connect(self.path)) as db:
            def changed():
                return [x for x in updates(db, state["cursor"]) if x[1] == "span.upsert"]
            after = wait_until(changed)
            self.assertEqual(json.loads(after[0][2])["status"], "failed")
            self.assertEqual(len(snapshot(db)["traces"]), 1)
            self.assertEqual(snapshot(db)["traces"][0]["tools"], 1)
        for f in self.path.iterdir():
            if f.is_file():
                self.assertNotIn(secret.encode(), f.read_bytes())

    def test_same_inputs_via_hook_and_embedded(self):
        configure(self.project, "codex")
        events = [dict(hook_event_name=kind, session_id="ses", turn_id="turn", tool_name="Read",
                       tool_use_id="one", tool_response={"exit_code": 0}) for kind in
                  ["UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"]]
        with TraceSDK(self.path.name) as sdk:
            for e in events:
                self.hook(e, "codex")
                sdk.ingest("codex", e)
            sdk.flush()
            t = sdk.snapshot()[0]
            with Receiver(self.path), closing(connect(self.path)) as db:
                state = wait_until(lambda: snapshot(db, t["trace_id"]))
                for key in ("session_id", "status", "tools", "failures", "usage", "retries"):
                    self.assertEqual(state["trace"][key], t[key])
                for a, b in zip(sdk.snapshot(t["trace_id"])["spans"], state["spans"], strict=True):
                    for key in ("span_id", "parent_span_id", "name", "status"):
                        self.assertEqual(a[key], b[key])

    @unittest.skipUnless(shutil.which("node"), "node needed to execute generated plugin")
    def test_opencode_step_and_reasoning_keep_only_timing_and_counts(self):
        configure(self.project, "opencode")
        script = """
        import {AgentTrace} from './.opencode/plugins/agent-trace.js'
        const plugin = await AgentTrace()
        const part = {sessionID:'s', messageID:'m', text:'SECRET', metadata:{private:'SECRET'}}
        for (const data of [
          {type:'step-start', id:'a'},
          {type:'reasoning', id:'r', time:{start:1700000000000}},
          {type:'reasoning', id:'r', time:{start:1700000000000, end:1700000001250}},
          {type:'step-finish', id:'b', tokens:{input:20, output:10, reasoning:8}},
        ]) await plugin.event({event:{type:'message.part.updated', properties:{
          time:data.id==='a'?1700000000000:1700000002000, part:{...part,...data}}}})
        """
        subprocess.run(["node", "--input-type=module", "-e", script], cwd=self.project,
                       timeout=4, check=True, capture_output=True)
        with Receiver(self.path), closing(connect(self.path)) as db:
            wait_until(lambda: db.execute("select count(*) from facts").fetchone()[0] == 4)
            trace = snapshot(db)["traces"][0]
            self.assertEqual(trace["tools"], 0)
            self.assertEqual(list(trace["usage"].values()), [{"input": 20, "output": 10}])
            data = snapshot(db, trace["trace_id"])
            self.assertEqual(len(data["spans"]), 3)
            _, step, thought = data["spans"]
            self.assertEqual((step["name"], step["status"], step["reasoning_tokens"]), ("model_step", "finished", 8))
            self.assertEqual(step["ended_at"], "2023-11-14T22:13:22.000Z")
            self.assertEqual((thought["name"], thought["status"]), ("reasoning", "finished"))
            self.assertEqual(thought["started_at"], "2023-11-14T22:13:20.000Z")
            self.assertEqual(thought["ended_at"], "2023-11-14T22:13:21.250Z")
            self.assertNotIn("SECRET", str(db.execute("select * from facts").fetchall()))

    @unittest.skipUnless(shutil.which("node"), "node needed to execute generated plugin")
    def test_real_plugin_module_with_simulated_events(self):
        configure(self.project, "opencode")
        js = self.project / CONFIG["opencode"]
        script = """
        import {AgentTrace} from './.opencode/plugins/agent-trace.js'
        const p = await AgentTrace()
        const info={id:'message',role:'user',sessionID:'session'}
        await p.event({event:{type:'message.updated',properties:{info}}})
        const tool={tool:'bash',callID:'call',sessionID:'session'}
        const args={command:'cat SECRET; echo "text; rm -rf"; cat SECRET; diff a b && ls; git -C . rev-parse --is-inside-work-tree'}
        await p['tool.execute.before'](tool,{args})
        await p.event({event:{type:'message.part.updated',properties:{
              part:{...tool,type:'tool',state:{status:'running',input:args}}}}})
        await p['tool.execute.after'](tool,{metadata:{exit:0}})
        """
        subprocess.run(["node", "--input-type=module", "-e", script], cwd=self.project,
                       timeout=4, check=True, capture_output=True)
        with Receiver(self.path), closing(connect(self.path)) as db:
            wait_until(lambda: db.execute("select count(*) from facts").fetchone()[0] == 4)
            trace = snapshot(db)["traces"][0]
            self.assertEqual(trace["tools"], 1)
            spans = snapshot(db, trace["trace_id"])["spans"]
            self.assertEqual(spans[-1]["status"], "succeeded")
            self.assertIsNotNone(spans[-1]["started_at"])
            self.assertEqual(list(spans[-1]["commands"]), ["cat", "diff", "ls", "git rev-parse"])
            self.assertNotIn("SECRET", repr(db.execute("select data from facts").fetchall()))
        configure(self.project, "opencode", uninstall=True)
        self.assertFalse(js.exists())

    def test_hook_failure_closed_for_data_open_for_execution(self):
        configure(self.project, "codex")
        with closing(connect(self.path, "queue.db")) as db:
            db.execute("BEGIN IMMEDIATE")
            start = time.monotonic()
            r = self.hook({"hook_event_name": "UserPromptSubmit"}, "codex")
            self.assertLess(time.monotonic() - start, 1)
            self.assertEqual(r.stdout, "")
            db.rollback()
        with Receiver(self.path), closing(connect(self.path)) as db:
            wait_until(lambda: snapshot(db)["traces"])
            self.assertIn("transport_loss", snapshot(db)["traces"][0]["gaps"])

    @unittest.skipUnless(shutil.which("node"), "node needed to execute generated plugin")
    def test_curl_observations_survive_plugin_relay_and_replay(self):
        configure(self.project, "opencode")
        script = r"""
        import {AgentTrace} from './.opencode/plugins/agent-trace.js'
        const plugin=await AgentTrace()
        const base='curl -sS -o /dev/null --max-time 20 -w "http=%{http_code}" '
        const direct=base+'--noproxy "*" '
        const url='"https://user:SECRET@example.com/path?key=SECRET"'
        const timeout='curl: (28) operation timed out\nhttp=000\nexit=28\n'
        const inputs=[[direct+url,timeout],[base+url,timeout],
          [direct+url+'; '+direct+'https://SECRET.internal/info','http=200\nhttp=200\nexit=0']]
        for(const [i,[cmd,output]] of inputs.entries()){
          const tool={tool:'bash',sessionID:'session',callID:'c'+i}
          const args={command:cmd+'; echo "exit=$?"'}
          await plugin['tool.execute.before'](tool,{args})
          await plugin['tool.execute.after']({...tool,args},{metadata:{exit:0}})
          const state={input:args,output,status:'completed',metadata:{exit:0}}
          const part={...tool,type:'tool',state}
          await plugin.event({event:{type:'message.part.updated',properties:{part}}})
          await plugin['tool.execute.after']({...tool,args},{output,metadata:{exit:0}})
        }
        """
        subprocess.run(["node", "--input-type=module", "-e", script], cwd=self.project,
                       timeout=4, check=True, capture_output=True)
        with closing(connect(self.path, "queue.db")) as inbox:
            wait_until(lambda: inbox.execute("SELECT count(*) FROM inbox").fetchone()[0] == 12)
            self.assertNotIn("SECRET", repr(inbox.execute("SELECT data FROM inbox").fetchall()))
        for _ in range(2):
            with Receiver(self.path), closing(connect(self.path)) as db:
                trace, = snapshot(db)["traces"]
                self.assertEqual((trace["tools"], trace["failures"]), (3, 2))
                tools = [x for x in snapshot(db, trace["trace_id"])["spans"] if x["name"] == "shell"]
                self.assertEqual([t["status"] for t in tools], ["failed", "failed", "succeeded"])
                self.assertEqual([t["exit_code"] for t in tools], [0, 0, 0])
                calls = [r for t in tools for r in t["curl_requests"]]
                self.assertEqual([r["route"] for r in calls], ["direct", "default", "direct", "direct"])
                self.assertEqual([r["http"] for r in calls], [0, 0, 200, 200])
                self.assertEqual([r["status"] for r in calls], ["timeout", "timeout", "succeeded", "succeeded"])
                self.assertEqual(calls[0]["exit_code"], 28)
                self.assertEqual(calls[0]["target"], "example.com")
                self.assertEqual(calls[0]["timeout_s"], 20)
                self.assertRegex(calls[3]["target"], "^#[0-9a-f]{8}$")
                self.assertNotIn("SECRET", repr(calls))

    def test_isolation_and_double_receiver(self):
        other = self.project.parent / "other"
        other.mkdir()
        second = storage_path(other)
        with Receiver(self.path), Receiver(self.path), Receiver(second), \
             closing(connect(self.path)) as db, closing(connect(second)) as db2:
            receive(str(self.path), "codex", b'{"hook_event_name":"UserPromptSubmit"}')
            wait_until(lambda: snapshot(db)["traces"])
            self.assertEqual(snapshot(db2)["traces"], [])
            self.assertEqual(db.execute("select count(*) from facts").fetchone()[0], 1)

    def test_tail_first_run_includes_spooled_data(self):
        initialize(self.path)
        enqueue(self.path, decode("codex", {"type": "turn.started"}), "codex")
        from agent_trace.cli import main
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            prior = os.umask(0o077)
            try:
                self.assertEqual(main(["tail", "--project", str(self.project), "--json"]), 0)
            finally:
                os.umask(prior)
        self.assertIn("trace.upsert", output.getvalue())
