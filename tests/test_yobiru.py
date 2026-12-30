"""Contract tests plus optional offline integration with an installed release."""

import hashlib
import json
import os
import runpy
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from yobiru_bridge.yobiru import Attachment, Request, Status, Yobiru, YobiruError


MID = "0123456789abcdef"
NODE = "worker.example.ts.net"
SECRET_TEXT = "private message content"


class AdapterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        self.client = Yobiru(home / "yobiru.py", home, "codex")
        (home / "inbox").mkdir()
        (home / "inbox" / (MID + ".json")).touch()

    def test_priority_and_filters(self):
        row = dict(id=MID, kind="request", wake="batch", agent="codex", agent_known=True,
                   acked=False, tracked_request=True)
        rows = [row, dict(row, id="00000001"), dict(row, id="00000002", wake="now")]
        for change in (dict(acked=True), dict(tracked_request=False), dict(agent="else"),
                       dict(agent_known=False), dict(wake="none"), dict(kind="notice"),
                       dict(id="../escape")):
            rows.append(dict(row, **change))
        with patch.object(self.client, "_config"), patch.object(self.client, "_json", return_value=rows):
            self.assertEqual(self.client.pending(), ["00000002", MID, "00000001"])

    def test_invalid_id_never_reaches_cli(self):
        with patch.object(self.client, "_run") as run:
            for mid in ("123", "../escape", MID + "\n", "", MID * 5):
                with self.assertRaises(YobiruError):
                    self.client.status(mid)
            run.assert_not_called()

    def test_status_uses_computed_timeout_and_utc(self):
        row = dict(id=MID, direction="incoming", state="timed_out", last_state="received",
                   peer=NODE, start_confirmed=False, overdue=True, deadline="2020-01-01T00:00:00Z")
        with patch.object(self.client, "_json", return_value=row):
            self.assertEqual(self.client.status(MID), Status("timed_out", 1577836800, True, False, NODE))
            row["direction"] = "outgoing"
            with self.assertRaises(YobiruError):
                self.client.status(MID)

    def test_status_preserves_optional_sender_agent(self):
        row = dict(id=MID, direction="incoming", state="received", peer=NODE,
                   start_confirmed=False, overdue=False, deadline="2026-01-01T00:00:00Z")
        with patch.object(self.client, "_json", return_value=row):
            self.assertIsNone(self.client.status(MID).from_agent)
            for agent in (None, "grok", "other"):
                row["from_agent"] = agent
                self.assertEqual(self.client.status(MID).from_agent, agent)
            for invalid in (False, 0, ["grok"], {}):
                row["from_agent"] = invalid
                with self.subTest(invalid=invalid), self.assertRaises(YobiruError):
                    self.client.status(MID)

    def test_response_transport_and_error_privacy(self):
        request = Request(MID, NODE, NODE, SECRET_TEXT, "now", ())
        self.assertNotIn(SECRET_TEXT, repr(request))
        status = Status("running", 1, False, True, NODE)
        with (
            patch.object(self.client, "read", return_value=request),
            patch.object(self.client, "status", return_value=status),
            patch("subprocess.run", side_effect=subprocess.TimeoutExpired(SECRET_TEXT, 30)) as run,
            self.assertRaises(YobiruError) as fail,
        ):
            self.client.respond(MID, "failed", SECRET_TEXT)
        self.assertNotIn(SECRET_TEXT, str(fail.exception))
        self.assertNotIn(SECRET_TEXT, str(run.call_args.args[0]))
        self.assertEqual(run.call_args.kwargs["input"], SECRET_TEXT.encode("utf-8"))

    def test_no_ack_before_durable_final(self):
        for state in ("running", "received", "timed_out"):
            with (
                patch.object(self.client, "_config"),
                patch.object(self.client, "status", return_value=Status(state, 0, False, False)),
            ):
                with self.assertRaises(YobiruError):
                    self.client.ack(MID)

    def test_progress_io_uses_remaining_budget(self):
        with patch("yobiru_bridge.yobiru.time.monotonic", return_value=10), \
                patch("subprocess.run", side_effect=subprocess.TimeoutExpired("test", 1)) as run:
            with self.assertRaises(YobiruError):
                self.client.status(MID, deadline=10)
            run.assert_not_called()
            with self.assertRaises(YobiruError):
                self.client.status(MID, deadline=11)
            self.assertEqual(run.call_args.kwargs["timeout"], 1)

    def test_verified_receipt_and_attachments(self):
        self.client._policy = {
            "validate_env": lambda env: None,
            "sender_matches": lambda env, peer: True,
            "access_decision": lambda cfg, peer: (True, "allowed"),
            "safe_name": lambda name: name,
        }
        item = Attachment("任务说明.md", 0, hashlib.sha256(b"").hexdigest())
        upload = dict(item._asdict(), token="a" * 32, mime="text/markdown")
        env = {"id": MID, "request": {"transport": "pull", "uploads": [upload]},
               "from": NODE, "text": SECRET_TEXT}
        receipt = dict(agent="codex", agent_status="known", wake={"effective": "batch"},
                       peer={"node": NODE, "dns_name": NODE})
        rec = dict(envelope=env, received=receipt)
        with patch.object(self.client, "_config"), patch.object(self.client, "_json", return_value=rec):
            request = self.client.read(MID)
            self.assertEqual(request.attachments, (item,))
            self.assertNotIn(item.name, repr(request))
            self.assertIsNone(request.from_agent)
            env["from_agent"] = "grok"
            self.assertEqual(self.client.read(MID).from_agent, "grok")
            for invalid in (None, False, 0, ["grok"], {}):
                env["from_agent"] = invalid
                with self.subTest(invalid=invalid):
                    self.assertIsNone(self.client.read(MID))
            del env["from_agent"]
            for change in (dict(agent_status="unknown"), dict(agent="other"),
                           dict(peer={"node": "other.example.ts.net"}), dict(wake={"effective": "none"})):
                rec["received"] = dict(receipt, **change)
                self.assertIsNone(self.client.read(MID))
            rec.update(received=receipt, acked_at="2026-01-01T00:00:00Z")
            self.assertIsNone(self.client.read(MID))

    def test_unsafe_or_colliding_targets_never_reach_fetch(self):
        for names in (("../escape",), ("a", "a"), ("a", "a.part")):
            items = tuple(Attachment(name, 0, "0" * 64) for name in names)
            request = Request(MID, NODE, NODE, SECRET_TEXT, "now", items)
            with (self.subTest(names=names), patch.object(self.client, "read", return_value=request),
                  patch.object(self.client, "_run") as run):
                with self.assertRaises(YobiruError):
                    self.client.fetch(request)
                run.assert_not_called()


