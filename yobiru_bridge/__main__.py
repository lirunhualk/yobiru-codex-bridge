"""Command-line entry point. Running with no command never consumes messages."""

import argparse
from contextlib import closing
from dataclasses import replace
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
import time

from .cloud import check_cloud_cli
from .codex import AppServer, CodexError, find_codex
from .config import CLOUD, NO_PROJECT, PENDING_PROJECT, Project, load, parse_task
from .store import Journal, exclusive, recent
from .worker import Worker, decision, ineligible, routing_settings
from .yobiru import Yobiru, YobiruError


def show(**values):
    if sys.stdout:
        print(json.dumps(values, ensure_ascii=False), flush=True)


def doctor(settings, client):
    client.check()
    if settings.allow_all_local_projects:
        settings = routing_settings(settings, NO_PROJECT, AppServer)
        show(allow_all_local_projects=True, aliases=sorted(settings.local_projects),
             codex_project_routing=settings.codex_project_routing)
        if not settings.local_projects:
            raise CodexError("No unambiguous local Codex projects")
    if settings.allow_cloud or settings.grok_cloud:
        check_cloud_cli(settings.codex_exe or find_codex())
        show(allow_cloud=settings.allow_cloud, cloud_environments=sorted(settings.cloud_environments),
             grok_cloud=sorted(settings.grok_cloud), check="cli_options_ok")
    with AppServer(settings.codex_exe) as app:
        try:
            account = app.call("account/read", {})
        except (TimeoutError, CodexError):
            # Workspace routing can still be starting after initialize.
            logging.warning("Codex login check unavailable, retrying once")
            time.sleep(1)
            account = app.call("account/read", {})
        if not account.get("account"):
            raise CodexError("Sign into the local Codex App first")
        checked = set()
        for name in (NO_PROJECT, *settings.local_projects):
            project = settings.policy(name)
            modes = {True} if project.all_yobiru_agents else {
                project.full_access(peer) for peer in project.peers
            }
            if settings.allow_all_local_projects and name != NO_PROJECT:
                if project.path in checked:
                    continue
                checked.add(project.path)
            pid = None if name == NO_PROJECT else app.project_id(project.path)
            for full_access in sorted(modes):
                app.start(project.path, pid, project.read_only_shell,
                          full_access=full_access, ephemeral=True)
                show(project=name, project_id=pid, full_access=full_access,
                     read_only_shell=project.read_only_shell and not full_access, check="ok")
    show(agent=settings.agent, state_dir=str(settings.state_dir),
         allow_replies=settings.allow_replies, codex_exe=str(settings.codex_exe))


def preview(settings, client):
    current = settings
    for mid in client.pending():
        req = client.read(mid)
        if not req:
            show(id=mid, action="unverified")
            continue
        status = client.status(mid)
        name, _ = parse_task(req.text)
        if (settings.allow_all_local_projects and current.discovered_projects is None
                and name and not name.startswith(CLOUD)
                and ineligible(settings, req, status) in (None, "disabled")):
            current = routing_settings(settings, name, AppServer)
        action = decision(current, req, status)
        if action == "classify_project":
            name = PENDING_PROJECT
        policy = current.policy(name)
        show(id=mid, peer=req.peer, dns_name=req.dns_name, wake=req.wake,
             project=name, state=status.state,
             full_access=None if name == PENDING_PROJECT else bool(
                 isinstance(policy, Project) and req.peer and req.peer == status.peer
                 and policy.full_access(req.peer)),
             action=action)


def serve(worker, interval, once):
    log = logging.getLogger(__name__)
    log.info("Bridge started")
    while True:
        try:
            errors = worker.scan()
        except YobiruError as exc:
            errors = 1
            log.error("Inbox unavailable: %s", exc)
        if once:
            return int(bool(errors))
        time.sleep(interval)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m yobiru_bridge")
    parser.add_argument("--config", type=Path, default=Path("bridge.toml"))
    parser.add_argument("command", choices=[
        "projects", "doctor", "preview", "status", "once", "run", "deliver",
    ])
    parser.add_argument("--target", help="Exact thread ID or unique exact title for deliver")
    parser.add_argument("--message", help="Message text for deliver")
    args = parser.parse_args(argv)
    if sys.stdout:
        sys.stdout.reconfigure(errors="backslashreplace")
    if sys.stderr:
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        if args.command == "projects":
            with AppServer(find_codex()) as app:
                for project in app.projects():
                    show(project=project["name"], id=project["id"], roots=project["roots"])
            return 0
        if args.command == "deliver":
            if not args.target or not args.message:
                raise ValueError("deliver requires --target and --message")
            exe = None
            if args.config.is_file():
                exe = load(args.config).codex_exe
            with AppServer(exe or find_codex()) as app:
                result = app.deliver(args.target, args.message)
            show(**result)
            if result["state"] in ("steered", "started", "completed"):
                return 0
            return 2 if result["state"] == "skipped" else 1
        settings = load(args.config)
        if args.command == "status":
            show(state_dir=str(settings.state_dir), jobs=recent(settings.state_dir))
            return 0
        client = Yobiru(settings.yobiru_cli, settings.yobiru_home, settings.agent)
        if args.command == "preview":
            preview(settings, client)
            return 0
        if args.command == "doctor":
            settings = replace(settings, codex_exe=settings.codex_exe or find_codex())
            doctor(settings, client)
            if not settings.allow_replies:
                raise ValueError("Execution disabled. Set allow_replies=true to enable dispatch.")
            return 0
        if not settings.allow_replies:
            raise ValueError("Execution disabled. Use preview to inspect pending requests.")
        client.check()
        with exclusive(settings.state_dir):
            handler = RotatingFileHandler(settings.state_dir / "bridge.log", maxBytes=1_000_000,
                                          backupCount=3, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            logging.getLogger().addHandler(handler)
            logging.getLogger().setLevel(logging.INFO)
            try:
                with closing(Journal(settings.state_dir)) as journal:
                    worker = Worker(settings, client, journal)
                    return serve(worker, settings.poll_seconds, args.command == "once")
            finally:
                logging.getLogger().removeHandler(handler)
                handler.close()
    except KeyboardInterrupt:
        return 130
    except (ValueError, RuntimeError, CodexError, OSError) as exc:
        if sys.stderr:
            print(f"Bridge error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
