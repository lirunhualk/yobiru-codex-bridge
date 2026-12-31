import hashlib
import json
from dataclasses import replace
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import MagicMock, Mock, call, patch

from yobiru_bridge.__main__ import doctor, preview
from yobiru_bridge.codex import CodexError
from yobiru_bridge.config import (
    CloudEnvironment, NO_PROJECT, PENDING_PROJECT, Project, Settings, load, parse_task,
)
from yobiru_bridge.store import Journal, exclusive, recent
from yobiru_bridge.worker import Worker, decision, fingerprint
from yobiru_bridge.yobiru import Attachment, Request, Status, YobiruError


MID = "abcd1234"


class ConfigTests(unittest.TestCase):
    def test_discovery_and_classification_are_independent_opt_ins(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "bridge.toml"
            base = (f"yobiru_cli = {json.dumps(str(Path(tmp) / 'cli'))}\n"
                    f"yobiru_home = {json.dumps(tmp)}\nallow_all_local_projects = true\n")
            cfg.write_text(base)
            settings = load(cfg)
            self.assertTrue(settings.allow_all_local_projects)
            self.assertFalse(settings.codex_project_routing)
            self.assertFalse(settings.policy(NO_PROJECT).peers)
            self.assertFalse(settings.allow_cloud)
            cfg.write_text(base + "codex_project_routing = true\n")
            self.assertTrue(load(cfg).codex_project_routing)
            cfg.write_text(base + f"[projects.custom]\npath = {json.dumps(tmp)}\n")
            self.assertTrue(load(cfg).policy("custom").full_access("node:abcd"))
            for bad in (base.replace("true", "1"), base + 'codex_project_routing = "true"\n'):
                cfg.write_text(bad)
                with self.assertRaises(ValueError):
                    load(cfg)

    def test_natural_local_preserves_task_and_rejects_conflicts(self):
        text = "请在本机的 Sample-App 项目中开发新功能。不要使用云环境。\n请运行测试。"
        self.assertEqual(parse_task(text), ("sample-app", text))
        self.assertEqual(parse_task("项目：sample-app\n" + text), ("sample-app", text))
        for prefix in ("project: other\n", "cloud: other\n", "云环境：other\n"):
            self.assertEqual(parse_task(prefix + text), ("", ""))
        self.assertEqual(parse_task("cloud: demo\n请在 sample-app 仓库里开发。"),
                         ("cloud:demo", "请在 sample-app 仓库里开发。"))
        for invalid in ("请在 ../office 项目中测试。", "请在 office 和 other 项目中开发。",
                        "项目：office\nproject: other\nrun",
                        "请在 office 项目中开发，另外请在 other 项目中开发。"):
            self.assertEqual(parse_task(invalid), ("", ""))
        self.assertEqual(parse_task("请在 office 项目中进行以下工作：\n1. 修复问题。")[0], "office")

    def test_project_header_cannot_inject_a_path_or_match_free_text(self):
        for header in ("YOBIRU-OFFICE-TASK:", "project: office\n", "项目：office\r\n"):
            self.assertEqual(parse_task(header + " 正文"), ("office", "正文"))
        self.assertEqual(parse_task("\ufeffproject: other\nhello"), ("other", "hello"))
        for text in ("office 项目", "please YOBIRU-OFFICE-TASK: run", "查天气\n项目：office",
                     "yobiru-codex-bridge 是什么？"):
            self.assertEqual(parse_task("  " + text + "\n"), (NO_PROJECT, text))
        for text in ("project: ../../etc\nrun", "项目：\nrun", "YOBIRU-../office-TASK: run",
                     "project: office other\nrun", "project: office/sub\nrun", "项目　：other\nrun"):
            self.assertEqual(parse_task(text), ("", ""))
        self.assertEqual(parse_task("YOBIRU-AGENT_EVAL-TASK: ok"), ("agent_eval", "ok"))

    def test_cloud_route_requires_an_opening_directive(self):
        for header in ("\ufeffCloud: DEMO-Tools\r\n", "云环境：demo-tools\n",
                       "请在名为 demo-tools 的 Codex 云环境中，", "请在 demo-tools 云环境里"):
            with self.subTest(header=header):
                self.assertEqual(parse_task(header + "开发导出功能。"),
                                 ("cloud:demo-tools", "开发导出功能。"))
        self.assertEqual(parse_task("cloud: demo"), ("cloud:demo", ""))
        for text in ("查一下 demo-tools 云环境的状态", "任务说明\ncloud: demo\n开发",
                     "上次的要求是请在 demo-tools 云环境中开发"):
            self.assertEqual(parse_task(text), (NO_PROJECT, text))

    def test_invalid_or_conflicting_cloud_routes_never_fall_back(self):
        for text in ("cloud: ../other\nrun", "云环境：\nrun", "cloud: --help\nrun",
                     "cloud: demo extra\nrun", "请在名为 ../other 的 Codex 云环境中，开发",
                     "cloud: demo\ncloud: demo\nrun", "云环境：demo\n请在 other 云环境里开发",
                     "cloud: demo\n项目：office\nrun", "project: office\ncloud: demo\nrun",
                     "YOBIRU-OFFICE-TASK: 云环境：demo\nrun", "请在 demo 云环境之外检查",
                     "请在 demo 云环境外开发", "请在" + "a" * 150 + "云环境中开发"):
            with self.subTest(text=text):
                self.assertEqual(parse_task(text), ("", ""))

    def test_toml_validation_and_disabled_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "bridge.toml"
            text = (f"yobiru_cli = {json.dumps(str(root / 'yobiru.py'))}\n"
                    f"[projects.office]\npath = {json.dumps(tmp)}\npeers = ['node:1234']\n")
            config.write_text(text)
            cfg = load(config)
            self.assertFalse(cfg.allow_replies)
            self.assertFalse(cfg.allow_all_local_projects)
            self.assertFalse(cfg.codex_project_routing)
            self.assertFalse(cfg.projects["office"].read_only_shell)
            self.assertEqual(cfg.projects["office"].full_access_peers, frozenset())
            self.assertEqual(cfg.policy(NO_PROJECT).full_access_peers, frozenset())
            self.assertEqual(cfg.grok_cloud, {})
            self.assertIsNone(cfg.policy("cloud:office"))
            self.assertEqual(cfg.timeout_seconds, 86400)
            config.write_text("timeout_seconds = 86400\n" + text)
            self.assertEqual(load(config).timeout_seconds, 86400)
            config.write_text("timeout_seconds = 600\n" + text)
            self.assertEqual(load(config).timeout_seconds, 600)
            for bad in ("allow_replies = 'false'\n" + text, "timeout_seconds = 0\n" + text,
                        "timeout_seconds = 86401\n" + text,
                        "agent = '-a'\n" + text, text + "read_only_shell = 1\n",
                        text.replace("node:1234", "*"), text + "unknown = true\n"):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    config.write_text(bad)
                    load(config)

    def test_full_access_requires_a_list_of_verified_peers_for_each_route(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "bridge.toml"
            base = (f"yobiru_cli = {json.dumps(str(Path(tmp) / 'yobiru.py'))}\n"
                    f"[projects.other]\npath = {json.dumps(tmp)}\npeers = ['node:2345']\n"
                    f"[projects.office]\npath = {json.dumps(tmp)}\npeers = ['node:1234']\n")
            config.write_text("no_project_full_access_peers = ['node:2345']\n" + base
                              + "full_access_peers = ['node:1234']\n")
            cfg = load(config)
            self.assertEqual(cfg.policy("office").full_access_peers, {"node:1234"})
            self.assertEqual(cfg.policy("other").full_access_peers, set())
            self.assertEqual(cfg.policy(NO_PROJECT).full_access_peers, {"node:2345"})
            for value in ("true", "'node:1234'", "['*']", "[1234]", "[[]]", "['node:1234', 'node:9999']"):
                for text in (f"no_project_full_access_peers = {value}\n" + base,
                             base + f"full_access_peers = {value}\n"):
                    with self.subTest(text=text), self.assertRaises(ValueError):
                        config.write_text(text)
                        load(config)
            config.write_text(base + "full_access_peers = ['node:2345']\n")
            with self.assertRaises(ValueError):
                load(config)

    def test_cloud_alias_binds_an_environment_id_and_verified_peers(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "bridge.toml"
            base = (f"yobiru_cli = {json.dumps(str(Path(tmp) / 'yobiru.py'))}\n"
                    f"[projects.demo]\npath = {json.dumps(tmp)}\n"
                    "peers = ['node:1234', 'node:2345']\n")
            cloud = "[grok_cloud.demo]\nenvironment_id = 'env_ID-42'\npeers = ['node:1234']\n"
            config.write_text(base + cloud)
            cfg = load(config)
            route = cfg.policy("cloud:demo")
            self.assertEqual(route.environment_id, "env_ID-42")
            self.assertEqual(route.peers, {"node:1234"})
            self.assertIsNone(cfg.policy("cloud:env_ID-42"))
            self.assertEqual(cfg.policy("demo").peers, {"node:1234", "node:2345"})
            self.assertFalse(cfg.policy(NO_PROJECT).full_access_peers)
            for bad in (cloud.replace(".demo", ".Demo"), cloud + "extra = true\n",
                        cloud.replace("'env_ID-42'", "42"), cloud.replace("env_ID-42", "--help"),
                        cloud.replace("env_ID-42", "env --other"), cloud.replace("env_ID-42", "../env"),
                        cloud.replace("['node:1234']", "[]"), cloud.replace("['node:1234']", "'node:1234'"),
                        cloud.replace("node:1234", "node:9999"), cloud.replace("node:1234", "*")):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    config.write_text(base + bad)
                    load(config)

    def test_cloud_names_are_optional_and_direct_ids_preserve_case(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "bridge.toml"
            base = f"yobiru_cli = {json.dumps(str(Path(tmp) / 'yobiru.py'))}\n"
            enabled = base + "allow_cloud = true\n"
            config.write_text(enabled)
            settings = load(config)
            self.assertFalse(settings.projects)
            self.assertFalse(settings.policy(NO_PROJECT).peers)
            for eid in ("asenvcfg_base", "00000000-0000-0000-0000-000000000001~asenvcfg_AaBb1234"):
                name, task = parse_task(f"云环境：{eid}\n开发")
                route = settings.policy(name)
                self.assertTrue(route.all_yobiru_agents)
                self.assertEqual(route.environment_id, eid)
                self.assertEqual(task, "开发")
                self.assertIsNone(replace(settings, allow_cloud=False).policy(name))
            index = "[cloud_environments]\n'default environment' = 'asenvcfg_base'\n"
            config.write_text(enabled + index)
            settings = load(config)
            name, _ = parse_task("请在名为 Default environment 的 Codex 云环境中，开发")
            self.assertEqual(settings.policy(name).environment_id, "asenvcfg_base")
            for bad in (base + "allow_cloud = 1\n", enabled + "cloud_environments = []\n",
                        enabled + index + "bad = '--help'\n", enabled + index + "bad = 1\n",
                        enabled + index + "asenvcfg_base = 'other'\n"):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    config.write_text(bad)
                    load(config)
        for bad in ("--help", "../asenvcfg_base", "broken~asenvcfg_demo", "asenvcfg_base --local"):
            self.assertEqual(parse_task(f"cloud: {bad}\nrun"), ("", ""))

    def test_single_worker_lock_releases_on_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            with exclusive(path):
                with self.assertRaises(RuntimeError), exclusive(path):
                    self.fail("second instance entered")
            with exclusive(path):
                pass


class WorkerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.settings = Settings(root / "cli", root, "codex", {
            "office": Project(root, frozenset({"node:1234"})),
            "other": Project(root, frozenset({"another.example.ts.net"})),
        }, root / "codex", True)
        self.settings.state_dir.mkdir()
        self.req = Request(MID, "node:1234", "demo.example.ts.net",
                           "YOBIRU-OFFICE-TASK: 中文任务", "batch")
        self.status = Status("received", time.time() + 500, False, False, self.req.peer)
        self.client = Mock()
        self.client.pending.return_value = [MID]
        self.client.read.side_effect = lambda mid: self.req
        self.client.status.side_effect = lambda mid: self.status
        self.client.respond.side_effect = self.respond
        self.server = MagicMock()
        self.app = self.server.return_value.__enter__.return_value
        self.app.project_id.return_value = "project-id"
        self.app.start.return_value = "thread-id"
        self.app.submit.return_value = "turn-id"
        self.app.wait.return_value = ("completed", "私有结果")
        self.responses = []
        self.restart()

    def restart(self):
        if hasattr(self, "journal"):
            self.journal.close()
        self.journal = Journal(self.settings.state_dir)
        self.addCleanup(self.journal.close)
        self.worker = Worker(self.settings, self.client, self.journal, self.server)

    def respond(self, mid, state, text, *, deadline=None):
        job = self.journal.get(mid)
        if state == "running":
            if job["project"].startswith("cloud:"):
                self.assertEqual(job["thread_id"], "cloud-thread")
                self.assertIsNone(job["turn_id"])
                self.assertTrue(0 < deadline - time.monotonic() <= 15)
            else:
                self.assertEqual(job["turn_id"], "turn-id")
        else:
            self.assertEqual((job["outcome"], job["result"]), (state, text))
        self.responses.append(state)
        self.status = replace(self.status, state=state, started=True, final_text=text)

    def discover(self, text):
        root = self.settings.yobiru_home / "sample-app"
        root.mkdir()
        self.app.projects.return_value = [
            dict(id="project-id", name="sample-app", roots=[dict(path=str(root))]),
        ]
        self.settings = replace(self.settings, projects={}, allow_all_local_projects=True,
                                codex_project_routing=True)
        self.req = replace(self.req, text=text, peer="node:abcd", from_agent="new-agent")
        self.status = replace(self.status, peer=self.req.peer)
        self.restart()
        return root

    def test_automatic_discovery_routes_directly_with_full_access_and_no_classifier(self):
        task = "请在本机的 sample-app 项目中开发新功能。不要使用云环境。\n第二行"
        path = self.discover(task)
        with patch("yobiru_bridge.__main__.AppServer", self.server), \
                patch("yobiru_bridge.__main__.show") as show:
            preview(self.settings, self.client)
            self.assertEqual(show.call_args.kwargs["project"], "sample-app")
            self.assertTrue(show.call_args.kwargs["full_access"])
            self.assertEqual(show.call_args.kwargs["action"], "dispatch")
        self.app.start.assert_not_called()
        self.worker.process(MID)
        self.restart()
        self.worker.process(MID)
        self.app.classify_project.assert_not_called()
        self.app.project_id.assert_called_once_with(path)
        self.app.start.assert_called_once_with(path, "project-id", False, full_access=True)
        self.app.submit.assert_called_once()
        self.assertEqual(self.app.submit.call_args.args[1], task)
        self.assertEqual(self.journal.get(MID)["project"], "sample-app")
        self.assertEqual(self.journal.get(MID)["project_id"], "project-id")
        self.assertEqual(self.responses, ["running", "completed"])

    def test_discovery_does_not_bypass_receiver_or_enable_other_routes(self):
        self.discover("项目：sample-app\nrun")
        self.status = replace(self.status, peer="node:9999")
        self.worker.process(MID)
        self.server.assert_not_called()
        self.status = replace(self.status, peer=self.req.peer)
        for text in ("今天的天气", "cloud: sample-app\nrun", "请在 ghost 项目中开发。",
                     "请在 sample-app 和 ghost 项目中开发。"):
            self.req = replace(self.req, text=text)
            self.worker.process(MID)
        self.app.classify_project.assert_not_called()
        self.app.start.assert_not_called()
        self.assertIsNone(self.journal.get(MID))

    def test_discovery_does_not_drop_configured_projectless_peers(self):
        self.worker.settings = replace(self.settings, allow_all_local_projects=True,
                                       codex_project_routing=True)
        self.app.projects.return_value = []
        self.req = replace(self.req, text="检查一段文本")
        self.worker.process(MID)
        self.app.start.assert_called_once_with(self.settings.no_project_dir, None, False, full_access=False)

    def test_expired_message_skips_discovery(self):
        self.discover("请在 sample-app 项目中运行测试")
        self.status = replace(self.status, overdue=True)
        self.worker.process(MID)
        self.server.assert_not_called()

    def test_discovery_refreshes_new_projects_and_rejects_ambiguous_names(self):
        path = self.discover("project: sample-app\nrun")
        projects = self.app.projects.return_value
        other = dict(id="second", name="sample-app", roots=[dict(path=str(path.parent))])
        self.app.projects.side_effect = [[], projects + [other], projects]
        self.worker.process(MID)
        self.worker.process(MID)
        self.app.start.assert_not_called()
        self.worker.process(MID)
        self.app.start.assert_called_once_with(path, "project-id", False, full_access=True)

    def test_local_directive_respects_configured_grants_even_if_no_project_is_unrestricted(self):
        self.worker.settings = replace(self.settings, no_project_full_access_peers={self.req.peer})
        for alias in ("other", "missing"):
            self.req = replace(self.req, text=f"请在 {alias} 项目里测试")
            self.worker.process(MID)
        self.server.assert_not_called()
        self.req = replace(self.req, text="请在 office 项目里测试")
        self.worker.process(MID)
        self.app.start.assert_called_once_with(self.settings.projects["office"].path,
                                               "project-id", False, full_access=False)

    def test_classification_preview_execution_and_recovery(self):
        text = "有个功能要开发，代码放在 Sample-App 里。\n其余内容仅给执行线程。"
        path = self.discover(text)
        with patch("yobiru_bridge.__main__.AppServer", self.server), \
                patch("yobiru_bridge.__main__.show") as show:
            preview(self.settings, self.client)
            self.assertEqual(show.call_args.kwargs["action"], "classify_project")
            self.assertEqual(show.call_args.kwargs["project"], PENDING_PROJECT)
            self.assertIsNone(show.call_args.kwargs["full_access"])
        self.app.classify_project.assert_not_called()
        self.app.classify_project.return_value = "sample-app"
        self.app.wait.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.worker.process(MID)
        self.assertEqual(self.journal.get(MID)["project"], "sample-app")
        self.restart()
        self.app.projects.side_effect = CodexError("unavailable")
        self.app.recover.return_value = ("completed", "ok")
        self.worker.process(MID)
        self.app.classify_project.assert_called_once()
        args = self.app.classify_project.call_args.args
        self.assertEqual(args[:3], (self.settings.no_project_dir, text.splitlines()[0], ("sample-app",)))
        self.assertTrue(0 < args[3] < 500)
        self.app.start.assert_called_once_with(path, "project-id", False, full_access=True)
        self.app.submit.assert_called_once()
        self.assertEqual(self.app.submit.call_args.args[1], text)
        self.app.recover.assert_called_once_with("thread-id", "turn-id")
        self.assertEqual(self.responses, ["running", "completed"])

    def test_classification_rechecks_before_fetch_and_reuses_prepared_selection(self):
        self.discover("帮忙开发功能，放到 sample-app。")
        self.app.classify_project.return_value = "sample-app"
        self.client.read.side_effect = [self.req, replace(self.req, text="changed")]
        self.worker.process(MID)
        self.app.start.assert_not_called()
        self.client.fetch.assert_not_called()
        self.assertEqual(self.journal.get(MID)["phase"], "preparing")
        self.restart()
        self.client.read.side_effect = lambda mid: self.req
        self.worker.process(MID)
        self.app.classify_project.assert_called_once()
        self.app.submit.assert_called_once()

    def test_classifier_never_grants_access_or_returns_unlisted_route(self):
        self.worker.settings = replace(self.settings, codex_project_routing=True)
        self.req = replace(self.req, text="修复 other 的导出。")
        self.worker.process(MID)
        self.server.assert_not_called()
        self.req = replace(self.req, text="修复 office 的导出。", attachments=(Attachment("x", 0, "0"*64),))
        self.app.classify_project.return_value = "other"
        self.worker.process(MID)
        self.assertEqual(self.responses, ["blocked"])
        self.client.fetch.assert_not_called()
        self.app.start.assert_not_called()
        self.app.submit.assert_not_called()

    def test_classifier_scope_excludes_paths_partial_names_and_later_mentions(self):
        settings = replace(self.settings, codex_project_routing=True)
        for text in ("office 是什么？", "检查 sub-office 的说明", "运行 office.py",
                     "开发说明见 https://example.invalid/office", "检查文件\n项目：office",
                     r"请检查 C:\tmp\office 下的文件"):
            with self.subTest(text=text):
                self.assertEqual(decision(settings, replace(self.req, text=text), self.status), "dispatch")
        self.assertEqual(decision(settings, replace(self.req, text="修复 office 的问题"), self.status),
                         "classify_project")

    def test_classifier_timeout_fails_closed_without_no_project_execution(self):
        self.discover("帮忙修复 sample-app 的导出。")
        self.app.classify_project.side_effect = TimeoutError()
        self.worker.process(MID)
        self.assertEqual(self.responses, ["blocked"])
        self.app.start.assert_not_called()
        self.app.submit.assert_not_called()

    def test_crash_during_selection_never_retries_or_starts_a_task(self):
        self.discover("麻烦修复 sample-app 的导出。")
        self.app.classify_project.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.worker.process(MID)
        self.assertEqual(self.journal.get(MID)["phase"], "classifying")
        self.restart()
        self.worker.process(MID)
        self.app.classify_project.assert_called_once()
        self.app.start.assert_not_called()
        self.assertEqual(self.responses, ["blocked"])

    def test_pre_upgrade_turn_keeps_its_original_projectless_route(self):
        self.req = replace(self.req, text="请在 other 项目中开发功能。")
        self.journal.claim(MID, fingerprint(self.req), NO_PROJECT)
        self.journal.save(MID, "running", thread_id="prior", turn_id="prior-turn")
        self.app.recover.return_value = ("completed", "ok")
        self.worker.process(MID)
        self.app.recover.assert_called_once_with("prior", "prior-turn")
        self.app.start.assert_not_called()
        self.assertEqual(self.responses, ["completed"])

    def configure_cloud(self):
        self.req = replace(self.req, from_agent="grok", text="请在名为 demo 的 Codex 云环境中，开发。")
        self.status = replace(self.status, from_agent="grok")
        self.settings.grok_cloud["demo"] = CloudEnvironment("saved-id", frozenset({self.req.peer}))

    def configure_open_cloud(self, text, sender="research", peer="node:abcd"):
        # A verified Yobiru peer need not have any local project grants.
        self.settings = replace(self.settings, allow_cloud=True, cloud_environments={"tools": "saved-tools"})
        self.req = replace(self.req, peer=peer, text=text, from_agent=sender)
        self.status = replace(self.status, peer=peer, from_agent=sender)
        self.restart()

    @patch("yobiru_bridge.worker.run_cloud")
    def test_open_cloud_accepts_verified_peers_and_runs_each_request_once(self, run):
        def execute(exe, env, task, timeout, started):
            self.assertTrue(0 < timeout <= 497)
            started("cloud-thread")
            return "completed", "云端结果"

        run.side_effect = execute
        env_id = "00000000-0000-0000-0000-000000000000~asenvcfg_0123456789abcdef0123456789abcdef"
        cases = (
            ("cloud: tools", "research", "node:abcd", "saved-tools"),
            ("云环境：tools", None, "new.example.ts.net", "saved-tools"),
            (f"cloud: {env_id}", "codex", "node:beef", env_id),
        )
        initial_status = self.status
        for index, (header, sender, peer, expected_id) in enumerate(cases):
            with self.subTest(header=header, sender=sender):
                mid = f"{MID}{index}"
                run.reset_mock()
                self.responses.clear()
                self.status = initial_status
                self.configure_open_cloud(header + "\n开发功能", sender, peer)
                self.req = replace(self.req, message_id=mid)
                self.assertEqual(decision(self.settings, self.req, self.status), "dispatch")
                self.worker.process(mid)
                self.restart()
                self.worker.process(mid)
                run.assert_called_once()
                self.assertEqual(run.call_args.args[:3], (self.settings.codex_exe, expected_id, "开发功能"))
                self.assertEqual(self.responses, ["running", "completed"])
                self.assertEqual(self.journal.get(mid)["phase"], "done")
        self.server.assert_not_called()

    @patch("yobiru_bridge.worker.run_cloud")
    def test_open_cloud_keeps_peer_verification_reply_policy_and_local_grants(self, run):
        self.configure_open_cloud("cloud: tools\nrun")
        status = self.status
        self.status = replace(status, peer="node:ffff")
        self.assertEqual(decision(self.settings, self.req, self.status), "unverified")
        self.worker.process(MID)
        self.status = status
        self.worker.settings = replace(self.settings, allow_replies=False)
        self.assertEqual(decision(self.worker.settings, self.req, self.status), "disabled")
        self.worker.process(MID)
        self.worker.settings = self.settings
        for text in ("project: office\nrun", "run locally"):
            self.req = replace(self.req, text=text)
            self.assertEqual(decision(self.settings, self.req, self.status), "untrusted")
            self.worker.process(MID)
        self.assertIsNone(self.journal.get(MID))
        self.client.respond.assert_not_called()
        self.client.ack.assert_not_called()
        self.server.assert_not_called()
        run.assert_not_called()

    @patch("yobiru_bridge.worker.run_cloud")
    def test_unknown_open_cloud_alias_blocks_without_local_fallback(self, run):
        self.configure_open_cloud("cloud: office\nrun", peer=self.req.peer)
        self.worker.process(MID)
        self.assertEqual(self.responses, ["blocked"])
        self.assertIn("ID", self.status.final_text)
        self.client.ack.assert_called_once_with(MID)
        self.server.assert_not_called()
        run.assert_not_called()

    @patch("yobiru_bridge.worker.run_cloud")
    def test_grok_cloud_waits_for_result_and_retries_only_delivery(self, run):
        self.configure_cloud()
        with patch("yobiru_bridge.__main__.show") as show:
            preview(self.settings, self.client)
            self.assertEqual(show.call_args.kwargs["project"], "cloud:demo")
            self.assertFalse(show.call_args.kwargs["full_access"])
        run.assert_not_called()

        def execute(exe, env, task, timeout, started):
            self.assertEqual((exe, env, task), (self.settings.codex_exe, "saved-id", "开发。"))
            self.assertTrue(0 < timeout <= 497)
            self.assertEqual(self.journal.get(MID)["phase"], "dispatching")
            self.assertFalse(self.responses)
            started("cloud-thread")
            self.assertEqual(self.responses, ["running"])
            return "completed", "云端结果"

        run.side_effect = execute
        self.client.ack.side_effect = [YobiruError("offline"), None]
        with self.assertRaises(YobiruError):
            self.worker.process(MID)
        self.restart()
        self.worker.process(MID)
        self.worker.process(MID)
        run.assert_called_once()
        self.server.assert_not_called()
        self.assertEqual(self.responses, ["running", "completed"])
        self.assertEqual(self.journal.get(MID)["phase"], "done")
        self.assertNotIn("云端结果", str(recent(self.settings.state_dir)))

    @patch("yobiru_bridge.worker.run_cloud")
    def test_cloud_requires_both_grok_labels_and_authorized_peer(self, run):
        self.configure_cloud()
        req, status = self.req, self.status
        for sender, ledger in ((None, None), ("other", "grok"), ("grok", None), ("grok", "other")):
            self.req = replace(req, from_agent=sender)
            self.status = replace(status, from_agent=ledger)
            self.assertEqual(decision(self.settings, self.req, self.status), "untrusted")
            self.worker.process(MID)
        self.req = replace(req, peer="another.example.ts.net", dns_name=req.peer)
        self.status = replace(status, peer=self.req.peer)
        self.worker.process(MID)
        self.status = status
        self.req = replace(req, text="cloud: unknown\nrun")
        self.worker.process(MID)
        self.req = req
        self.client.status.side_effect = [status, replace(status, from_agent="other")]
        self.worker.process(MID)
        self.client.status.side_effect = [status, replace(status, overdue=True)]
        self.worker.process(MID)
        self.client.status.side_effect = lambda mid: status
        self.client.read.side_effect = [req, replace(req, text="cloud: demo\nchanged")]
        self.worker.process(MID)
        self.client.respond.assert_not_called()
        run.assert_not_called()
        self.server.assert_not_called()

    @patch("yobiru_bridge.worker.run_cloud")
    def test_cloud_attachments_blocked_before_fetch(self, run):
        self.configure_cloud()
        self.req = replace(self.req, attachments=(Attachment("file", 0, "0" * 64),))
        self.worker.process(MID)
        self.assertEqual(self.responses, ["blocked"])
        self.client.fetch.assert_not_called()
        self.server.assert_not_called()
        run.assert_not_called()

    @patch("yobiru_bridge.worker.run_cloud")
    def test_cloud_crash_after_start_never_resubmits_or_resumes_locally(self, run):
        self.configure_cloud()

        def crash(exe, env, task, timeout, started):
            started("cloud-thread")
            raise KeyboardInterrupt()

        run.side_effect = crash
        with self.assertRaises(KeyboardInterrupt):
            self.worker.process(MID)
        self.restart()
        self.worker.process(MID)
        self.assertEqual(self.journal.get(MID)["phase"], "uncertain")
        self.assertEqual(self.responses, ["running"])
        self.client.ack.assert_not_called()
        self.server.assert_not_called()
        run.assert_called_once()

    def test_commit_order_dedup_and_no_body_in_logs_or_status(self):
        with self.assertLogs(level="INFO") as captured:
            self.assertEqual(self.worker.scan(), 0)
            self.restart()
            self.worker.scan()
        self.assertEqual(self.responses, ["running", "completed"])
        self.app.submit.assert_called_once()
        self.assertEqual(self.app.submit.call_args.args[:2], ("thread-id", "中文任务"))
        self.app.call.assert_called_once_with("thread/name/set", {
            "threadId": "thread-id", "name": f"Yobiru · office · {MID}",
        }, timeout=5)
        self.client.ack.assert_called_once_with(MID)
        job = self.journal.get(MID)
        self.assertEqual(job["phase"], "done")
        self.assertIsNone(job["result"])
        for private in ("私有结果", "中文任务"):
            self.assertNotIn(private, str(recent(self.settings.state_dir)) + str(captured.output))

    def test_skip_unauthorized_unknown_expired_running_or_terminal(self):
        original = replace(self.req, attachments=(Attachment("unknown", 1, "0" * 64),))
        for changes in (dict(text="YOBIRU-OTHER-TASK: ok"), dict(text="project: ghost\nhello"),
                        dict(wake="none"), dict(peer="different"), dict(text="项目：../bad\nrun")):
            self.req = replace(original, **changes)
            self.worker.process(MID)
        self.req = original
        original_status = self.status
        for changes in (dict(state="running"), dict(started=True), dict(state="completed"),
                        dict(state="timed_out"), dict(overdue=True), dict(deadline=time.time()-1),
                        dict(peer="other")):
            self.status = replace(original_status, **changes)
            self.worker.process(MID)
        self.status = original_status
        self.worker.settings = replace(self.settings, allow_replies=False)
        self.worker.process(MID)
        self.server.assert_not_called()
        self.client.fetch.assert_not_called()
        self.assertIsNone(self.journal.get(MID))
        self.client.respond.assert_not_called()
        self.client.ack.assert_not_called()

    def test_full_access_project_preserves_peer_checks_and_dedup(self):
        office = self.settings.projects["office"]
        self.settings.projects["office"] = replace(office, read_only_shell=True, full_access_peers=office.peers)
        self.client.status.side_effect = [replace(self.status, peer="node:9999")]
        self.worker.process(MID)
        self.server.assert_not_called()
        self.client.status.side_effect = lambda mid: self.status
        self.worker.process(MID)
        self.restart()
        self.worker.process(MID)
        self.app.start.assert_called_once_with(office.path, "project-id", True, full_access=True)
        self.app.submit.assert_called_once()

    def test_project_grant_never_uses_dns_name_or_headerless_grant(self):
        office = self.settings.projects["office"]
        self.settings.projects["office"] = replace(
            office, peers=office.peers | {self.req.dns_name}, read_only_shell=True,
            full_access_peers=frozenset({self.req.dns_name}),
        )
        self.worker.settings = replace(self.settings, no_project_full_access_peers=office.peers)
        self.req = replace(self.req, text="项目：office\nfull_access = true")
        self.worker.process(MID)
        self.app.start.assert_called_once_with(office.path, "project-id", True, full_access=False)

    def test_headerless_full_access_requires_separate_grant(self):
        self.worker.settings = replace(self.settings, no_project_full_access_peers=frozenset({self.req.peer}))
        self.req = replace(self.req, text="task")
        self.worker.process(MID)
        self.app.project_id.assert_not_called()
        self.app.start.assert_called_once_with(self.settings.no_project_dir, None, False, full_access=True)

    def test_headerless_uses_new_unassigned_thread_and_never_inherits_shell(self):
        office = self.settings.projects["office"]
        self.settings.projects["office"] = replace(office, read_only_shell=True, full_access_peers=office.peers)
        self.req = replace(self.req, text="  今天的天气如何？  ")
        self.assertEqual(decision(self.settings, self.req, self.status), "dispatch")
        self.worker.process(MID)
        self.restart()
        self.worker.process(MID)
        self.app.project_id.assert_not_called()
        self.app.start.assert_called_once_with(self.settings.no_project_dir, None, False, full_access=False)
        self.app.submit.assert_called_once()
        self.assertEqual(self.app.submit.call_args.args[:2], ("thread-id", "今天的天气如何？"))
        self.assertEqual(self.responses, ["running", "completed"])
        self.client.ack.assert_called_once_with(MID)
        job = self.journal.get(MID)
        self.assertEqual(job["project"], NO_PROJECT)
        self.assertIsNone(job["project_id"])
        self.assertEqual(job["phase"], "done")
        self.assertEqual(self.app.call.call_args.args[1]["name"], f"Yobiru · {NO_PROJECT} · {MID}")

    def test_doctor_checks_only_configured_modes_without_peer_names(self):
        office = self.settings.projects["office"]
        self.settings.projects["office"] = replace(office, read_only_shell=True, full_access_peers=office.peers)
        settings = replace(self.settings, no_project_full_access_peers=office.peers)
        with patch("yobiru_bridge.__main__.AppServer", self.server), patch("yobiru_bridge.__main__.show") as show:
            doctor(settings, self.client)
        self.assertEqual(self.app.start.call_args_list, [
            call(settings.no_project_dir, None, False, full_access=False, ephemeral=True),
            call(settings.no_project_dir, None, False, full_access=True, ephemeral=True),
            call(office.path, "project-id", True, full_access=True, ephemeral=True),
            call(settings.projects["other"].path, "project-id", False, full_access=False, ephemeral=True),
        ])
        self.app.submit.assert_not_called()
        self.assertNotIn(self.req.peer, str(show.call_args_list))
        self.assertTrue(show.call_args_list[2].kwargs["full_access"])
        self.assertFalse(show.call_args_list[2].kwargs["read_only_shell"])

    def test_preview_shows_matching_route_grant_without_dispatch(self):
        office = self.settings.projects["office"]
        self.settings.projects["office"] = replace(office, full_access_peers=office.peers)
        with patch("yobiru_bridge.__main__.show") as show:
            preview(self.settings, self.client)
            self.assertTrue(show.call_args.kwargs["full_access"])
            self.req = replace(self.req, text="hello")
            preview(self.settings, self.client)
            self.assertFalse(show.call_args.kwargs["full_access"])
        self.client.respond.assert_not_called()

    def test_untrusted_headerless_or_invalid_explicit_route_never_runs(self):
        for text, peer, action in (
            ("hello", "node:9999", "untrusted"),
            ("project: other\nrun", self.req.peer, "untrusted"),
            ("project: unknown\nrun", self.req.peer, "unknown_project"),
            ("YOBIRU--TASK: run", self.req.peer, "unknown_project"),
            ("项目：无项目\nrun", self.req.peer, "unknown_project"),
        ):
            with self.subTest(text=text):
                self.req = replace(self.req, peer=peer, text=text)
                self.status = replace(self.status, peer=peer)
                self.assertEqual(decision(self.settings, self.req, self.status), action)
                self.worker.process(MID)
        self.server.assert_not_called()
        self.client.respond.assert_not_called()
        self.assertIsNone(self.journal.get(MID))

    def test_projectless_recovery_reuses_exact_turn(self):
        self.req = replace(self.req, text="simple task")
        self.app.wait.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.worker.process(MID)
        self.restart()
        self.app.recover.return_value = ("completed", "recovered")
        self.worker.process(MID)
        self.app.recover.assert_called_once_with("thread-id", "turn-id")
        self.app.start.assert_called_once()
        self.app.submit.assert_called_once()
        self.assertEqual(self.responses, ["running", "completed"])

    def test_blank_task_without_project_blocked_before_model(self):
        self.req = replace(self.req, text=" \r\n ")
        self.worker.process(MID)
        self.server.assert_not_called()
        self.assertEqual(self.responses, ["blocked"])
        self.client.ack.assert_called_once()

    def test_attachments_verified_once_and_no_shell_or_sensitive_logs(self):
        paths = []
        items = []
        for name, data in (("说明.md", "私有内容".encode()), ("票据.pdf", b"binary"),
                           ("large.txt", b"x" * 65536), ("other.txt", b"\xff")):
            path = self.settings.yobiru_home / name
            path.write_bytes(data)
            paths.append(path)
            items.append(Attachment(name, len(data), hashlib.sha256(data).hexdigest()))
        self.req = replace(self.req, text="检查文件", attachments=tuple(items))
        self.client.fetch.return_value = tuple(paths)
        self.assertEqual(decision(self.settings, self.req, self.status), "dispatch")
        with self.assertLogs(level="INFO") as captured:
            self.worker.process(MID)
            self.restart()
            self.worker.process(MID)
        self.client.fetch.assert_called_once_with(self.req)
        self.app.start.assert_called_once_with(self.settings.no_project_dir, None, False, full_access=False)
        self.app.submit.assert_called_once()
        submitted = self.app.submit.call_args.args[1]
        self.assertTrue(submitted.startswith("检查文件\n"))
        files = json.loads(submitted.splitlines()[-1])
        self.assertEqual([f["path"] for f in files], list(map(str, paths)))
        self.assertEqual(files[0]["text"], "私有内容")
        self.assertTrue(all("text" not in f for f in files[1:]))
        for private in ("私有内容", "说明.md", "票据.pdf"):
            self.assertNotIn(private, str(captured.output) + str(recent(self.settings.state_dir)))
        self.assertEqual(self.responses, ["running", "completed"])
        self.client.ack.assert_called_once()

    def test_attachment_failure_blocked_before_model(self):
        self.req = replace(self.req, attachments=(Attachment("private", 1, "0" * 64),))
        self.client.fetch.side_effect = YobiruError("private")
        self.worker.process(MID)
        self.server.assert_not_called()
        self.assertEqual(self.responses, ["blocked"])
        self.assertNotIn("private", self.status.final_text)
        self.client.ack.assert_called_once()

    def test_changed_attachment_prevents_submission_and_reuse(self):
        old = hashlib.sha256(json.dumps([self.req.peer, self.req.text, False]).encode()).hexdigest()
        self.assertEqual(fingerprint(self.req), old)
        path = self.settings.yobiru_home / "a.pdf"
        item = Attachment(path.name, 1, "a" * 64)
        self.req = replace(self.req, attachments=(item,))
        changed = replace(self.req, attachments=(item._replace(sha256="b" * 64),))
        self.client.fetch.return_value = (path,)
        self.client.read.side_effect = [self.req, changed, changed]
        self.worker.process(MID)
        self.restart()
        self.worker.process(MID)
        self.app.submit.assert_not_called()
        self.client.respond.assert_not_called()
        self.client.fetch.assert_called_once()

    def test_request_deadline_still_caps_wait_below_timeout_seconds(self):
        self.worker.settings = replace(self.settings, timeout_seconds=86400)
        deadline = time.time() + 90
        self.status = replace(self.status, deadline=deadline)
        before = time.time()
        self.worker.process(MID)
        waited = self.app.wait.call_args.args[2]
        remaining = deadline - 3 - before
        self.assertLess(waited, 86400)
        self.assertGreater(waited, remaining - 2)
        self.assertLessEqual(waited, remaining + 1)

    def test_preflight_failure_and_deadline_recheck(self):
        self.client.status.side_effect = [self.status, replace(self.status, overdue=True)]
        self.worker.process(MID)
        self.app.submit.assert_not_called()
        self.client.respond.assert_not_called()
        self.client.status.side_effect = lambda mid: self.status
        self.app.project_id.side_effect = CodexError()
        self.worker.process(MID)
        self.assertEqual(self.responses, ["blocked"])
        self.app.submit.assert_not_called()

    def test_uncertain_submit_never_retried(self):
        self.app.submit.side_effect = TimeoutError()
        self.worker.process(MID)
        self.restart()
        self.worker.process(MID)
        self.assertEqual(self.journal.get(MID)["phase"], "uncertain")
        self.app.submit.assert_called_once()
        self.client.respond.assert_not_called()
        self.client.ack.assert_not_called()

    def test_crash_after_submit_recovers_exact_turn(self):
        self.app.wait.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.worker.process(MID)
        self.restart()
        self.app.recover.side_effect = [None, ("completed", "recovered")]
        self.worker.process(MID)
        self.client.ack.assert_not_called()
        self.worker.process(MID)
        self.app.recover.assert_called_with("thread-id", "turn-id")
        self.app.submit.assert_called_once()
        self.assertEqual(self.responses, ["running", "completed"])
        self.client.ack.assert_called_once()

    def test_failed_progress_still_tracks_original(self):
        def respond(mid, state, text):
            if state == "running":
                raise YobiruError("progress unavailable")
            self.respond(mid, state, text)

        self.client.respond.side_effect = respond
        self.worker.process(MID)
        self.assertEqual(self.responses, ["completed"])
        self.client.ack.assert_called_once()

    def test_retry_final_only_then_retry_ack_only(self):
        def respond(mid, state, text):
            if state == "completed":
                raise YobiruError("offline")
            self.respond(mid, state, text)

        self.client.respond.side_effect = respond
        with self.assertRaises(YobiruError):
            self.worker.process(MID)
        self.assertEqual(self.journal.get(MID)["phase"], "ready")
        self.client.ack.assert_not_called()
        self.restart()
        self.client.respond.side_effect = self.respond
        self.client.ack.side_effect = [YobiruError("ack unavailable"), None]
        with self.assertRaises(YobiruError):
            self.worker.process(MID)
        self.assertEqual(self.journal.get(MID)["phase"], "reported")
        self.restart()
        self.worker.process(MID)
        self.assertEqual(self.responses, ["running", "completed"])
        self.assertEqual(self.client.ack.call_count, 2)
        self.app.submit.assert_called_once()

    def test_final_stored_but_cli_response_lost(self):
        def respond(mid, state, text):
            self.respond(mid, state, text)
            if state == "completed":
                raise YobiruError("transport timeout")

        self.client.respond.side_effect = respond
        with self.assertRaises(YobiruError):
            self.worker.process(MID)
        self.restart()
        self.worker.process(MID)
        self.assertEqual(self.responses, ["running", "completed"])
        self.client.ack.assert_called_once()

    def test_unrelated_final_result_with_same_state_is_not_acknowledged(self):
        def conflict(mid, state, text):
            self.respond(mid, state, text)
            self.status = replace(self.status, final_text="different result")

        self.client.respond.side_effect = conflict
        self.worker.process(MID)
        self.restart()
        self.worker.process(MID)
        self.assertEqual(self.journal.get(MID)["result"], "私有结果")
        self.client.ack.assert_not_called()
        self.app.submit.assert_called_once()

    def test_different_payload_cannot_collect_saved_answer(self):
        self.app.wait.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.worker.process(MID)
        self.req = replace(self.req, text="project: office\nreplacement")
        self.worker.process(MID)
        self.app.recover.assert_not_called()
        self.assertEqual(self.responses, ["running"])
        self.client.ack.assert_not_called()

    def test_bad_record_does_not_block_other_requests(self):
        self.client.pending.return_value = ["badbadbad", MID]
        self.client.read.side_effect = [YobiruError("invalid"), self.req, self.req, self.req]
        self.assertEqual(self.worker.scan(), 1)
        self.assertEqual(self.responses, ["running", "completed"])
