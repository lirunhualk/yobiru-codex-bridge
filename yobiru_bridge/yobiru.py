"""Local Yobiru 0.7.43 adapter. The receiver remains the sole transport owner."""

import json
import re
import runpy
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path


FINAL_STATES = frozenset({"completed", "failed", "blocked", "rejected"})
_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")


class YobiruError(RuntimeError):
    """Safe to log. Never include CLI output, message bodies or command lines."""


@dataclass(frozen=True)
class Request:
    message_id: str
    peer: str
    dns_name: str
    text: str = field(repr=False)
    wake: str
    attachments: bool


@dataclass(frozen=True)
class Status:
    state: str
    deadline: float
    overdue: bool
    started: bool
    peer: str = ""
    final_text: str | None = field(default=None, repr=False)


def _valid_id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _require_id(mid: str) -> None:
    if not _valid_id(mid):
        raise YobiruError("Invalid Yobiru request ID")


# tailmsg's CLI takes TEXT as a positional argument. Supply that argument inside
# the child so it is absent from the OS process list and Windows command line.
_STDIN_RESPONSE = """
import runpy, sys
sys.argv = sys.argv[1:] + [sys.stdin.buffer.read().decode('utf-8')]
runpy.run_path(sys.argv[0], run_name='__main__')
"""


class Yobiru:
    def __init__(self, cli: Path, home: Path, agent: str):
        self.cli = Path(cli).resolve()
        # yobiru.py delegates these commands to this sibling. Invoke it directly
        # so the timeout and CREATE_NO_WINDOW apply to the actual worker.
        self.core = self.cli.with_name("tailmsg.py")
        self.home = Path(home).resolve()
        self.agent = agent
        self._policy = None

    def _config(self) -> dict:
        try:
            if self.cli.name not in {"tailmsg.py", "yobiru.py"} or not self.cli.is_file():
                raise YobiruError("Expected the installed Yobiru CLI script")
            if not self.core.is_file() or not (self.home / "inbox").is_dir():
                raise YobiruError("Missing Yobiru core script or inbox")
            if self._policy is None:
                # Same policy functions as the receiver. Load only the explicitly
                # configured installation. Reload mutable configuration every time.
                self._policy = runpy.run_path(str(self.core))
            raw = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
            cfg, agents = self._policy["parse_config"](raw)
            if self.agent not in agents and self.agent != cfg.get("default_agent"):
                raise YobiruError("Agent not configured in Yobiru")
            return cfg
        except YobiruError:
            raise
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, ImportError, SyntaxError):
            raise YobiruError("Cannot load Yobiru installation or config") from None

    def _run(self, *args: str, text: str | None = None) -> str:
        python = Path(sys.executable)
        if python.name.lower() == "pythonw.exe":
            python = python.with_name("python.exe")
        command = [str(python), "-I", "-B", "-X", "utf8"]
        if text is not None:
            command.extend(["-c", _STDIN_RESPONSE])
        command.extend([str(self.core), "--home", str(self.home), *args])
        try:
            result = subprocess.run(
                command,
                input=text.encode("utf-8") if text is not None else b"",
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                timeout=30,
                check=True,
            )
            return result.stdout.decode("utf-8")
        except (OSError, ValueError, subprocess.SubprocessError):
            raise YobiruError(f"Yobiru {args[0]} failed") from None

    def _json(self, *args: str, text: str | None = None):
        try:
            return json.loads(self._run(*args, text=text))
        except ValueError:
            raise YobiruError("Invalid JSON from Yobiru") from None

    def check(self) -> None:
        self._config()
        self._run("--help")

    def pending(self) -> list[str]:
        self._config()
        rows = self._json("inbox", "--pending", "--json", f"--agent={self.agent}")
        if not isinstance(rows, list):
            raise YobiruError("Invalid Yobiru inbox")
        eligible = [
            row for row in rows
            if isinstance(row, dict) and _valid_id(row.get("id"))
            and row.get("tracked_request") is True and row.get("kind") == "request"
            and row.get("agent") == self.agent and row.get("agent_known") is True
            and row.get("acked") is False and row.get("wake") in ("now", "batch")
        ]
        # The CLI already orders messages oldest first. Preserve that within a priority.
        eligible.sort(key=lambda row: row["wake"] != "now")
        return [row["id"] for row in eligible]

    def read(self, mid: str) -> Request | None:
        _require_id(mid)
        cfg = self._config()
        path = self.home / "inbox" / (mid + ".json")
        # The CLI accepts prefixes. Only exact, regular inbox files are eligible.
        if path.is_symlink() or not path.is_file():
            return None
        rec = self._json("show", "--", mid)
        try:
            env, received = rec["envelope"], rec["received"]
            peer, wake = received["peer"], received["wake"]["effective"]
            if (
                rec.get("acked_at") or env["id"] != mid or "request" not in env
                or self._policy["validate_env"](env)
                or received.get("agent") != self.agent
                or env.get("agent", self.agent) != self.agent
                or received.get("agent_status") not in ("known", "default")
                or wake not in ("now", "batch")
                or env["from"].lower().rstrip(".") != peer["node"]
                or not self._policy["sender_matches"](env, peer)
                or not self._policy["access_decision"](cfg, peer)[0]
            ):
                return None
            return Request(
                mid, peer["node"], peer.get("dns_name", ""), env.get("text", ""), wake,
                bool(env.get("fetch") or env["request"].get("uploads")),
            )
        except (KeyError, TypeError, AttributeError, ValueError):
            return None

    def status(self, mid: str) -> Status:
        _require_id(mid)
        row = self._json("request", "status", "--direction", "incoming", "--json", "--", mid)
        try:
            deadline = datetime.fromisoformat(row["deadline"])
            if (
                row["id"] != mid or row["direction"] != "incoming" or deadline.tzinfo is None
                or row["state"] not in FINAL_STATES | {"received", "running", "timed_out", "pending"}
                or type(row["overdue"]) is not bool or type(row["start_confirmed"]) is not bool
                or not isinstance(row["peer"], str) or not row["peer"]
            ):
                raise ValueError
            final = row["response"]["text"] if row["state"] in FINAL_STATES else None
            return Status(
                row["state"], deadline.timestamp(), row["overdue"], row["start_confirmed"], row["peer"], final
            )
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            raise YobiruError("Invalid Yobiru request status") from None

    def respond(self, mid: str, state: str, text: str) -> dict:
        if state not in FINAL_STATES | {"running"} or not isinstance(text, str):
            raise YobiruError("Invalid Yobiru response")
        request = self.read(mid)
        if not request or self.status(mid).peer != request.peer:
            raise YobiruError("Unverified Yobiru response target")
        result = self._json("request", "respond", "--state", state, "--", mid, text=text)
        if (
            not isinstance(result, dict) or result.get("id") != mid or result.get("state") != state
            or not _valid_id(result.get("response_id"))
            or not (result.get("queued") is True or result.get("stored") is True)
        ):
            raise YobiruError("Yobiru response persistence unconfirmed")
        return result

    def ack(self, mid: str) -> None:
        _require_id(mid)
        self._config()
        path = self.home / "inbox" / (mid + ".json")
        if path.is_symlink() or not path.is_file() or self.status(mid).state not in FINAL_STATES:
            raise YobiruError("Yobiru ack requires a durable final response")
        if self._run("ack", "--", mid).strip() != f"acked {mid}":
            raise YobiruError("Yobiru ack unconfirmed")
