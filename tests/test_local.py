import io
import json
import os
import time
from contextlib import closing
from unittest.mock import patch

from agent_trace import TraceSDK
from agent_trace.install import CONFIG, configure, doctor
from agent_trace.native import decode
from agent_trace.relay import enqueue, receive
from agent_trace.storage import Receiver, connect, delete_records, initialize, snapshot, storage_path

from tests.cases import ProjectCase, wait_until


class LocalTests(ProjectCase):
    def test_engine_configuration_matches_sdk_and_project_install(self):
        capabilities = TraceSDK.capabilities()
        self.assertEqual(set(capabilities), set(CONFIG))
        self.assertEqual(set(CONFIG), {"codex", "claude-code", "opencode"})
        for name, capability in capabilities.items():
            with self.subTest(engine=name):
                result = configure(self.project, name, dry_run=True)
                self.assertEqual(result["file"], CONFIG[name])
                self.assertEqual(capability["capture"], result["capture"])
                if capability["channel"] == "plugin":
                    self.assertEqual(result["events"], ["plugin"])
                else:
                    self.assertEqual(capability["channel"], "hook")
                    self.assertIn("PreToolUse", result["events"])
                self.assertFalse((self.project / CONFIG[name]).exists())
        self.assertFalse(self.path.exists())

    def test_live_port_default_and_override(self):
        from agent_trace.cli import main
        for options, port in [([], 60628), (["--port", "60629"], 60629), (["--port", "0"], 0)]:
            with patch("agent_trace.cli.Receiver"), patch("agent_trace.web.Viewer", side_effect=KeyboardInterrupt) as viewer:
                self.assertEqual(main(["live", "--project", str(self.project), *options]), 0)
                viewer.assert_called_once_with(self.path, port)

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

    def test_delete_survives_replay_and_does_not_block_next_session_turn(self):
        initialize(self.path)
        def send(session, turn, command):
            for event in ("UserPromptSubmit", "PreToolUse", "Stop"):
                payload = dict(hook_event_name=event, session_id=session, turn_id=turn,
                               tool_name="Bash", tool_use_id=turn, tool_input={"command": command})
                receive(str(self.path), "codex", json.dumps(payload).encode())

        send("original", "one", "git status")
        send("original", "two", "ls")
        send("different", "three", "pwd")
        with Receiver(self.path), closing(connect(self.path)) as db:
            other, second, first = snapshot(db)["traces"]
            self.assertEqual(first["session_id"], second["session_id"])
            # Simulate an existing database without per-fact trace IDs.
            with db:
                for ordinal, payload in db.execute("SELECT id,data FROM facts").fetchall():
                    facts = json.loads(payload)
                    for f in facts:
                        f.pop("_trace", None)
                    db.execute("UPDATE facts SET data=? WHERE id=?", (json.dumps(facts), ordinal))
        with Receiver(self.path), closing(connect(self.path)) as db:
            confirmed = {x["trace_id"]: x["version"] for x in (first, second)}
            self.assertEqual(delete_records(db, "sessions", first["session_id"], confirmed)[0], 200)
            self.assertNotIn("git status", str(db.execute("SELECT data FROM facts").fetchall()))
            send("original", "one", "git status")
            send("original", "new", "cat")
            wait_until(lambda: len(snapshot(db)["traces"]) == 2)
            self.assertNotIn("git status", str(db.execute("SELECT data FROM facts").fetchall()))
            with db:
                db.execute("INSERT INTO facts VALUES(-1,0,'[]')")
        with Receiver(self.path), closing(connect(self.path)) as db:
            new, unchanged = snapshot(db)["traces"]
            self.assertEqual(unchanged, other)
            self.assertEqual(new["session_id"], first["session_id"])
            self.assertNotIn(new["trace_id"], confirmed)
            self.assertEqual(new["tools"], 1)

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
