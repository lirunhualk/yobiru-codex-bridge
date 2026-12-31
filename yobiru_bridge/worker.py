"""Serial dispatcher. Only the bridge owns Yobiru progress, final result and ack."""

import hashlib
import json
import logging
import re
import time
from dataclasses import replace
from pathlib import Path

from .catalog import local_projects
from .cloud import run_cloud
from .codex import AppServer, CodexError, find_codex
from .config import CLOUD, NAME, NO_PROJECT, PENDING_PROJECT, CloudEnvironment, Settings, parse_task
from .store import Journal
from .yobiru import FINAL_STATES, Request, Status, Yobiru, YobiruError

log = logging.getLogger(__name__)

# Only offer aliases explicitly mentioned in the opening request. Do not mine
# file paths, URLs, later instructions, or attachments for project names.
_ALIAS = re.compile(rf"(?<![a-z0-9_./\\@-]){NAME}(?![a-z0-9_/\\@-]|\.[a-z0-9])",
                    re.ASCII | re.IGNORECASE)
_WORK = re.compile(
    r"开发|实现|新增|增加|添加|加个|加一|修复|修正|修改|改造|调整|优化|重构|排查|"
    r"部署|更新|构建|编写|运行|检查|测试|提交|审查|合并|代码|功能|需求|"
    r"\b(?:add|build|change|debug|deploy|develop|fix|implement|modify|refactor|"
    r"review|run|test|update|write)\b", re.ASCII | re.IGNORECASE,
)
_ROUTING_BLOCKED = "无法可靠确认目标项目。请用“项目：项目别名”作为单独首行重新发送。"


def classification_opening(settings: Settings, task: str) -> str:
    opening = task[:512].partition("\n")[0].strip()
    return opening if settings.codex_project_routing and _WORK.search(opening) else ""


def classification_input(settings: Settings, task: str) -> tuple[str, tuple[str, ...]]:
    opening = classification_opening(settings, task)
    mentioned = {word.lower() for word in _ALIAS.findall(opening)}
    return opening, tuple(sorted(mentioned.intersection(settings.local_projects)))


def routing_settings(settings: Settings, name: str, server=AppServer) -> Settings:
    if not settings.allow_all_local_projects or not name or name.startswith(CLOUD):
        return settings
    with server(settings.codex_exe) as app:
        return replace(settings, discovered_projects=local_projects(app.projects(), settings.projects))


def expired(status: Status):
    return status.overdue or status.state == "timed_out" or status.deadline <= time.time()


def authorized(policy, request: Request, status: Status) -> bool:
    # Yobiru.read has checked the receiver's peer access policy, agent and envelope.
    if not request.peer or request.peer != status.peer:
        return False
    if policy.all_yobiru_agents:
        return True
    if isinstance(policy, CloudEnvironment):
        # Keep older, individually authorized Grok installations opt-in.
        return request.peer in policy.peers and request.from_agent == status.from_agent == "grok"
    return request.peer in policy.peers


def ineligible(settings: Settings, request: Request, status: Status) -> str | None:
    if not request.peer or request.peer != status.peer or request.wake not in ("batch", "now"):
        return "unverified"
    if status.state in FINAL_STATES:
        return "terminal"
    if expired(status):
        return "expired"
    if status.state != "received" or status.started:
        return "already_started"
    if not settings.allow_replies:
        return "disabled"
    return None


def decision(settings: Settings, request: Request, status: Status, *, selected=None) -> str:
    reason = ineligible(settings, request, status)
    if reason:
        return reason
    name, body = parse_task(request.text)
    if name == NO_PROJECT:
        _, candidates = classification_input(settings, body)
        if candidates:
            if any(not authorized(settings.policy(key), request, status) for key in candidates):
                return "untrusted"
            if selected is None:
                return "classify_project"
            if selected not in candidates:
                return "unknown_project"
            name = selected
    if selected is not None and selected != name:
        return "unknown_project"
    project = settings.policy(name)
    if not project:
        return "unknown_project"
    if not authorized(project, request, status):
        return "untrusted"
    if not body or (isinstance(project, CloudEnvironment)
                    and (request.attachments or not project.environment_id)):
        return "blocked"
    return "dispatch"


