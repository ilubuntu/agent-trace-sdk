import json
import shutil
import subprocess
import unittest
from contextlib import closing
from unittest.mock import patch

from agent_trace.install import CONFIG, configure
from agent_trace.relay import receive
from agent_trace.storage import Receiver, connect, delete_records, initialize, snapshot

from tests.cases import ProjectCase, SDKCase, wait_until


class OpenCodeSDKTests(SDKCase):
    def test_opencode_nested_session_and_tool(self):
        self.feed({"type": "step_start", "sessionID": "s"},
                  {"type": "session.created", "properties": {"info": {"id": "child", "parentID": "s"}}},
                  {"type": "step_start", "sessionID": "child"},
                  {"type": "tool_use", "sessionID": "child", "part": {
                      "tool": "bash", "callID": "call", "state": {"status": "completed", "metadata": {"exit": 0},
                      "time": {"start": 1700000000000, "end": 1700000005000}}}},
                  {"type": "session.idle", "sessionID": "child"}, engine="opencode")
        t, nodes = self.state()
        self.assertEqual(len(self.sdk.snapshot()), 1)
        self.assertEqual(nodes[1]["parent_span_id"], nodes[0]["span_id"])
        self.assertEqual((t["status"], nodes[1]["exit_code"]), ("running", 0))


class OpenCodeProjectTests(ProjectCase):
    def test_init_updates_only_unmodified_managed_plugin(self):
        path = self.project / CONFIG["opencode"]
        with patch("agent_trace.engines.opencode.OpenCode.render_plugin", return_value="// old plugin"):
            configure(self.project, "opencode")
        self.assertEqual(configure(self.project, "opencode", dry_run=True)["state"], "update")
        self.assertEqual(path.read_text(), "// old plugin")
        self.assertEqual(configure(self.project, "opencode")["state"], "update")
        self.assertEqual(configure(self.project, "opencode")["state"], "installed")
        path.write_text("// user edits")
        with self.assertRaises(ValueError):
            configure(self.project, "opencode")
        self.assertEqual(path.read_text(), "// user edits")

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
    def test_opencode_wait_matches_assistant_and_keeps_content(self):
        configure(self.project, "opencode")
        script = """
        import {AgentTrace} from './.opencode/plugins/agent-trace.js'
        const plugin = await AgentTrace()
        const sessionID = 'session'
        const event = (type, properties)=>plugin.event({event:{type,properties}})
        const message = {sessionID,id:'user',role:'user'}
        const info = {sessionID,id:'SECRET_mid',role:'assistant',agent:'build',parentID:message.id}
        const part = {sessionID,messageID:info.id,type:'text',id:'body',text:'Done API_KEY=SECRET_content'}
        const headers = {authorization:'SECRET_key'}
        const before = agent=>plugin['chat.headers']({sessionID,agent,message},{headers})
        let now=1700000000000
        Date.now=()=>now
        await event('message.updated',{info:message})
        await event('message.updated',{info})
        await before('title')
        now+=100
        await before('build')
        now+=30
        await before('build')
        now+=220
        await event('message.part.updated',{time:now,part:{...part,type:'step-start'}})
        for(const extra of [{messageID:'user'},{synthetic:true},{ignored:true},{}]){
          await event('message.part.updated',{part:{...part,...extra,time:{start:now,end:now+900}}})
        }
        await event('message.part.updated',{part:{...part,id:'t',type:'tool',tool:'read',callID:'test',
          state:{status:'completed',time:{start:now+950,end:now+970}}}})
        now+=1000
        await event('session.idle',{sessionID})
        if(JSON.stringify(headers)!=='{"authorization":"SECRET_key"}') throw Error('headers modified')
        """
        subprocess.run(["node", "--input-type=module", "-e", script], cwd=self.project,
                       timeout=4, check=True, capture_output=True)
        with Receiver(self.path), closing(connect(self.path)) as db:
            wait_until(lambda: db.execute("select count(*) from facts").fetchone()[0] == 6)
            trace, = snapshot(db)["traces"]
            self.assertEqual(trace["tools"], 1)
            nodes = snapshot(db, trace["trace_id"])["spans"]
            self.assertEqual([s["name"] for s in nodes], ["agent", "model_wait", "model_step", "output", "read"])
            self.assertEqual(nodes[1]["started_at"], "2023-11-14T22:13:20.100Z")
            self.assertEqual(nodes[1]["ended_at"], "2023-11-14T22:13:20.350Z")
            self.assertEqual(nodes[3]["ended_at"], "2023-11-14T22:13:21.250Z")
            self.assertEqual("Done API_KEY=SECRET_content", nodes[3]["public_summary"])
            self.assertTrue(nodes[4]["step_id"])
            facts = str(db.execute("select data from facts").fetchall())
            self.assertNotIn("SECRET_mid", facts)
            self.assertNotIn("SECRET_key", facts)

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
            self.assertIn("cat SECRET", repr(db.execute("select data from facts").fetchall()))
        configure(self.project, "opencode", uninstall=True)
        self.assertFalse(js.exists())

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
            self.assertIn("SECRET.internal/info", repr(inbox.execute("SELECT data FROM inbox").fetchall()))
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
                self.assertEqual(calls[3]["target"], "secret.internal")
                self.assertNotIn("SECRET", repr(calls))

    def test_deleted_opencode_turn_is_not_reassigned_to_its_predecessor(self):
        initialize(self.path)
        def emit(kind, **fields):
            receive(str(self.path), "opencode", json.dumps(
                dict(type=kind, sessionID="session", **fields)).encode())

        for name in ("one", "two"):
            emit("message.updated", properties={"info": {"role": "user", "id": name}})
            emit("session.idle")
        with Receiver(self.path), closing(connect(self.path)) as db:
            last, first = snapshot(db)["traces"]
            tid = last["trace_id"]
            self.assertEqual(delete_records(db, "traces", tid, {tid: last["version"]})[0], 200)
        emit("tool.execute.after", tool="read", callID="late")
        emit("message.updated", properties={"info": {"role": "user", "id": "three"}})
        emit("session.idle")
        with Receiver(self.path), closing(connect(self.path)) as db:
            newest, previous = snapshot(db)["traces"]
            self.assertEqual(previous, first)
            self.assertNotEqual(newest["trace_id"], tid)
