import json
import os
from contextlib import closing
from unittest.mock import patch

from agent_trace import TraceSDK
from agent_trace.install import CONFIG, configure, doctor
from agent_trace.storage import Receiver, connect, snapshot

from tests.cases import ProjectCase, SDKCase, item, wait_until


class CodexSDKTests(SDKCase):
    def test_codex_startup_warning_is_not_a_turn(self):
        self.feed({"type": "thread.started", "thread_id": "s"},
                  {"type": "item.completed", "item": {"type": "error", "message": "metadata warning"}},
                  {"type": "turn.started"}, {"type": "turn.completed", "usage": {"output_tokens": 4}})
        self.assertEqual(len(self.sdk.snapshot()), 1)
        self.assertEqual(self.state()[0]["status"], "succeeded")

    def test_codex_reasoning_timing_and_end_only(self):
        self.feed({"type": "turn.started"},
                  {"type": "item.started", "item": {"id": "a", "type": "reasoning"}},
                  {"type": "item.completed", "item": {"id": "a", "type": "reasoning", "text": "SECRET"}},
                  {"type": "item.completed", "item": {"id": "b", "type": "reasoning"}})
        trace, nodes = self.state()
        self.assertEqual([n["name"] for n in nodes], ["reasoning", "reasoning"])
        self.assertTrue(nodes[0]["started_at"] and nodes[0]["ended_at"])
        self.assertIsNone(nodes[1]["started_at"])
        self.assertEqual(trace["tools"], 0)
        self.assertNotIn("SECRET", str(self.events))

    def test_codex_attempt_numbers_and_per_request_usage(self):
        for attempt in (1, 2):
            shared = dict(turn_id="t", request_id="r", attempt_number=attempt)
            self.feed(dict(shared, hook_event_name="PreModelRequest"),
                      dict(shared, hook_event_name="PostModelRequest",
                           status="completed" if attempt == 2 else "failed",
                           token_usage=dict(input_tokens=40, cached_input_tokens=10,
                                            output_tokens=7, reasoning_output_tokens=3)))
        trace, nodes = self.state()
        self.assertEqual((len(nodes), len(trace["usage"]), trace["retries"]), (2, 2, 1))
        self.assertEqual(nodes[1]["retry_of"], nodes[0]["span_id"])
        self.assertEqual(nodes[0]["reasoning_tokens"], 3)
        self.assertEqual(nodes[0]["token_usage"], dict(input=40, cached=10, output=7, reasoning=3))
        self.feed(dict(type="turn.completed", usage=dict(output_tokens=14, reasoning_output_tokens=6)))
        self.assertEqual(self.state()[0]["usage"]["turn"]["reasoning"], 6)

    def test_codex_tool_wrapper_does_not_repeat_command_or_hide_unknown_items(self):
        wrapper = {"type": "tool_call", "id": "wrap", "tool": "SECRET"}
        self.feed({"type": "turn.started"}, {"type": "item.started", "item": wrapper},
                  item("started", command="wc -l README.md"), item("completed", exit_code=0),
                  {"type": "item.completed", "item": wrapper})
        trace, nodes = self.state()
        self.assertEqual((trace["tools"], trace["gaps"], len(nodes)), (1, [], 1))
        self.feed({"type": "item.completed", "item": {"type": "future_type"}})
        self.assertEqual(self.state()[0]["gaps"], ["unknown_item"])

    def test_codex_permission_without_id_and_grouped_tools(self):
        before = dict(hook_event_name="PreToolUse", tool_name="Bash", tool_input={"command": "ls"})
        permission = dict(before, hook_event_name="PermissionRequest")
        self.feed(dict(hook_event_name="PreModelRequest", request_id="a"),
                  dict(before, tool_use_id="a"), permission)
        trace, nodes = self.state()
        self.assertEqual((trace["tools"], trace["gaps"], nodes[1]["status"]), (1, [], "waiting"))
        self.assertTrue(nodes[1]["permission_at"])
        self.assertEqual(nodes[0]["span_id"], nodes[1]["step_id"])
        self.feed(dict(before, tool_use_id="b"), dict(before, tool_use_id="c"), permission)
        trace, nodes = self.state()
        self.assertEqual(trace["tools"], 3)
        self.assertEqual(nodes[-1]["name"], "permission")
        self.assertEqual([n["status"] for n in nodes[2:4]], ["requested", "requested"])

    def test_codex_completed_items_use_only_allowlisted_metadata(self):
        for index, (label, expected) in enumerate([("FileChange", "edit"), ("McpToolCall", "mcp"),
                                                   ("CommandExecution", "shell"), ("WebSearch", "search")]):
            self.feed(dict(type="event_msg", payload=dict(
                type="item_completed", thread_id="sid", turn_id="t",
                started_at_ms=1700000000000, completed_at_ms=1700000001000,
                item=dict(id=str(index), type=label, status="completed", changes=["SECRET"],
                          command=["/bin/zsh", "-lc", "git status -- SECRET"], result="SECRET"))))
            self.assertEqual(self.state()[1][-1]["name"], expected)
        self.assertEqual(self.state()[1][2]["commands"], {"git status": "查看工作区状态"})
        self.assertNotIn("SECRET", repr((self.events, self.changes, self.state())))

    def test_codex_hook_string_curl_response_retains_only_signals(self):
        self.feed(dict(hook_event_name="PostToolUse", tool_use_id="a", tool_name="Bash",
                       tool_input={"command": "curl https://example.com/SECRET"},
                       tool_response="curl: (28) timeout SECRET"))
        trace, nodes = self.state()
        self.assertEqual((trace["failures"], nodes[0]["curl_requests"][0]["status"]), (1, "timeout"))
        self.assertNotIn("SECRET", repr((self.events, nodes)))

    def test_codex_session_end_closes_only_the_active_turn_and_marks_unfinished_tools(self):
        close = dict(hook_event_name="SessionEnd", session_id="a", timestamp=1700000004000)
        start = dict(hook_event_name="UserPromptSubmit", session_id="a", turn_id="one", timestamp=1700000000000)
        self.feed(close, start, dict(start, session_id="b"),
                  dict(start, hook_event_name="PreToolUse", tool_name="Bash", tool_use_id="pending"),
                  dict(close, timestamp=1699999999000), dict(close, agent_id="child"),
                  dict(close, turn_id="other"), dict(close, session_id=None))
        self.assertEqual([t["status"] for t in self.sdk.snapshot()], ["running", "running"])
        self.feed(close, close)
        trace, nodes = self.state()
        self.assertEqual((trace["status"], trace["end_reason"]), ("finished", "session_end"))
        self.assertEqual(trace["ended_at"], "2023-11-14T22:13:24.000Z")
        self.assertEqual((nodes[0]["status"], nodes[0]["ended_at"]), ("unknown", None))
        self.assertEqual(self.state(1)[0]["status"], "running")
        self.assertEqual(sum(e.type == "trace.ended" for e in self.events), 1)
        self.feed(dict(start, hook_event_name="Interrupt", timestamp=1700000003000))
        self.assertEqual(self.state()[0]["status"], "cancelled")
        self.assertNotIn("end_reason", self.state()[0])

    def test_codex_session_end_preserves_explicit_stop_and_newer_turn(self):
        start = dict(hook_event_name="UserPromptSubmit", session_id="one", turn_id="a", timestamp=1700000000000)
        close = dict(hook_event_name="SessionEnd", session_id="one", timestamp=1700000004000)
        self.feed(start, dict(start, hook_event_name="Stop", timestamp=1700000002000), close,
                  dict(start, turn_id="b", timestamp=1700000005000), close)
        self.assertEqual(len(self.sdk.snapshot()), 2)
        self.assertNotIn("end_reason", self.state()[0])
        self.assertEqual(self.state()[0]["ended_at"], "2023-11-14T22:13:22.000Z")
        self.assertEqual(self.state(1)[0]["status"], "running")

    def test_codex_model_attempts_are_distinct(self):
        for outcome in ("failed", "completed"):
            self.feed({"hook_event_name": "PreModelRequest", "turn_id": "t"},
                      {"hook_event_name": "PostModelRequest", "turn_id": "t", "status": outcome,
                       "token_usage": {"input_tokens": 3, "output_tokens": 1}})
        t, nodes = self.state()
        self.assertEqual([s["status"] for s in nodes], ["failed", "succeeded"])
        self.assertEqual(len(t["usage"]), 2)
        self.assertEqual(t["retries"], 0)


