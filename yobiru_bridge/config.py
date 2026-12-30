"""Local, explicit routing policy. No path or command comes from the envelope."""

from dataclasses import dataclass, field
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
CLOUD = "cloud:"
CLOUD_HEADER = re.compile(
    rf"(?:cloud|云环境)[ \t]*[：:][ \t]*({NAME})[ \t]*(?:\r?\n|$)",
    re.IGNORECASE | re.ASCII,
)
# Accept an opening directive, never infer the target from a mention in the body.
CLOUD_DIRECTIVE = re.compile(
    rf"请在[ \t]*(?:名为[ \t]*)?({NAME})[ \t]*(?:的[ \t]*)?(?:Codex[ \t]*)?云环境"
    r"(?:里|中|内|(?=[，,：:\r\n]|开发|实现|完成))[ \t]*[，,：:]?[ \t]*", re.IGNORECASE | re.ASCII,
)
CLOUD_PREFIX = re.compile(r"(?:cloud|云环境)\s*[：:]|请在[^\r\n，。！？,]*云环境", re.IGNORECASE)


@dataclass(frozen=True)
class Project:
    path: Path
    peers: frozenset[str]
    read_only_shell: bool = False
    full_access_peers: frozenset[str] = frozenset()


@dataclass(frozen=True)
class CloudEnvironment:
    environment_id: str
    peers: frozenset[str]


def _all_peers(projects: dict[str, Project]) -> frozenset[str]:
    return frozenset(peer for project in projects.values() for peer in project.peers)


@dataclass(frozen=True)
class Settings:
    yobiru_cli: Path
    yobiru_home: Path
    agent: str
    projects: dict[str, Project]
    codex_exe: Path | None = None
    allow_replies: bool = False
    poll_seconds: int = 15
    timeout_seconds: int = 86400
    no_project_full_access_peers: frozenset[str] = frozenset()
    grok_cloud: dict[str, CloudEnvironment] = field(default_factory=dict)

    @property
    def state_dir(self):
        return self.yobiru_home / "yobiru-codex-bridge"

    @property
    def no_project_dir(self):
        return self.state_dir / "no-project"

    def policy(self, name: str) -> Project | CloudEnvironment | None:
        if name.startswith(CLOUD):
            return self.grok_cloud.get(name[len(CLOUD):])
        if name == NO_PROJECT:
            # Reuse verified identities, never their project permissions.
            return Project(self.no_project_dir, _all_peers(self.projects),
                           full_access_peers=self.no_project_full_access_peers)
        return self.projects.get(name)


def parse_task(text: str) -> tuple[str, str]:
    text = text.strip().removeprefix("\ufeff").lstrip()
    cloud = CLOUD_HEADER.match(text) or CLOUD_DIRECTIVE.match(text)
    if cloud:
        body = text[cloud.end():].strip()
        if HEADER_PREFIX.match(body) or CLOUD_PREFIX.match(body):
            return "", ""
        return CLOUD + cloud[1].lower(), body
    if CLOUD_PREFIX.match(text):
        return "", ""
    match = HEADER.match(text)
    if match:
        body = text[match.end():].strip()
        if CLOUD_PREFIX.match(body):
            return "", ""
        return (match[1] or match[2]).lower(), body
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


def _authorized_peers(table, key, trusted: frozenset[str]) -> frozenset[str]:
    values = table.get(key, [])
    if not isinstance(values, list) or not all(
        isinstance(peer, str) and peer in trusted for peer in values
    ):
        raise ValueError(f"{key} must be a list of already authorized peers for this route")
    return frozenset(values)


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
                or set(row) - {"path", "peers", "read_only_shell", "full_access_peers"}):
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
        trusted = frozenset(peers)
        projects[name] = Project(root, trusted, _flag(row, "read_only_shell"),
                                 _authorized_peers(row, "full_access_peers", trusted))
    cloud = raw.get("grok_cloud", {})
    if not isinstance(cloud, dict):
        raise ValueError("Expected a table of Grok Cloud environments")
    environments = {}
    for name, row in cloud.items():
        if (not re.fullmatch(NAME, name) or not isinstance(row, dict)
                or set(row) != {"environment_id", "peers"}
                or not isinstance(row["environment_id"], str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.~-]{0,255}", row["environment_id"])):
            raise ValueError("Invalid Grok Cloud alias, environment ID or setting")
        peers = _authorized_peers(row, "peers", _all_peers(projects))
        if not peers:
            raise ValueError("Specify verified Grok peers for each Cloud environment")
        environments[name] = CloudEnvironment(row["environment_id"], peers)
    agent = raw.get("agent", "codex")
    if not isinstance(agent, str) or not re.fullmatch(NAME, agent):
        raise ValueError("Invalid Yobiru agent")
    poll = raw.get("poll_seconds", 15)
    timeout = raw.get("timeout_seconds", 86400)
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
        _authorized_peers(raw, "no_project_full_access_peers", _all_peers(projects)), environments,
    )
