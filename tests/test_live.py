"""Explicit opt-in. Uses real local Codex turns, never the user's Yobiru inbox."""

import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest

from yobiru_bridge.codex import AppServer, find_codex
from yobiru_bridge.store import recent


@unittest.skipUnless(os.getenv("YOBIRU_TEST_CLI"), "set YOBIRU_TEST_CLI for live tests")
class LiveTest(unittest.TestCase):
    @unittest.skipUnless(os.getenv("BRIDGE_LIVE_CLOUD_ENV"), "requires a saved Cloud environment ID")
    def test_cloud_roundtrip(self):
        self._roundtrip(project=False, search=False, cloud=os.environ["BRIDGE_LIVE_CLOUD_ENV"])

    @unittest.skipUnless(os.getenv("BRIDGE_LIVE_CODEX") == "1", "live Codex test requires opt-in")
    def test_roundtrip(self):
        self._roundtrip(project=True, search=False)

    @unittest.skipUnless(os.getenv("BRIDGE_LIVE_SEARCH") == "1", "live Web search requires opt-in")
    def test_web_search(self):
        for project in (False, True):
            with self.subTest(project=project):
                self._roundtrip(project=project, search=True)

    def _roundtrip(self, *, project, search, cloud=None):
        cli = Path(os.environ["YOBIRU_TEST_CLI"]).resolve()
        core = runpy.run_path(str(cli.with_name("tailmsg.py")))
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "config.json").write_text('{"agents":{"codex":{}}}', encoding="utf-8")
            ctx = core["Ctx"](home)
            mid = "0123456789abcdef" if project else "fedcba9876543210"
            stamp = core["iso"](core["now_utc"]())
            node = core["stable_peer_id"]("bridge-test")
            task = "YOBIRU-BRIDGE-TASK: " if project else ""
            if cloud:
                task = ("云环境：demo\nCloud routing smoke test. In the cloud shell, run only "
                        "printf BRIDGE-OK. Do not access any files or modify anything. "
                        "If the command succeeds, return JSON with state completed and text "
                        "exactly BRIDGE-OK. Otherwise return state blocked.")
            elif search:
                task += ("Use built-in Web search once to find the official OpenAI Codex App Server guide. "
                         "If found, return JSON with state completed and text exactly BRIDGE-OK.")
            else:
                task += ("Local Yobiru Bridge smoke test. Use no tools. "
                         "Return JSON with state completed and text exactly BRIDGE-OK.")
            env = {
                "v": 1, "id": mid, "from": node, "to": "local.example.ts.net",
                "ts": stamp, "kind": "request", "agent": "codex", "wake": "batch",
                "text": task,
                "request": {"timeout_seconds": 300, "reply_port": 7766, "transport": "pull", "uploads": []},
            }
            if cloud:
                env["from_agent"] = "grok"
            received = dict(at=stamp, peer=dict(node=node, stable_id="bridge-test", dns_name="test.example.ts.net"),
                            agent="codex", agent_status="known", wake=dict(requested="batch", effective="batch"))
            core["accept_request"](ctx, dict(envelope=env, received=received))
            core["recover_request_inbox"](ctx)
            config = home / "bridge.toml"
            cloud_config = (f"[grok_cloud.demo]\nenvironment_id = {json.dumps(cloud)}\n"
                            f"peers = ['{node}']\n") if cloud else ""
            config.write_text(
                f"yobiru_cli = {json.dumps(str(cli))}\nyobiru_home = {json.dumps(str(home))}\n"
                f"allow_replies = true\n[projects.bridge]\npath = {json.dumps(str(root))}\npeers = ['{node}']\n"
                + cloud_config,
                encoding="utf-8",
            )
            command = [sys.executable, "-m", "yobiru_bridge", "--config", str(config)]
            if not cloud:
                subprocess.run(command + ["doctor"], cwd=root, check=True, timeout=90)
            subprocess.run(command + ["once"], cwd=root, check=True, timeout=360)
            jobs = recent(home / "yobiru-codex-bridge")
            self.assertEqual(len(jobs), 1)
            job = jobs[0]
            self.assertEqual(job["phase"], "done")
            snapshot = core["request_snapshot"](home, mid)
            self.assertTrue(snapshot["start_confirmed"])
            self.assertEqual(snapshot["state"], "completed")
            self.assertEqual(snapshot["response"]["text"], "BRIDGE-OK")
            record = json.loads((home / "inbox" / f"{mid}.json").read_text(encoding="utf-8"))
            self.assertTrue(record["acked_at"])
            subprocess.run(command + ["once"], cwd=root, check=True, timeout=45)
            self.assertEqual(recent(home / "yobiru-codex-bridge"), jobs)
            if cloud:
                self.assertEqual(job["project"], "cloud:demo")
                self.assertTrue(job["thread_id"])
                self.assertIsNone(job["turn_id"])
                return
            with AppServer(find_codex()) as app:
                pid = app.project_id(root) if project else None
                self.assertEqual(job["project_id"], pid)
                if project:
                    page = app.call("thread/list", {"projectId": pid, "limit": 100})
                    self.assertIn(job["thread_id"], [t["id"] for t in page["data"] if t.get("projectId") == pid])
                if search:
                    thread = app.call("thread/read", {
                        "threadId": job["thread_id"], "includeTurns": True,
                    })["thread"]
                    self.assertEqual(thread["id"], job["thread_id"])
                    self.assertEqual(thread.get("projectId"), pid)
                    self.assertEqual([t["id"] for t in thread["turns"]], [job["turn_id"]])
                    self.assertIn("webSearch", [item["type"] for item in thread["turns"][0]["items"]])
                self.assertEqual(app.recover(job["thread_id"], job["turn_id"]), ("completed", "BRIDGE-OK"))
