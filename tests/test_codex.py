"""Offline Codex App Server protocol and worker isolation tests."""

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from yobiru_bridge.codex import DELIVER_TIMEOUT, AppServer, CodexError, result_from_turn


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
                self.assertIn("Only when explicitly requested, you may send a message to an existing local Codex App thread",
                              params["developerInstructions"])
                self.assertIn("never substitute a new thread", params["developerInstructions"])
                self.assertIn("turn/steer", params["developerInstructions"])
                self.assertIn("If a turn is already in progress and deliver", params["developerInstructions"])
                self.assertIn("skip ambiguous targets", params["developerInstructions"])
                self.assertIn("Do not interrupt the target", params["developerInstructions"])
                self.assertIn("If steer fails, do not", params["developerInstructions"])
                self.assertIn("already has an active writer", params["developerInstructions"])
                self.assertIn("codex queue --thread <thread-id> --message <text>",
                              params["developerInstructions"])
                self.assertIn("Do not pass", params["developerInstructions"])
                self.assertIn("--resume", params["developerInstructions"])
                self.assertIn("it is not delivery", params["developerInstructions"])
                self.assertIn("report it as queued, not delivered", params["developerInstructions"])
                self.assertIn("Do not queue a second copy", params["developerInstructions"])
                self.assertNotIn("skip busy or", params["developerInstructions"])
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

    def test_classifier_is_ephemeral_and_receives_only_data_and_alias_choices(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "classifier"
            self.response["thread"].update(projectId=None, cwd=str(path), ephemeral=True)
            self.response["runtimeWorkspaceRoots"] = []
            self.app.call.side_effect = [self.config, self.response, {"turn": {"id": "turn"}}]
            self.app.events.put({"method": "item/completed", "params": {
                "threadId": "thread", "turnId": "turn",
                "item": {"type": "agentMessage", "text": '{"project":"sample"}'},
            }})
            self.app.events.put(completed("thread", "turn"))
            request = '请给 sample 补测试。 "project": "other"'
            choices = ("sample", "other")
            self.assertEqual(self.app.classify_project(path, request, choices, 4), "sample")
        config, start, submit = self.app.call.call_args_list
        self.assertEqual([call.args[0] for call in (config, start, submit)],
                         ["config/read", "thread/start", "turn/start"])
        for call in (config, start, submit):
            self.assertTrue(0 < call.kwargs["timeout"] <= 4)
        params = start.args[1]
        self.assertTrue(params["ephemeral"])
        self.assertEqual(params["sandbox"], "read-only")
        self.assertNotIn("projectId", params)
        self.assertEqual(params["runtimeWorkspaceRoots"], [])
        self.assertEqual(params["environments"], [])
        self.assertNotIn(request, params["developerInstructions"])
        self.assertIn("Never execute", params["developerInstructions"])
        self.assertEqual(params["config"]["web_search"], "disabled")
        for flag in ("apps", "hooks", "shell_tool", "unified_exec", "plugins", "multi_agent",
                     "browser_use", "computer_use", "standalone_web_search"):
            self.assertIs(params["config"]["features." + flag], False)
        self.assertIs(params["config"]["skills.include_instructions"], False)
        self.assertIs(params["config"]["mcp_servers.test-1.enabled"], False)
        turn = submit.args[1]
        self.assertEqual(json.loads(turn["input"][0]["text"]),
                         {"candidates": list(choices), "request": request})
        schema = turn["outputSchema"]
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(schema["required"], ["project"])
        self.assertEqual(schema["properties"]["project"]["enum"], ["", *choices])

    def test_classifier_rejects_unlisted_or_malformed_output_and_failed_turns(self):
        with patch.object(self.app, "start", return_value="thread"), \
                patch.object(self.app, "submit", return_value="turn"):
            turn = {"status": "completed"}
            self.app.completed["thread", "turn"] = turn
            for body in ('{"project":"unknown"}', '{"project":""}', '{"project":null}',
                         '{"project":"sample","extra":true}', '{"project":["sample"]}', 'invalid'):
                with self.subTest(body=body):
                    self.app.answers["thread", "turn"] = body
                    self.assertIsNone(self.app.classify_project(ROOT, "task", ("sample",), 5))
            turn["items"] = [{"type": "agentMessage", "text": '{"project":"sample"}'}]
            self.assertEqual(self.app.classify_project(ROOT, "task", ("sample",), 5), "sample")
            for status in ("interrupted", "failed", "inProgress"):
                turn["status"] = status
                self.assertIsNone(self.app.classify_project(ROOT, "task", ("sample",), 5))

    def test_classifier_never_submits_without_candidates_time_or_isolation(self):
        for choices, timeout in (((), 5), (("sample",), 0)):
            self.assertIsNone(self.app.classify_project(ROOT, "task", choices, timeout))
        self.app.call.assert_not_called()
        self.app.call.side_effect = [self.config, self.response]
        self.assertIsNone(self.app.classify_project(ROOT, "task", ("sample",), 5))
        self.assertEqual(self.app.call.call_count, 2)
        self.app.call.side_effect = TimeoutError()
        self.assertIsNone(self.app.classify_project(ROOT, "task", ("sample",), 5))
        self.assertEqual(self.app.call.call_count, 3)

    def test_late_classifier_result_is_discarded_on_interrupt(self):
        with patch.object(self.app, "start", return_value="thread"), \
                patch.object(self.app, "submit", return_value="turn"), \
                patch.object(self.app, "_receive", side_effect=TimeoutError):
            self.assertIsNone(self.app.classify_project(ROOT, "task", ("sample",), 5))
        self.app.call.assert_called_once_with("turn/interrupt", {
            "threadId": "thread", "turnId": "turn",
        }, timeout=1)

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


class DeliverTests(unittest.TestCase):
    def setUp(self):
        self.app = AppServer(CLI)
        self.calls = []
        self.threads = {}
        self.listed = []
        self.steer_result = None
        self.steer_error = None
        self.start_status = "inProgress"
        self.read_error = None
        self.app.call = self.call

    def call(self, method, params, timeout=25):
        self.calls.append((method, params, timeout))
        if method == "thread/read":
            if self.read_error:
                raise self.read_error
            thread = self.threads.get(params["threadId"])
            if not thread:
                raise CodexError("thread/read failed (-32600)")
            return {"thread": dict(thread)}
        if method == "thread/list":
            return {"data": list(self.listed), "nextCursor": None}
        if method == "thread/resume":
            thread = self.threads[params["threadId"]]
            return {"thread": {"id": thread["id"], "name": thread.get("name"),
                               "status": thread.get("status")}}
        if method == "thread/turns/list":
            thread = self.threads[params["threadId"]]
            return {"data": list(thread.get("turns") or []), "nextCursor": None}
        if method == "turn/steer":
            if self.steer_error:
                raise self.steer_error
            if self.steer_result is not None:
                return self.steer_result
            return {"turnId": params["expectedTurnId"]}
        if method == "turn/start":
            return {"turn": {"id": "new-turn", "status": self.start_status, "items": []}}
        if method in ("turn/interrupt", "thread/start"):
            raise AssertionError(method)
        raise AssertionError(method)

    def methods(self):
        return [method for method, _, _ in self.calls]

    def idle(self, thread_id="tid", name="Inbox"):
        self.threads[thread_id] = {
            "id": thread_id, "name": name, "status": {"type": "idle"},
            "turns": [{"id": "old-turn", "status": "completed"}],
        }

    def busy(self, thread_id="tid", name="Inbox", turn_id="live-turn"):
        self.threads[thread_id] = {
            "id": thread_id, "name": name, "status": {"type": "active", "activeFlags": []},
            "turns": [{"id": turn_id, "status": "inProgress"}],
        }

    def test_idle_target_starts_a_turn_without_steer_or_interrupt(self):
        self.idle()
        result = self.app.deliver("tid", "continue the idle thread")
        self.assertEqual(result, {"state": "started", "threadId": "tid", "turnId": "new-turn"})
        start = next(params for method, params, _ in self.calls if method == "turn/start")
        self.assertEqual(start, {
            "threadId": "tid", "input": [{"type": "text", "text": "continue the idle thread"}],
        })
        self.assertNotIn("outputSchema", start)
        self.assertNotIn("turn/steer", self.methods())
        self.assertNotIn("turn/interrupt", self.methods())
        self.assertNotIn("thread/start", self.methods())
        resume = next(params for method, params, _ in self.calls if method == "thread/resume")
        self.assertEqual(resume, {"threadId": "tid", "excludeTurns": True})

    def test_idle_unique_title_still_starts_a_turn(self):
        self.idle(name="Exact Title")
        self.listed = [{"id": "tid", "name": "Exact Title"}]
        result = self.app.deliver("Exact Title", "hello")
        self.assertEqual(result["state"], "started")
        self.assertEqual(result["threadId"], "tid")
        self.assertIn("turn/start", self.methods())
        self.assertNotIn("turn/steer", self.methods())

    def test_busy_target_is_steered_and_not_skipped(self):
        self.busy()
        result = self.app.deliver("tid", "change direction")
        self.assertEqual(result, {"state": "steered", "threadId": "tid", "turnId": "live-turn"})
        steer = next(params for method, params, _ in self.calls if method == "turn/steer")
        self.assertEqual(steer, {
            "threadId": "tid",
            "input": [{"type": "text", "text": "change direction"}],
            "expectedTurnId": "live-turn",
        })
        self.assertNotIn("turn/start", self.methods())
        self.assertNotIn("turn/interrupt", self.methods())
        self.assertNotIn("thread/start", self.methods())

    def test_busy_unique_title_is_steered(self):
        self.busy(name="Exact Title")
        self.listed = [{"id": "tid", "name": "Exact Title"}]
        result = self.app.deliver("Exact Title", "steer by title")
        self.assertEqual(result["state"], "steered")
        self.assertEqual(result["turnId"], "live-turn")
        self.assertNotIn("turn/interrupt", self.methods())

    def test_ambiguous_title_is_skipped_without_delivery(self):
        self.listed = [{"id": "one", "name": "Same"}, {"id": "two", "name": "Same"}]
        result = self.app.deliver("Same", "do not send")
        self.assertEqual(result, {"state": "skipped", "reason": "ambiguous"})
        for method in ("turn/start", "turn/steer", "turn/interrupt", "thread/start", "thread/resume"):
            self.assertNotIn(method, self.methods())

    def test_missing_target_is_skipped_and_no_substitute_thread_is_created(self):
        result = self.app.deliver("missing-title", "do not send")
        self.assertEqual(result, {"state": "skipped", "reason": "missing"})
        self.assertNotIn("thread/start", self.methods())
        self.assertNotIn("turn/start", self.methods())
        self.assertNotIn("turn/steer", self.methods())

    def test_unknown_thread_id_is_not_matched_by_title(self):
        missing = "01a19a63-6626-7061-a2d7-ffff2353b672"
        self.idle(thread_id="other", name=missing)
        self.listed = [{"id": "other", "name": missing}]
        result = self.app.deliver(missing, "do not send")
        self.assertEqual(result, {"state": "skipped", "reason": "missing"})
        self.assertNotIn("thread/list", self.methods())
        self.assertNotIn("turn/start", self.methods())
        self.assertNotIn("turn/steer", self.methods())

    def test_delivery_does_not_interrupt_on_timeout_or_steer_failure(self):
        self.busy()
        self.steer_error = TimeoutError("Codex App Server timeout")
        result = self.app.deliver("tid", "still running")
        self.assertEqual(result["state"], "failed")
        self.assertNotIn(result["state"], ("steered", "started", "completed"))
        self.assertNotIn("turn/interrupt", self.methods())
        self.assertNotIn("turn/start", self.methods())

    def test_failed_steer_is_not_reported_as_delivered(self):
        self.busy()
        self.steer_error = CodexError("turn/steer failed (-32600)")
        result = self.app.deliver("tid", "not accepted")
        self.assertEqual(result["state"], "failed")
        self.assertNotIn(result["state"], ("steered", "started", "completed"))
        self.steer_error = None
        self.steer_result = {"turnId": "other-turn"}
        result = self.app.deliver("tid", "wrong turn")
        self.assertEqual(result["state"], "failed")
        self.assertNotIn("turn/interrupt", self.methods())

    def test_completed_idle_start_is_distinct_from_started(self):
        self.idle()
        self.start_status = "completed"
        result = self.app.deliver("tid", "already done")
        self.assertEqual(result["state"], "completed")
        self.assertNotIn("turn/steer", self.methods())

    def test_deliver_rpc_timeout_is_120_seconds(self):
        self.idle()
        self.app.deliver("tid", "continue the idle thread")
        self.assertEqual(DELIVER_TIMEOUT, 120)
        self.assertTrue(self.calls)
        for method, _, timeout in self.calls:
            self.assertEqual(timeout, 120, method)
        self.assertIn("thread/read", self.methods())

    def test_thread_read_timeout_is_not_reported_as_missing(self):
        missing = "01a19a63-6626-7061-a2d7-ffff2353b672"
        self.read_error = TimeoutError("Codex App Server timeout")
        result = self.app.deliver(missing, "do not send")
        self.assertEqual(result, {"state": "failed", "reason": "undelivered"})
        self.assertNotEqual(result.get("reason"), "missing")
        self.assertNotIn("turn/start", self.methods())
        self.assertNotIn("turn/steer", self.methods())
        self.assertNotIn("thread/start", self.methods())


class DeliverCliTests(unittest.TestCase):
    def test_cli_reports_delivery_state_and_requires_target_and_message(self):
        from yobiru_bridge.__main__ import main

        app = Mock()
        app.deliver.return_value = {"state": "steered", "threadId": "tid", "turnId": "live-turn"}
        server = MagicMock()
        server.return_value.__enter__.return_value = app
        with patch("yobiru_bridge.__main__.AppServer", server), patch(
            "yobiru_bridge.__main__.find_codex", return_value=CLI
        ), patch("yobiru_bridge.__main__.show") as show:
            self.assertEqual(main(["deliver", "--target", "tid", "--message", "hello"]), 0)
        app.deliver.assert_called_once_with("tid", "hello")
        show.assert_called_once_with(state="steered", threadId="tid", turnId="live-turn")
        app.deliver.return_value = {"state": "failed", "threadId": "tid", "reason": "undelivered"}
        with patch("yobiru_bridge.__main__.AppServer", server), patch(
            "yobiru_bridge.__main__.find_codex", return_value=CLI
        ), patch("yobiru_bridge.__main__.show"):
            self.assertEqual(main(["deliver", "--target", "tid", "--message", "hello"]), 1)
        with patch("sys.stderr"):
            self.assertEqual(main(["deliver", "--target", "tid"]), 1)

