import io
import json
import shutil
import subprocess
from contextlib import closing, redirect_stdout
from unittest import TestCase, skipUnless

from agent_trace import TraceSDK
from agent_trace.analysis import tool_context
from agent_trace.cli import main
from agent_trace.content import DEFAULTS, read_policy
from agent_trace.install import configure
from agent_trace.storage import Receiver, connect, snapshot
from agent_trace.export import read_export
from tests.cases import ProjectCase, wait_until


class TraceTests(TestCase):
    def collect(self, engine, events, limits=None):
        with TraceSDK("demo", content_limits=limits) as sdk:
            for raw in events:
                self.assertTrue(sdk.ingest(engine, raw))
            self.assertFalse(sdk.flush()["diagnostics"])
            self.assertEqual(len(sdk.snapshot()), 1)
            return sdk.export(trace_id=sdk.snapshot()[0]["trace_id"])

    def test_diagnostic_is_automatic_and_bounded(self):
        events = [
            dict(hook_event_name="UserPromptSubmit", prompt="Build example API_KEY=PRIVATE"),
            dict(hook_event_name="PreModelRequest", request_id="q", model="custom-model", temperature=0),
            dict(hook_event_name="PostModelRequest", request_id="q", usage={"input_tokens": 0}),
            dict(hook_event_name="PreToolUse", tool_use_id="a", tool_name="Bash",
                 tool_input={"command": "make --token PRIVATE", "timeout": 100, "env": {"x": "UNSELECTED"}}),
            dict(hook_event_name="PostToolUse", tool_use_id="a", tool_name="Bash",
                 tool_response=dict(stdout="Unit passed", stderr="permission denied password=PRIVATE", exit_code=1)),
            dict(hook_event_name="Stop", last_assistant_message="Done"),
        ]
        data = self.collect("codex", events, limits={"result": 6})
        self.assertNotIn("UNSELECTED", str(data))
        turn = data["turns"][0]
        self.assertEqual("Build example API_KEY=PRIVATE", turn["task"])
        self.assertEqual(turn["final_answer"], "Done")
        self.assertIn("platform", turn["environment"])
        _, model, tool = turn["spans"]
        self.assertEqual(model["token_usage"], {"input": 0})
        self.assertEqual(model["model_info"]["temperature"], 0)
        self.assertEqual(tool["input"]["timeout"], 100)
        self.assertEqual(tool["output"]["stdout"], "Unit …")
        self.assertTrue(tool["output"]["truncated"])
        self.assertEqual(tool["error_type"], "permission_denied")
        self.assertEqual(tool["model_span_id"], model["span_id"])

    def test_long_logs_retain_error_tail_after_truncation(self):
        log = "Build started\n" + "running build step\n" * 100 + "fatal: no such file\nAPI_KEY=PRIVATE"
        data = self.collect("codex", [dict(type="item.completed", item=dict(
            id="a", type="command_execution", exit_code=1, stderr=log))], limits={"error": 100})
        tool = data["turns"][0]["spans"][-1]
        self.assertIn("API_KEY=PRIVATE", tool["output"]["stderr"])
        self.assertEqual(tool["error_type"], "file_not_found")
        self.assertIn("Build started", tool["output"]["stderr"])
        self.assertIn("fatal: no such file", tool["output"]["stderr"])
        self.assertTrue(tool["output"]["truncated"])
        self.assertEqual(len(tool["output"]["stderr"]), 100)

    def test_tool_scope_and_explicit_retry_chain(self):
        events = [dict(type="turn.started", turn_id="turn", prompt="build"),
                  dict(hook_event_name="PreModelRequest", request_id="req", model="demo"),
                  dict(hook_event_name="PostModelRequest", request_id="req", status="success")]
        for i in range(7):
            item = dict(id=str(i), type="command_execution", command=f"echo test{i}")
            events += [dict(type="item.started", item=item),
                       dict(type="item.completed", item=dict(item, exit_code=1 if i == 3 else 0))]
        events += [dict(type="item.completed", parent_call_id="3",
                        item=dict(id="child", type="command_execution", command="unrelated"))]
        data = self.collect("codex", events)
        key = data["turns"][0]["spans"][5]["span_id"]
        ctx = tool_context(data, key)["context"]
        self.assertIsNone(ctx["recovered"])
        self.assertEqual([s["target"] for s in ctx["previous_tools"]], ["echo test1", "echo test2"])
        self.assertEqual([s["target"] for s in ctx["next_tools"]], ["echo test4", "echo test5"])
        for marker in ("unrelated", "test0", "test6"):
            self.assertNotIn(marker, str(ctx))
        events.append(dict(type="item.completed", retry_of="3", retry_reason="fixed path",
                           item=dict(id="retry", type="command_execution", exit_code=0)))
        ctx = tool_context(self.collect("codex", events), key)["context"]
        self.assertTrue(ctx["recovered"])
        self.assertEqual(ctx["retries"][0]["retry_reason"], "fixed path")

    def test_claude_message_and_visible_result(self):
        events = [dict(type="system", subtype="init"),
                  dict(type="user", message={"content": "check file"}),
                  dict(type="assistant", message={"id": "m", "model": "example", "usage": {"input_tokens": 6},
                       "content": [{"type": "thinking", "thinking": "HIDDEN", "summary": "inspect"},
                                   {"type": "tool_use", "id": "x", "name": "Read", "input": {"file_path": "a.py"}}]}),
                  dict(type="user", message={"content": [{"type": "tool_result", "tool_use_id": "x",
                       "content": [{"type": "text", "text": "file contents"}, {"type": "thinking", "text": "HIDDEN"}]}]}),
                  dict(type="result", subtype="success", result="file checked")]
        data = self.collect("claude-code", events)
        self.assertNotIn("HIDDEN", str(data))
        turn = data["turns"][0]
        self.assertEqual((turn["task"], turn["final_answer"]), ("check file", "file checked"))
        tool = next(s for s in turn["spans"] if s["kind"] == "tool")
        self.assertEqual(tool["output"]["result"], "file contents")
        self.assertEqual(tool["input"]["path"], "a.py")
        self.assertEqual(turn["model_steps"][0]["tool_span_ids"], [tool["span_id"]])
        self.assertIn("inspect", str(tool_context(data, tool["span_id"])))

    def test_mcp_uses_only_allowlisted_inputs_and_visible_blocks(self):
        item = dict(type="mcp_tool_call", id="a", status="completed",
                    arguments={"query": "compiler", "headers": "PRIVATE"},
                    result={"content": [{"type": "text", "text": "found"},
                                        {"type": "image", "data": "PRIVATE"}], "raw": "PRIVATE"})
        data = self.collect("codex", [dict(type="item.completed", item=item)])
        tool = data["turns"][0]["spans"][-1]
        self.assertEqual(tool["input"], {"query": "compiler"})
        self.assertEqual(tool["output"]["result"], "found")
        self.assertNotIn("PRIVATE", str(data))

    def test_reported_changes_only(self):
        turn = self.collect("codex", [dict(type="item.completed", item=dict(
            id="a", type="file_change", status="completed", changes=[{"path": "src/main.py", "kind": "update",
                                                                       "diff": "PRIVATE"}]))])["turns"][0]
        self.assertNotIn("PRIVATE", str(turn))
        self.assertEqual(turn["file_changes"][0]["path"], "src/main.py")