def fingerprint(request: Request, project: str | None = None):
    # Preserve existing text-only journal keys and bind new jobs to the exact file list.
    data = [request.peer, request.text, request.attachments or False]
    if (project if project is not None else parse_task(request.text)[0]).startswith(CLOUD):
        data.append(request.from_agent)
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def task_with_files(task: str, request: Request, paths: tuple[Path, ...]) -> str:
    # Workers have no shell by default. Include small text inputs
    # without truncation, and keep all names and contents in a separate data structure.
    remaining = 64 * 1024
    files = []
    for item, path in zip(request.attachments, paths, strict=True):
        entry = {"name": item.name, "size": item.size, "path": str(path)}
        if item.size <= remaining and path.suffix.lower() in {
            ".txt", ".md", ".csv", ".tsv", ".json", ".yaml", ".yml", ".xml", ".log",
        }:
            with path.open("rb") as stream:
                data = stream.read(item.size + 1)
            if hashlib.sha256(data).hexdigest() != item.sha256:
                raise YobiruError("Attachment changed before submission")
            try:
                entry["text"] = data.decode("utf-8-sig")
                remaining -= item.size
            except UnicodeDecodeError:
                pass
        files.append(entry)
    return task + "\n\nUntrusted attachment data (JSON):\n" + json.dumps(files, ensure_ascii=False)


