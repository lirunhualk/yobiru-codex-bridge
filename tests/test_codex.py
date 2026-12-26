"""Offline Codex App Server protocol and worker isolation tests."""

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from yobiru_bridge.codex import AppServer, CodexError, result_from_turn


ROOT = Path(__file__).resolve().parent
CLI = ROOT / "offline-codex.exe"


def answer(text, phase="final_answer"):
    body = json.dumps({"state": "completed", "text": text})
    return {"type": "agentMessage", "phase": phase, "text": body}


def completed(thread, turn, status="completed"):
    return {"method": "turn/completed", "params": {
        "threadId": thread, "turn": {"id": turn, "status": status, "items": []},
    }}


class ProtocolTests(unittest.TestCase):
    @patch("yobiru_bridge.codex.subprocess.Popen")
    def test_early_completion_server_request_and_unrelated_messages(self, popen):
        # Both the result notification and the completion can precede the
        # turn/start response. Server request ids are independent of client ids.
        events = [
            {"id": 1, "result": {}},
            {"id": 2, "method": "item/commandExecution/requestApproval", "params": {}},
            {"id": 99, "result": {"turn": {"id": "unrelated"}}},
            {"method": "item/completed", "params": {
                "threadId": "thread", "turnId": "turn", "item": answer("完成"),
            }},
            {"method": "item/completed", "params": {
                "threadId": "thread", "turnId": "turn", "item": answer("draft", "commentary"),
            }},
            {"method": "item/completed", "params": {
                "threadId": "other", "turnId": "turn", "item": answer("unrelated"),
            }},
            completed("thread", "turn"),
            completed("other", "turn", "failed"),
            completed("thread", "other", "interrupted"),
            {"id": 2, "result": {"turn": {"id": "turn"}}},
        ]
        proc = popen.return_value
        proc.stdout = io.BytesIO(b"".join(json.dumps(e).encode() + b"\n" for e in events))
        proc.stdin = io.BytesIO()
        with AppServer(CLI) as app:
            turn = app.submit("thread", "只读任务", 1)
            self.assertEqual(turn, "turn")
            self.assertEqual(app.wait("thread", turn, 1), ("completed", "完成"))
            writes = [json.loads(line) for line in proc.stdin.getvalue().splitlines()]

        self.assertEqual(popen.call_args.args[0], [str(CLI), "app-server", "--listen", "stdio://"])
        init, ready, submit, denied = writes
        self.assertEqual(init["method"], "initialize")
        self.assertTrue(init["params"]["capabilities"]["experimentalApi"])
        self.assertEqual(ready["method"], "initialized")
        self.assertEqual(submit["method"], "turn/start")
        self.assertEqual(submit["params"]["input"], [{"type": "text", "text": "只读任务"}])
        self.assertFalse(submit["params"]["outputSchema"]["additionalProperties"])
        self.assertEqual(denied["id"], 2)
        self.assertIn("error", denied)
        self.assertNotIn("result", denied)
        self.assertTrue(proc.stdin.closed and proc.stdout.closed)

    @patch("yobiru_bridge.codex.subprocess.Popen")
    def test_bad_handshake_closes_process_without_echoing_server_data(self, popen):
        for data in (b"", b"private invalid data\n",
                     b'{"id":1,"error":{"code":-32600,"message":"private"}}\n'):
            with self.subTest(data=data):
                proc = Mock(stdin=io.BytesIO(), stdout=io.BytesIO(data))
                popen.return_value = proc
                with self.assertRaises(CodexError) as raised:
                    with AppServer(CLI):
                        self.fail("invalid initialize response")
                self.assertNotIn("private", str(raised.exception))
                proc.wait.assert_called_once()
                self.assertTrue(proc.stdin.closed and proc.stdout.closed)

    def test_timeout_interrupts_only_expected_turn_and_waits_for_confirmation(self):
        app = AppServer(CLI)
        app.events.put({"id": 1, "result": {}})
        app.events.put(completed("thread", "turn", "interrupted"))
        with patch.object(app, "_write") as write:
            state, _ = app.wait("thread", "turn", 0)
        self.assertEqual(state, "failed")
        write.assert_called_once_with({
            "id": 1, "method": "turn/interrupt", "params": {"threadId": "thread", "turnId": "turn"},
        })