class ProjectTests(ProjectCase):
    def test_limits_without_a_mode(self):
        args = ["capture", "--project", str(self.project)]
        self.assertEqual(read_policy(self.path), DEFAULTS)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(args + ["--reasoning", "120"]), 0)
            self.assertEqual(main(args + ["--command", "200"]), 0)
        self.assertEqual(read_policy(self.path), dict(DEFAULTS, reasoning=120, command=200))
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(args), 0)
        self.assertEqual(json.loads(output.getvalue()), {"limits": read_policy(self.path)})

    @skipUnless(shutil.which("node"), "needs node")
    def test_opencode_plugin(self):
        configure(self.project, "opencode")
        script = """
        import {AgentTrace} from './.opencode/plugins/agent-trace.js'
        const p = await AgentTrace(), sessionID='session', messageID='m'
        const message = {id:'user',role:'user',sessionID}
        const event = (type,properties) => p.event({event:{type,properties}})
        await p['chat.message']({sessionID},{message,parts:[{type:'text',text:'run tests'},
          {type:'text',text:'HIDDEN',synthetic:true}]})
        await event('message.updated',{info:message})
        await event('message.updated',{info:{role:'assistant',sessionID,id:messageID,agent:'worker',
          parentID:'user',modelID:'demo',providerID:'local'}})
        await p['chat.params']({sessionID,message,agent:'worker'},{temperature:0.5,options:{secret:'HIDDEN'}})
        for(const part of [
          {type:'step-start',id:'a'},
          {type:'reasoning',id:'r',text:'HIDDEN',summary:'check',time:{start:10,end:20}},
          {type:'tool',id:'t',callID:'tool',tool:'bash',state:{input:{command:'make test'},
           status:'completed',output:'<path>/Users/demo/project/src/agent_trace/engines/opencode/adapter.py</path> passed',metadata:{exit:0},time:{start:20,end:30}}},
          {type:'text',id:'text',text:'done',time:{start:31,end:32}},
          {type:'step-finish',id:'b',reason:'stop',tokens:{input:7,output:3,cache:{read:0,write:4}}}
        ]) await event('message.part.updated',{part:{sessionID,messageID,...part}})
        await event('session.idle',{sessionID})
        """
        subprocess.run(["node", "--input-type=module", "-e", script], cwd=self.project,
                       timeout=5, check=True, capture_output=True)
        with Receiver(self.path), closing(connect(self.path)) as db:
            wait_until(lambda: db.execute("select count(*) from facts").fetchone()[0] == 8)
            traces = snapshot(db)["traces"]
            self.assertEqual(len(traces), 1)
            turn = read_export(db, "trace", traces[0]["trace_id"])["turns"][0]
            self.assertNotIn("HIDDEN", str(db.execute("SELECT * FROM facts").fetchall()))
            self.assertEqual((turn["task"], turn["final_answer"]), ("run tests", "done"))
            self.assertEqual(turn["coverage"]["linked_tools"], 1)
            model = next(s for s in turn["spans"] if s["kind"] == "model")
            self.assertEqual(model["model_info"]["temperature"], .5)
            self.assertEqual(model["token_usage"]["cached"], 0)
            self.assertIn("<path>/Users/demo/project/src/agent_trace/engines/opencode/adapter.py</path> passed", str(turn))