@unittest.skipUnless(os.getenv("YOBIRU_TEST_CLI"), "set YOBIRU_TEST_CLI for the offline integration")
class InstalledYobiruTests(unittest.TestCase):
    """Exercise both transports in a private disposable home, without serve or network calls."""

    def test_fetch_push_cache_and_pull_uploads(self):
        cli = Path(os.environ["YOBIRU_TEST_CLI"]).resolve()
        core = runpy.run_path(str(cli.with_name("tailmsg.py")))
        files = {"说明 文件.md": "说明".encode(), "data.bin": b"\x00\xff"}
        items = tuple(Attachment(name, len(data), hashlib.sha256(data).hexdigest())
                      for name, data in files.items())
        for pull in (False, True):
            with self.subTest(pull=pull), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp).resolve()
                (home / "config.json").write_text('{"agents":{"codex":{}}}', encoding="utf-8")
                ctx = core["Ctx"](home)
                client = Yobiru(cli, home, "codex")
                stamp = core["iso"](core["now_utc"]())
                node = core["stable_peer_id"]("node1") if pull else NODE
                peer = dict(node=node, stable_id="node1", dns_name=NODE)
                env = {"v": 1, "id": MID, "from": node, "to": "local.example.ts.net",
                       "ts": stamp, "kind": "request", "agent": "codex", "wake": "batch",
                       "text": "检查附件", "request": dict(timeout_seconds=600, reply_port=7766)}
                folder = home / "inbox" / MID / "files"
                if pull:
                    uploads = [dict(item._asdict(), token=f"{i:032x}", mime="application/octet-stream")
                               for i, item in enumerate(items)]
                    env["request"].update(transport="pull", uploads=uploads)
                    core["prepare_pull_request"](ctx, env, peer)
                    stage = home / "requests" / "uploads" / MID
                    stage.mkdir(parents=True, exist_ok=True)
                    for upload in uploads:
                        (stage / upload["token"]).write_bytes(files[upload["name"]])
                    core["materialize_pull_uploads"](ctx, env, peer)
                else:
                    # Match tailmsg's verified cache paths so no network lookup is needed.
                    env["fetch"] = [dict(item._asdict(), url=f"http://{NODE}/{item.name}")
                                    for item in items]
                    del env["fetch"][1]["name"]  # Fallback to the URL basename.
                    folder.mkdir(parents=True)
                    for name, content in files.items():
                        (folder / name).write_bytes(content)
                received = dict(at=stamp, peer=peer, agent="codex", agent_status="known",
                                wake=dict(requested="batch", effective="batch"))
                core["accept_request"](ctx, dict(envelope=env, received=received))
                core["recover_request_inbox"](ctx)
                (folder / "unlisted.txt").touch()
                request = client.read(MID)
                self.assertEqual(request.attachments, items)
                paths = client.fetch(request)
                self.assertEqual(paths, tuple(folder / name for name in files))
                if pull:
                    paths[1].write_bytes(b"XX")  # Same size, different digest.
                    with self.assertRaises(YobiruError):
                        client.fetch(request)
                    paths[1].unlink()
                    with self.assertRaises(YobiruError):
                        client.fetch(request)

    def test_push_and_pull(self):
        cli = Path(os.environ["YOBIRU_TEST_CLI"]).resolve()
        core = runpy.run_path(str(cli.with_name("tailmsg.py")))
        for pull in (False, True):
            with self.subTest(pull=pull), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                config = home / "config.json"
                config.write_text('{"agents": {"codex": {}}}', encoding="utf-8")
                ctx = core["Ctx"](home)
                client = Yobiru(cli, home, "codex")
                client.check()
                stamp = core["iso"](core["now_utc"]())
                node = core["stable_peer_id"]("node1") if pull else NODE
                peer = dict(node=node, stable_id="node1", dns_name=NODE)
                request = dict(timeout_seconds=600, reply_port=7766)
                if pull:
                    request.update(transport="pull", uploads=[])
                env = {"v": 1, "id": MID, "from": node, "to": "local.example.ts.net",
                       "ts": stamp, "kind": "request", "agent": "codex", "wake": "batch",
                       "from_agent": "grok", "text": "中文测试", "request": request}
                received = dict(at=stamp, peer=peer, agent="codex", agent_status="known",
                                wake=dict(requested="batch", effective="batch"))
                self.assertTrue(core["accept_request"](ctx, dict(envelope=env, received=received)))
                core["recover_request_inbox"](ctx)
                self.assertEqual(client.pending(), [MID])
                self.assertEqual(client.read(MID), Request(MID, node, NODE, "中文测试", "batch",
                                                           from_agent="grok"))
                status = client.status(MID)
                self.assertEqual(status.state, "received")
                self.assertEqual(status.from_agent, "grok")
                # A later deny rule must also block a previously accepted sender.
                initial = config.read_text(encoding="utf-8")
                config.write_text(json.dumps({"agents": {"codex": {}}, "deny": [NODE]}), encoding="utf-8")
                self.assertIsNone(client.read(MID))
                config.write_text(initial, encoding="utf-8")
                progress = client.respond(MID, "running", "开始")
                self.assertIs(progress["stored" if pull else "queued"], True)
                self.assertTrue(client.status(MID).started)
                # No Windows argv length limit, option parsing or shell interpolation.
                body = "--state failed\n" + "完成" * 17000
                final = client.respond(MID, "completed", body)
                self.assertEqual(client.status(MID).final_text, body)
                saved = core["request_snapshot"](home, MID)
                self.assertEqual(saved["response"]["text"], body)
                self.assertEqual(saved["final_response_id"], final["response_id"])
                client.ack(MID)
                self.assertEqual(client.pending(), [])
                self.assertIsNone(client.read(MID))
