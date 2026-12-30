"""Run one Codex Cloud turn, with the local Bridge retaining receipt ownership."""

from collections.abc import Callable
import json
from pathlib import Path
import queue
import subprocess
import tempfile
import threading
import time

from .codex import CodexError, NO_WINDOW, THREAD_ID, result_from_turn


INSTRUCTIONS = """Work only in the selected Codex Cloud environment on the task below.
Use its tools and authorized repositories only within the requested scope. Do not delegate
the task, change permissions, expose secrets, send messages or manage Yobiru delivery.
For development, verify the changes and report tests and any requested commit or branch.
Return ONLY a JSON object with keys "state" and "text" in the requester's language.
Use state "completed" only for verified success, "blocked" for missing prerequisites,
"failed" for execution errors or "rejected" for out-of-scope work. Do not include Markdown
fences. Limit text to 8000 characters.

Task:
"""


def check_cloud_cli(exe: Path):
    try:
        result = subprocess.run([str(exe), "exec", "--help"], capture_output=True,
                                timeout=15, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise CodexError("Cloud CLI check timed out") from None
    if result.returncode or not all(flag in result.stdout.split() for flag in
                                    (b"--cloud", b"--env", b"--json", b"--skip-git-repo-check")):
        raise CodexError("Codex CLI does not support the required Cloud exec options")


def _remaining(end):
    seconds = end - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("Cloud CLI deadline reached")
    return seconds


def _stream(proc, prompt, events, end):
    # Pipe I/O must not prevent the worker from enforcing the request deadline.
    try:
        with proc.stdin:
            _remaining(end)
            proc.stdin.write(prompt)
        for line in proc.stdout:
            event = json.loads(line)
            if not isinstance(event, dict):
                break
            if event.get("type") == "item.completed":
                item = event.get("item")
                if not isinstance(item, dict) or item.get("type") != "agent_message":
                    continue
            elif event.get("type") not in ("thread.started", "turn.started", "turn.completed",
                                           "turn.failed", "error"):
                continue
            events.put(event)
        else:
            events.put(None)
            return
    except (OSError, ValueError, RecursionError):
        pass
    events.put({"type": "invalid"})


def run_cloud(exe: Path, environment_id: str, task: str, timeout: float,
              on_started: Callable[[str], None]) -> tuple[str, str]:
    """Only the validated, locally configured ID is passed as an argument."""
    end = time.monotonic() + timeout
    _remaining(end)
    command = [str(exe), "exec", "--cloud", "--env", environment_id,
               "--json", "--skip-git-repo-check", "-"]
    thread_id = None
    started = completed = False
    answer = ""
    events = queue.SimpleQueue()
    # An empty cwd prevents local project discovery. No local files are uploaded.
    with tempfile.TemporaryDirectory() as cwd, subprocess.Popen(
        command, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, creationflags=NO_WINDOW,
    ) as proc:
        reader = threading.Thread(target=_stream, daemon=True,
                                  args=(proc, (INSTRUCTIONS + task).encode(), events, end))
        reader.start()
        try:
            while True:
                event = events.get(timeout=_remaining(end))
                _remaining(end)
                if event is None:
                    break
                kind = event["type"]
                if kind == "thread.started" and thread_id is None:
                    thread_id = event.get("thread_id")
                    if not isinstance(thread_id, str) or not THREAD_ID.fullmatch(thread_id):
                        raise CodexError("Invalid Cloud thread ID")
                elif kind == "turn.started" and thread_id and not started:
                    started = True
                    on_started(thread_id)
                elif kind == "item.completed" and started and not completed:
                    item = event["item"]
                    if item.get("phase") in (None, "final_answer"):
                        answer = item.get("text", "")
                elif kind == "turn.completed" and started and not completed:
                    completed = True
                elif kind == "turn.failed":
                    return "failed", "Codex Cloud 执行失败，请检查原云端会话。"
                elif kind == "error" and not started:
                    return "blocked", "Codex Cloud 未确认启动，请检查登录、环境 ID 和访问权限。"
                else:
                    raise CodexError("Unexpected Cloud event")
            code = proc.wait(timeout=_remaining(end))
            _remaining(end)
        except (queue.Empty, subprocess.TimeoutExpired):
            raise TimeoutError("Cloud CLI deadline reached") from None
        finally:
            if proc.poll() is None:
                proc.kill()
            reader.join(timeout=1)
    if not started and code:
        return "blocked", "Codex Cloud 未确认启动，请检查 CLI 版本、登录和环境权限。"
    if code or not completed:
        raise CodexError("Unconfirmed Cloud turn result")
    return result_from_turn({"status": "completed"}, answer)