class CodexProjectTests(ProjectCase):
    def test_codex_upgrade_appends_session_end_without_changing_other_commands(self):
        from agent_trace.install import HOOKS
        old = [e for e in HOOKS["codex"] if e != "SessionEnd"]
        with patch.dict(HOOKS, codex=old):
            configure(self.project, "codex")
        path = self.project / CONFIG["codex"]
        config = json.loads(path.read_text())
        user = {"hooks": [{"type": "command", "command": "custom"}]}
        config["hooks"]["SessionEnd"] = [user]
        path.write_text(json.dumps(config))
        before = path.read_bytes()
        result = configure(self.project, "codex", dry_run=True)
        self.assertEqual(result["added"], ["SessionEnd"])
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(configure(self.project, "codex")["state"], "update")
        self.assertEqual(configure(self.project, "codex")["state"], "installed")
        upgraded = json.loads(path.read_text())["hooks"]
        self.assertEqual(upgraded.pop("SessionEnd"), [user, upgraded["Stop"][0]])
        config["hooks"].pop("SessionEnd")
        self.assertEqual(upgraded, config["hooks"])
        configure(self.project, "codex", uninstall=True)
        self.assertEqual(json.loads(path.read_text()), {"hooks": {"SessionEnd": [user]}})

    def test_codex_ignores_inherited_hooks_outside_project_and_replays_close(self):
        configure(self.project, "codex")
        sibling = self.project.with_name(self.project.name + "-other")
        sibling.mkdir()
        link = self.project / "escape"
        link.symlink_to(sibling, target_is_directory=True)
        start = dict(hook_event_name="UserPromptSubmit", session_id="s", turn_id="t")
        for outside in (sibling, link, self.project.parent / ".codex/memories"):
            self.hook(dict(start, cwd=str(outside)), "codex")
        self.assertIsNone(doctor(self.project, "codex")["last_event_unix"])
        self.hook(dict(start, cwd=str(self.project / "src")), "codex")
        self.hook(dict(hook_event_name="SessionEnd", session_id="s", cwd=str(self.project)), "codex")
        for _ in range(2):
            with Receiver(self.path), closing(connect(self.path)) as db:
                traces = snapshot(db)["traces"]
                self.assertEqual(len(traces), 1)
                self.assertEqual(traces[0]["end_reason"], "session_end")
                self.assertEqual(traces[0]["status"], "finished")

    def test_codex_active_transcript_merges_only_this_turn_without_content(self):
        configure(self.project, "codex")
        home = self.project / "home"
        path = home / "sessions/2026/12/17/rollout-test-sid.jsonl"
        path.parent.mkdir(parents=True)
        def line(kind, key, turn="t", session="sid", **extra):
            item = dict(type=kind, id=key, content="SECRET", **extra)
            return json.dumps(dict(type="event_msg", payload=dict(type="item_completed",
                thread_id=session, turn_id=turn, item=item, started_at_ms=1700000001000,
                completed_at_ms=1700000001750))) + "\n"
        def send(event, **extra):
            self.hook(dict(hook_event_name=event, session_id="sid", turn_id="t",
                           transcript_path=str(path), **extra), "codex")
        path.write_text(line("CommandExecution", "prior"))
        tool = dict(tool_name="Bash", tool_use_id="a", tool_input={"command": "wc -l SECRET"})
        with patch.dict(os.environ, CODEX_HOME=str(home)):
            send("UserPromptSubmit")
            send("PreToolUse", **tool)
            with path.open("a") as f:
                f.write(line("CommandExecution", "other", turn="different"))
                f.write(line("CommandExecution", "wrong", session="another"))
                f.write(line("CommandExecution", "a", status="completed", exit_code=1))
                f.write(line("Reasoning", "r"))
                f.write(line("AgentMessage", "m")[:20])
            send("PostToolUse", **tool, tool_response="SECRET")
            with path.open("a") as f:
                f.write(line("AgentMessage", "m")[20:])
            send("Stop")
        with Receiver(self.path), closing(connect(self.path)) as db:
            tr = snapshot(db)["traces"][0]
            spans = snapshot(db, tr["trace_id"])["spans"]
            self.assertEqual((tr["tools"], tr["failures"], tr["gaps"]), (1, 1, []))
            self.assertCountEqual([s["name"] for s in spans], ["agent", "shell", "reasoning", "output"])
            shell = next(s for s in spans if s["name"] == "shell")
            self.assertEqual((shell["exit_code"], shell["status"]), (1, "failed"))
            self.assertEqual(shell["started_at"], "2023-11-14T22:13:21.000Z")
            self.assertEqual(shell["ended_at"], "2023-11-14T22:13:21.750Z")
            self.assertEqual(shell["commands"], {"wc": "统计内容"})
            # Simulate an older live viewer which did not project timing_source.
            with db:
                db.execute("UPDATE spans SET data=json_remove(data,'$.timing_source')")
        with Receiver(self.path), closing(connect(self.path)) as db:
            replay = snapshot(db, tr["trace_id"])
            self.assertEqual(sum(x.get("timing_source") == "codex_item" for x in replay["spans"]), 3)
        for file in self.path.glob("*.db*"):
            self.assertNotIn(b"SECRET", file.read_bytes())
            self.assertNotIn(str(path).encode(), file.read_bytes())

    def test_codex_unavailable_transcript_keeps_ordinary_hooks(self):
        configure(self.project, "codex")
        home = self.project / "home"
        path = home / "sessions/2026/12/17/rollout-test-sid.jsonl"
        path.parent.mkdir(parents=True)
        with patch.dict(os.environ, CODEX_HOME=str(home)):
            base = dict(session_id="sid", turn_id="t", transcript_path=str(path))
            self.hook(dict(base, hook_event_name="UserPromptSubmit"), "codex")
            path.symlink_to(self.project / CONFIG["codex"])
            self.hook(dict(base, hook_event_name="Stop"), "codex")
        with Receiver(self.path), closing(connect(self.path)) as db:
            self.assertEqual(snapshot(db)["traces"][0]["status"], "finished")
        with closing(connect(self.path, "queue.db")) as db:
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='codex_offsets'").fetchone())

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
