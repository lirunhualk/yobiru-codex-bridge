"""Explicit opt-in. Uses a real local Codex turn, never the user's Yobiru inbox."""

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


@unittest.skipUnless(os.getenv("BRIDGE_LIVE_CODEX") == "1" and os.getenv("YOBIRU_TEST_CLI"),
                     "live Codex smoke test requires explicit opt-in")
class LiveTest(unittest.TestCase):
    def test_roundtrip(self):
        cli = Path(os.environ["YOBIRU_TEST_CLI"]).resolve()
        core = runpy.run_path(str(cli.with_name("tailmsg.py")))
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "config.json").write_text('{"agents":{"codex":{}}}', encoding="utf-8")
            ctx = core["Ctx"](home)
            mid = "0123456789abcdef"
            stamp = core["iso"](core["now_utc"]())
            node = core["stable_peer_id"]("bridge-test")
            env = {
                "v": 1, "id": mid, "from": node, "to": "local.example.ts.net",
                "ts": stamp, "kind": "request", "agent": "codex", "wake": "batch",
                "text": "YOBIRU-BRIDGE-TASK: Local Yobiru Bridge smoke test. Use no tools. "
                        "Return JSON with state completed and text exactly BRIDGE-OK.",
                "request": {"timeout_seconds": 300, "reply_port": 7766, "transport": "pull", "uploads": []},
            }
            received = dict(at=stamp, peer=dict(node=node, stable_id="bridge-test", dns_name="test.example.ts.net"),
                            agent="codex", agent_status="known", wake=dict(requested="batch", effective="batch"))
            core["accept_request"](ctx, dict(envelope=env, received=received))
            core["recover_request_inbox"](ctx)
            config = home / "bridge.toml"
            config.write_text(
                f"yobiru_cli = {json.dumps(str(cli))}\nyobiru_home = {json.dumps(str(home))}\n"
                f"allow_replies = true\n[projects.bridge]\npath = {json.dumps(str(root))}\npeers = ['{node}']\n",
                encoding="utf-8",
            )
            command = [sys.executable, "-m", "yobiru_bridge", "--config", str(config)]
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
            with AppServer(find_codex()) as app:
                pid = app.project_id(root)
                self.assertEqual(job["project_id"], pid)
                page = app.call("thread/list", {"projectId": pid, "limit": 100})
                self.assertIn(job["thread_id"], [t["id"] for t in page["data"] if t.get("projectId") == pid])
                self.assertEqual(app.recover(job["thread_id"], job["turn_id"]), ("completed", "BRIDGE-OK"))
