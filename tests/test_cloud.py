"""Offline Codex Cloud CLI protocol tests. No credentials or network required."""

import json
from pathlib import Path
from subprocess import Popen
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from yobiru_bridge.cloud import check_cloud_cli, run_cloud
from yobiru_bridge.codex import CodexError


THREAD = "00000000-0000-4000-8000-000000000001"
START = [{"type": "thread.started", "thread_id": THREAD}, {"type": "turn.started"}]
DONE = {"type": "turn.completed"}
TASK = "在云端开发\n--env wrong"
ENV = "env_offline"

# Run a real child so closing stdin, streaming stdout and reaping it are exercised.
CHILD = """
import sys, time
if not %r in sys.stdin.buffer.read().decode('utf-8'):
    sys.exit(99)
print('private diagnostic', file=sys.stderr)
print(sys.argv[1], end='', flush=True)
time.sleep(float(sys.argv[2]))
sys.exit(int(sys.argv[3]))
""" % TASK


def message(text, phase="final_answer"):
    return {"type": "item.completed", "item": {
        "type": "agent_message", "phase": phase, "text": text,
    }}


ANSWER = message(json.dumps({"state": "completed", "text": "已完成"}))
DRAFT = message(json.dumps({"state": "completed", "text": "private draft"}), "commentary")


class CloudTests(unittest.TestCase):
    def invoke(self, events, *, code=0, delay=0, timeout=5, on_started=None):
        data = "".join((e if isinstance(e, str) else json.dumps(e)) + "\n" for e in events)
        self.started = Mock(side_effect=on_started)

        def launch(argv, **kwargs):
            self.assertFalse(kwargs.get("shell"))
            self.process = Popen([sys.executable, "-I", "-S", "-c", CHILD, data,
                                  str(delay), str(code)], **kwargs)
            return self.process

        with tempfile.TemporaryDirectory() as home, patch(
                "yobiru_bridge.cloud.subprocess.Popen", side_effect=launch) as popen:
            exe = Path(home) / "offline-codex.exe"
            try:
                result = run_cloud(exe, ENV, TASK, timeout, self.started)
            except (CodexError, OSError) as exc:
                result = "failed", str(exc)
            popen.assert_called_once()
            self.assertIsNotNone(self.process.poll())
            self.argv = list(map(str, popen.call_args.args[0]))
            self.assertEqual(self.argv[:2], [str(exe), "exec"])
            return result

    @patch("yobiru_bridge.cloud.subprocess.run")
    def test_cli_must_advertise_cloud_exec(self, run):
        exe = Path("offline-codex.exe")
        run.return_value = Mock(returncode=0, stdout=b"--cloud --env <ENV_ID> --json --skip-git-repo-check")
        check_cloud_cli(exe)
        self.assertEqual(run.call_args.args[0], [str(exe), "exec", "--help"])
        run.return_value.stdout = b"--cloud --env-file --json --skip-git-repo-check"
        with self.assertRaises(CodexError):
            check_cloud_cli(exe)

    def test_explicit_environment_stdin_and_only_final_answer(self):
        result = self.invoke([*START, ANSWER, DRAFT, DONE])
        self.assertEqual(result, ("completed", "已完成"))
        self.started.assert_called_once_with(THREAD)
        self.assertIn("--cloud", self.argv)
        self.assertIn("--json", self.argv)
        self.assertIn("--skip-git-repo-check", self.argv)
        self.assertEqual(self.argv[self.argv.index("--env") + 1], ENV)
        self.assertEqual(self.argv[-1], "-")
        self.assertNotIn("在云端开发", " ".join(self.argv))

    def test_missing_or_invalid_start_does_not_report_running(self):
        for events in (
            [],
            [{"type": "error", "message": "private startup error"}],
            [START[0], ANSWER, DONE],
            [START[1], ANSWER, DONE],
            [dict(START[0], thread_id="private"), START[1], ANSWER, DONE],
        ):
            with self.subTest(events=events):
                state, text = self.invoke(events)
                self.assertIn(state, ("blocked", "failed"))
                self.assertNotIn("private", text)
                self.started.assert_not_called()

    def test_unverified_results_fail_without_echoing_child_data(self):
        for tail, code in (
            ([DRAFT, DONE], 0),
            (["private malformed event", ANSWER, DONE], 0),
            ([message("private invalid answer"), DONE], 0),
            ([message('{"state":"completed","text":"private","extra":1}'), DONE], 0),
            ([ANSWER], 0),
            ([ANSWER, {"type": "turn.failed", "error": {"message": "private"}}], 0),
            ([ANSWER, DONE], 1),
        ):
            with self.subTest(tail=tail, code=code):
                state, text = self.invoke([*START, *tail], code=code)
                self.assertIn(state, ("blocked", "failed"))
                self.assertNotIn("private", text)

    def test_timeout_reaps_process_without_resubmission(self):
        state, text = self.invoke([*START, ANSWER, DONE], delay=5, timeout=0.2)
        self.assertIn(state, ("blocked", "failed"))
        self.assertNotIn("private", text)

    def test_progress_crossing_deadline_rejects_buffered_success(self):
        with patch("yobiru_bridge.cloud.time.monotonic", return_value=10) as now:
            state, _ = self.invoke([*START, ANSWER, DONE], timeout=5,
                                   on_started=lambda tid: setattr(now, "return_value", 16))
            self.assertNotEqual(state, "completed")
            self.started.assert_called_once_with(THREAD)