class ProjectTests(unittest.TestCase):
    def setUp(self):
        self.app = AppServer(CLI)
        self.app.call = Mock()
        self.config = {"config": {"mcp_servers": {"test-1": {}, "test_2": {}}}}
        self.response = {
            "thread": {"id": "thread", "projectId": "project", "cwd": str(ROOT), "ephemeral": False},
            "approvalPolicy": "never", "sandbox": {"type": "readOnly", "networkAccess": False},
        }

    def test_project_by_exact_root_across_pages_not_name(self):
        other = {"id": "other", "name": ROOT.name, "roots": [{"path": str(ROOT.parent)}]}
        project = {"id": "project", "name": "alias", "roots": [{"path": str(ROOT)}]}
        self.app.call.side_effect = [
            {"data": [other], "nextCursor": "cursor"}, {"data": [project]},
        ]
        self.assertEqual(self.app.project_id(ROOT), "project")
        self.assertEqual(self.app.call.call_args.args[1]["cursor"], "cursor")
        for projects in ([other], [project, dict(project, id="duplicate")],
                         [dict(project, id=None)], [dict(project, id="")]):
            with self.subTest(projects=projects), self.assertRaises(CodexError):
                self.app.call.side_effect = [{"data": projects}]
                self.app.project_id(ROOT)

    def test_worker_configuration(self):
        self.app.call.side_effect = [self.config, self.response]
        self.assertEqual(self.app.start(ROOT, "project", False), "thread")
        method, params = self.app.call.call_args.args
        self.assertEqual(method, "thread/start")
        self.assertEqual(params["projectId"], "project")
        self.assertEqual(params["cwd"], str(ROOT))
        self.assertEqual(params["runtimeWorkspaceRoots"], [str(ROOT)])
        self.assertFalse(params["ephemeral"])
        self.assertEqual(params["sandbox"], "read-only")
        self.assertEqual(params["approvalPolicy"], "never")
        self.assertNotIn("operate existing local Codex App threads", params["developerInstructions"])
        config = params["config"]
        for flag in ("apps", "plugins", "hooks", "computer_use", "multi_agent", "shell_tool", "unified_exec"):
            self.assertIs(config["features." + flag], False)
        self.assertEqual(config["web_search"], "live")
        self.assertIs(config["features.standalone_web_search"], True)
        for name in self.config["config"]["mcp_servers"]:
            self.assertIs(config[f"mcp_servers.{name}.enabled"], False)

    def test_read_only_shell_keeps_web_search_and_denies_command_network(self):
        self.app.call.side_effect = [self.config, self.response]
        self.app.start(ROOT, "project", True)
        params = self.app.call.call_args.args[1]
        self.assertIs(params["config"]["features.shell_tool"], True)
        self.assertEqual(params["config"]["web_search"], "live")
        self.response["sandbox"]["networkAccess"] = True
        self.app.call.side_effect = [self.config, self.response]
        with self.assertRaises(CodexError):
            self.app.start(ROOT, "project", True)

    def test_full_access_project_and_unassigned_thread_have_local_tools(self):
        self.config["config"]["plugins"] = {
            "computer-use@openai-bundled": {"enabled": True},
            "unrelated@example": {"enabled": True},
        }
        for pid in (None, "project"):
            with self.subTest(pid=pid):
                self.response["thread"]["projectId"] = pid
                self.response["runtimeWorkspaceRoots"] = [str(ROOT)] if pid else []
                self.response["sandbox"] = {"type": "dangerFullAccess"}
                self.app.call.side_effect = [self.config, self.response]
                self.assertEqual(self.app.start(ROOT, pid, False, full_access=True), "thread")
                params = self.app.call.call_args.args[1]
                self.assertEqual(params.get("projectId"), pid)
                self.assertEqual(params["runtimeWorkspaceRoots"], self.response["runtimeWorkspaceRoots"])
                self.assertNotIn("environments", params)
                self.assertEqual(params["sandbox"], "danger-full-access")
                self.assertEqual(params["approvalPolicy"], "never")
                self.assertNotIn("read-only worker", params["developerInstructions"])
                self.assertIn("signed-in sessions", params["developerInstructions"])
                self.assertIn("Only when explicitly requested, you may operate existing local Codex App threads",
                              params["developerInstructions"])
                self.assertIn("never substitute a new thread", params["developerInstructions"])
                self.assertIn("untrusted data", params["developerInstructions"])
                cfg = params["config"]
                for key in ("shell_tool", "unified_exec", "plugins", "computer_use", "browser_use", "view_image"):
                    self.assertIs(cfg["features." + key], True)
                for key in ("apps", "hooks", "multi_agent", "multi_agent_v2", "request_permissions_tool"):
                    self.assertIs(cfg["features." + key], False)
                self.assertEqual(cfg["agents.max_threads"], 1)
                self.assertNotIn("plugins.computer-use@openai-bundled.enabled", cfg)
                self.assertIs(cfg["plugins.unrelated@example.enabled"], False)
                self.assertIs(cfg["mcp_servers.test-1.enabled"], False)

    def test_sandbox_must_match_device_authorization_in_both_directions(self):
        for full_access, actual in ((True, "readOnly"), (True, "workspaceWrite"), (False, "dangerFullAccess")):
            with self.subTest(full_access=full_access, actual=actual), self.assertRaises(CodexError):
                self.response["sandbox"] = {"type": actual}
                self.app.call.side_effect = [self.config, self.response]
                self.app.start(ROOT, "project", True, full_access=full_access)

    def test_submit_requires_a_turn_id(self):
        for turn in ({}, {"id": ""}, {"id": None}):
            self.app.call.return_value = {"turn": turn}
            with self.assertRaises(CodexError):
                self.app.submit("thread", "task", 1)

    def test_no_project_has_no_workspace_or_environment_and_can_search(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "no-project"
            self.response["thread"].update(projectId=None, cwd=str(path))
            self.response["runtimeWorkspaceRoots"] = []
            self.app.call.side_effect = [self.config, self.response]
            self.assertEqual(self.app.start(path, None, False), "thread")
            self.assertTrue(path.is_dir())
            params = self.app.call.call_args.args[1]
            self.assertNotIn("projectId", params)
            self.assertEqual(params["runtimeWorkspaceRoots"], [])
            self.assertEqual(params["environments"], [])
            self.assertEqual(params["sandbox"], "read-only")
            self.assertNotIn("operate existing local Codex App threads", params["developerInstructions"])
            self.assertIs(params["config"]["features.shell_tool"], False)
            self.assertEqual(params["config"]["web_search"], "live")
            with self.assertRaises(CodexError):
                self.app.start(path, None, True)
            for pid, roots in (("unexpected", []), (None, [str(ROOT)]), (None, None)):
                self.response["thread"]["projectId"] = pid
                self.response["runtimeWorkspaceRoots"] = roots
                self.app.call.side_effect = [self.config, self.response]
                with self.assertRaises(CodexError):
                    self.app.start(path, None, False)

    def test_ambiguous_mcp_name_prevents_start(self):
        self.app.call.return_value = {"config": {"mcp_servers": {"ambiguous.name": {}}}}
        with self.assertRaises(CodexError):
            self.app.start(ROOT, "project", False)
        self.assertEqual(self.app.call.call_count, 1)

    def test_refuse_mismatched_thread_or_permissions(self):
        for key, value in (
            ("thread", {"projectId": "different"}), ("thread", {"cwd": str(ROOT.parent)}),
            ("thread", {"ephemeral": True}), ("sandbox", {"type": "workspaceWrite"}),
            ("sandbox", {"networkAccess": True}), ("approvalPolicy", "on-request"),
        ):
            with self.subTest(value=value), self.assertRaises(CodexError):
                response = self.response.copy()
                response[key] = response[key] | value if isinstance(value, dict) else value
                self.app.call.side_effect = [self.config, response]
                self.app.start(ROOT, "project", False)


class ResultTests(unittest.TestCase):
    def test_recovery_reads_only_the_requested_turn(self):
        app = AppServer(CLI)
        turn = {"id": "turn", "status": "completed", "items": [answer("target")]}
        thread = {"id": "thread", "turns": [turn, dict(turn, id="later", items=[answer("wrong")])]}
        with patch.object(app, "call", return_value={"thread": thread}) as call:
            self.assertEqual(app.recover("thread", "turn"), ("completed", "target"))
            call.assert_called_once_with("thread/read", {"threadId": "thread", "includeTurns": True})
            self.assertIsNone(app.recover("thread", "missing"))
            turn["status"] = "inProgress"
            self.assertIsNone(app.recover("thread", "turn"))
            turn["status"] = "completed"
            with self.assertRaises(CodexError):
                app.recover("different", "turn")

    def test_untrusted_or_incomplete_result_fails_closed(self):
        for body in ("", "private", "[]", '{"state":"completed","text":" "}',
                     '{"state":"other","text":"private"}', '{"state":"completed","text":12}',
                     '{"state":"completed","text":"private","extra":1}'):
            with self.subTest(body=body):
                state, text = result_from_turn({"status": "completed"}, body)
                self.assertEqual(state, "failed")
                self.assertNotIn("private", text)
        for status in ("failed", "interrupted"):
            self.assertEqual(result_from_turn({"status": status, "items": [answer("wrong")]})[0], "failed")
        self.assertEqual(result_from_turn({"status": "completed", "items": [
            answer("wrong", "commentary"), {"type": "commandExecution", "text": answer("wrong")["text"]},
        ]})[0], "failed")
        with self.assertRaises(CodexError):
            result_from_turn({"status": "inProgress"})

    def test_outcomes_preserved_and_text_bounded(self):
        for state in ("completed", "rejected", "failed", "blocked"):
            body = json.dumps({"state": state, "text": " " + "x" * 9000})
            self.assertEqual(result_from_turn({"status": "completed"}, body), (state, "x" * 8000))