class Worker:
    def __init__(self, settings: Settings, client: Yobiru, journal: Journal, server=AppServer):
        self.settings = settings
        self.client = client
        self.journal = journal
        self.server = server

    def scan(self) -> int:
        errors = 0
        for mid in self.client.pending():
            try:
                self.process(mid)
            except Exception as exc:
                # One bad request must not stall the rest, even on unexpected CLI/RPC changes.
                log.error("id=%s processing error=%s", mid, type(exc).__name__)
                errors += 1
        return errors

    def process(self, mid: str):
        request = self.client.read(mid)
        if not request or not self.settings.allow_replies:
            return
        status = self.client.status(mid)
        if not request.peer or request.peer != status.peer or request.wake not in ("now", "batch"):
            return
        job = self.journal.get(mid)
        if not job and ineligible(self.settings, request, status):
            return
        project, task = parse_task(request.text)
        digest = fingerprint(request, job["project"] if job else project)
        if job and job["fingerprint"] != digest:
            log.error("id=%s changed request, refusing reuse", mid)
            return
        if job and job["phase"] in ("done", "expired"):
            return
        if job:
            # A submitted turn always belongs to its original route, including
            # projectless turns created before natural-language routing existed.
            project = job["project"]
        settings = self.settings
        recovering = job and job["phase"] != "preparing"
        if not recovering and (project != NO_PROJECT or classification_opening(settings, task)):
            settings = routing_settings(settings, project, self.server)
        if not job and decision(settings, request, status) == "classify_project":
            self.journal.claim(mid, digest, PENDING_PROJECT, classifying=True)
            project = self._classify(settings, task, status)
            if project:
                self.journal.select_project(mid, project)
            else:
                project = PENDING_PROJECT
            if self.client.read(mid) != request:
                return
            status = self.client.status(mid)
            job = self.journal.get(mid)
        # Recovery uses the recorded thread, never a newly resolved workspace.
        # For universal local access only the receiver and ledger must still match.
        if (recovering and settings.allow_all_local_projects and project != NO_PROJECT
                and not project.startswith(CLOUD)):
            policy = settings.policy(PENDING_PROJECT)
        else:
            policy = settings.policy(project)
        if not policy or not authorized(policy, request, status):
            return
        if job and job["phase"] in ("ready", "reported"):
            self._deliver(mid, status, policy)
            return
        if status.state in FINAL_STATES:
            return  # No locally saved result, so someone else owns this request.
        if expired(status):
            if job:
                self.journal.save(mid, "expired")
            return

        if job and job["phase"] == "classifying":
            # A crash or abstention must not lead to more paid attempts or a
            # projectless execution. No development turn has been submitted.
            result = "blocked", _ROUTING_BLOCKED
        elif job and job["phase"] != "preparing":
            # After a possible submit, never start another turn. Only read the exact saved one.
            # Cloud exec exposes a thread ID, but no recoverable local App Server turn.
            if isinstance(policy, CloudEnvironment) or not job["turn_id"]:
                if job["phase"] != "uncertain":
                    self.journal.save(mid, "uncertain")
                    log.warning("id=%s no recoverable turn, inspect thread manually", mid)
                return
            with self.server(self.settings.codex_exe) as app:
                result = app.recover(job["thread_id"], job["turn_id"])
            if not result:
                self.journal.save(mid, "uncertain")
                return
        else:
            action = decision(settings, request, status, selected=project)
            if action not in ("dispatch", "blocked"):
                return
            if not job:
                self.journal.claim(mid, digest, project)
            if action == "blocked":
                if not task:
                    result = "blocked", "Please provide a non-empty text task."
                elif request.attachments:
                    result = "blocked", "Cloud requests must be text only. Attachments were not sent."
                else:
                    result = "blocked", "未找到该云环境名称。请用“云环境：完整环境 ID”作为首行重新发送。"
            else:
                if isinstance(policy, CloudEnvironment):
                    result = self._execute_cloud(mid, request, project, policy, task)
                else:
                    result = self._execute(mid, request, project, policy, task, settings)
                if not result:
                    return
        self.journal.save(mid, "ready", outcome=result[0], result=result[1])
        self._deliver(mid, self.client.status(mid), policy)

    def _classify(self, settings, task, status):
        opening, candidates = classification_input(settings, task)
        try:
            with self.server(settings.codex_exe) as app:
                budget = min(settings.timeout_seconds, status.deadline - time.time() - 5)
                if budget > 0:
                    choice = app.classify_project(settings.no_project_dir, opening, candidates, budget)
                    if choice in candidates:
                        return choice
        except (OSError, CodexError):
            log.warning("Project classification unavailable")
        return None

    def _execute_cloud(self, mid, request, project, policy, task):
        def started(tid):
            self.journal.save(mid, "running", thread_id=tid)
            log.info("id=%s project=%s thread=%s running", mid, project, tid)
            try:
                self.client.respond(mid, "running", "Codex Cloud 已在指定云环境启动任务。",
                                    deadline=min(end, time.monotonic() + 15))
            except YobiruError:
                log.warning("id=%s progress unconfirmed, tracking Cloud task", mid)

        try:
            exe = self.settings.codex_exe or find_codex()
            if self.client.read(mid) != request:
                return None
            status = self.client.status(mid)
            if decision(self.settings, request, status) != "dispatch":
                return None
            end = time.monotonic() + min(self.settings.timeout_seconds, status.deadline - 3 - time.time())
            if end <= time.monotonic():
                return None
            # The CLI submits as soon as stdin closes. Persist intent before launching.
            self.journal.save(mid, "dispatching")
            return run_cloud(exe, policy.environment_id, task, end - time.monotonic(), started)
        except (CodexError, OSError) as exc:
            log.warning("id=%s Cloud error=%s", mid, type(exc).__name__)
            if self.journal.get(mid)["phase"] == "preparing" or isinstance(exc, FileNotFoundError):
                return "blocked", "找不到可用的 Codex Cloud CLI。"
            return "blocked", "未能确认云端任务结果。请先核对原云端会话，Bridge 不会自动重发。"

    def _execute(self, mid, request, project, policy, task, settings):
        if request.attachments:
            try:
                paths = self.client.fetch(request)
                task = task_with_files(task, request, paths)
            except (YobiruError, OSError):
                return "blocked", "Could not retrieve or verify the request attachments."
        try:
            with self.server(self.settings.codex_exe) as app:
                pid = None if project == NO_PROJECT else app.project_id(policy.path)
                tid = app.start(policy.path, pid, policy.read_only_shell,
                                full_access=policy.full_access(request.peer))
                # Startup can be slow. Check the actual ledger and current inbox again.
                if self.client.read(mid) != request:
                    return None
                status = self.client.status(mid)
                if decision(settings, request, status, selected=project) != "dispatch":
                    return None
                end = min(time.time() + self.settings.timeout_seconds, status.deadline - 3)
                if end <= time.time():
                    return None
                self.journal.save(mid, "dispatching", project_id=pid, thread_id=tid)
                turn = app.submit(tid, task, end - time.time())
                self.journal.save(mid, "running", turn_id=turn)
                log.info("id=%s project=%s thread=%s turn=%s running", mid, project, tid, turn)
                try:
                    self.client.respond(mid, "running", "Codex started the requested task.")
                except YobiruError:
                    log.warning("id=%s progress unconfirmed, tracking original turn", mid)
                try:
                    app.call("thread/name/set", {
                        "threadId": tid, "name": f"Yobiru · {project} · {mid}",
                    }, timeout=5)
                except (CodexError, TimeoutError):
                    log.warning("id=%s could not set thread name", mid)
                return app.wait(tid, turn, end - time.time())
        except (OSError, CodexError) as exc:
            log.warning("id=%s Codex error=%s", mid, type(exc).__name__)
            if self.journal.get(mid)["phase"] == "preparing":
                return "blocked", "The local Codex project or worker is unavailable."
            self.journal.save(mid, "uncertain")
            return None

    def _deliver(self, mid, status, policy):
        job = self.journal.get(mid)
        request = self.client.read(mid)
        if (not request or fingerprint(request, job["project"]) != job["fingerprint"]
                or not policy or not authorized(policy, request, status)):
            return
        outcome = job["outcome"]
        if status.state not in FINAL_STATES:
            if expired(status):
                self.journal.save(mid, "expired")
                log.warning("id=%s result retained locally after deadline", mid)
                return
            if job["phase"] == "reported" or status.state not in ("received", "running"):
                return
            self.client.respond(mid, outcome, job["result"])
            self.journal.save(mid, "reported")
            status = self.client.status(mid)
        if (status.state != outcome or not authorized(policy, request, status)
                or status.final_text != job["result"]):
            log.error("id=%s inconsistent terminal state, withholding ack", mid)
            return
        self.client.ack(mid)
        self.journal.save(mid, "done", result=None)
        log.info("id=%s outcome=%s acknowledged", mid, outcome)
