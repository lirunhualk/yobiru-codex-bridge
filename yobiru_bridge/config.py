"""Local, explicit routing policy. No path or command comes from the envelope."""

from dataclasses import dataclass
import os
from pathlib import Path
import re
import tomllib

NAME = r"[a-z0-9][a-z0-9_-]{0,62}"
# Display and journal label only. It cannot collide with a configured alias.
NO_PROJECT = "无项目"
HEADER = re.compile(
    rf"\A\s*(?:YOBIRU-({NAME})-TASK[：:]|(?:project|项目)[ \t]*[：:][ \t]*({NAME})[ \t]*(?:\r?\n|$))",
    re.IGNORECASE | re.ASCII,
)
HEADER_PREFIX = re.compile(r"(?:YOBIRU-[^\r\n]*?-TASK\b|(?:project|项目)\s*[：:])", re.IGNORECASE)


@dataclass(frozen=True)
class Project:
    path: Path
    peers: frozenset[str]
    read_only_shell: bool = False


@dataclass(frozen=True)
class Settings:
    yobiru_cli: Path
    yobiru_home: Path
    agent: str
    projects: dict[str, Project]
    codex_exe: Path | None = None
    allow_replies: bool = False
    poll_seconds: int = 15
    timeout_seconds: int = 600

    @property
    def state_dir(self):
        return self.yobiru_home / "yobiru-codex-bridge"

    @property
    def no_project_dir(self):
        return self.state_dir / "no-project"

    def policy(self, name: str) -> Project | None:
        if name == NO_PROJECT:
            # Reuse verified devices, never the shell permission of any project.
            peers = frozenset(peer for project in self.projects.values() for peer in project.peers)
            return Project(self.no_project_dir, peers)
        return self.projects.get(name)


def parse_task(text: str) -> tuple[str, str]:
    text = text.strip().removeprefix("\ufeff").lstrip()
    match = HEADER.match(text)
    if match:
        return (match[1] or match[2]).lower(), text[match.end():].strip()
    if HEADER_PREFIX.match(text):
        return "", ""  # Never downgrade a malformed explicit route.
    return NO_PROJECT, text


def _path(value: str) -> Path:
    if not isinstance(value, str):
        raise ValueError("Expected a path")
    path = Path(os.path.expandvars(value)).expanduser()
    if not path.is_absolute():
        raise ValueError("Expected an absolute path or a path starting with ~/")
    return path.resolve()


def _flag(table, key):
    value = table.get(key, False)
    if type(value) is not bool:
        raise ValueError(f"{key} must be a boolean")
    return value


def load(path: Path) -> Settings:
    with path.open("rb") as stream:
        raw = tomllib.load(stream)
    if set(raw) - Settings.__dataclass_fields__.keys():
        raise ValueError("Unknown setting")
    projects = {}
    if not isinstance(raw.get("projects"), dict) or not raw["projects"]:
        raise ValueError("Configure at least one project")
    for name, row in raw["projects"].items():
        if (not re.fullmatch(NAME, name) or not isinstance(row, dict)
                or set(row) - {"path", "peers", "read_only_shell"}):
            raise ValueError("Invalid project name or setting")
        peers = row.get("peers")
        if not isinstance(peers, list) or not peers or not all(
            isinstance(peer, str) and re.fullmatch(r"(?:node:[0-9a-f]+|[a-z0-9][a-z0-9.-]*)", peer)
            for peer in peers
        ):
            raise ValueError("Specify exact verified Yobiru peer names for each project")
        root = _path(row.get("path"))
        if not root.is_dir():
            raise ValueError(f"Missing directory for project {name}")
        projects[name] = Project(root, frozenset(peers), _flag(row, "read_only_shell"))
    agent = raw.get("agent", "codex")
    if not isinstance(agent, str) or not re.fullmatch(NAME, agent):
        raise ValueError("Invalid Yobiru agent")
    poll = raw.get("poll_seconds", 15)
    timeout = raw.get("timeout_seconds", 600)
    if type(poll) is not int or not 1 <= poll <= 3600:
        raise ValueError("poll_seconds must be 1..3600")
    if type(timeout) is not int or not 10 <= timeout <= 86400:
        raise ValueError("timeout_seconds must be 10..86400")
    exe = _path(raw["codex_exe"]) if "codex_exe" in raw else None
    if exe and (not exe.is_file() or (os.name == "nt" and exe.suffix.lower() != ".exe")):
        raise ValueError("Expected the Codex App executable")
    return Settings(
        _path(raw.get("yobiru_cli")), _path(raw.get("yobiru_home", "~/.tailmsg")),
        agent, projects, exe, _flag(raw, "allow_replies"), poll, timeout,
    )
