import unittest

from yobiru_bridge.directives import local_directive


class DirectiveTests(unittest.TestCase):
    def test_opening_project_directives(self):
        for text in (
            "请在本机的 Sample-App 项目中做开发。",
            "请在本地 sample-app 项目中开发功能，不要使用云环境。",
            "请在sample-app项目里修复缺陷，并在 sample-app 项目中运行测试。",
            "请在名为 “sample-app” 的项目内，检查日志。",
            "在本地的 `sample-app` 仓库中，添加用例。",
            "请到本机上的「sample-app」项目，修改配置。",
            "请在项目 sample-app 中实现导出。",
            "在 sample-app 项目开发一个和 other 项目兼容的功能。",
            "麻烦你在 sample-app 项目中\r\n帮我把页面改成蓝色。",
            "In the local SAMPLE-App project, add tests.",
            "Please work in the `sample-app` repository and fix the bug.",
            "Use the sample-app repo to run the tests.",
        ):
            with self.subTest(text=text):
                self.assertEqual(local_directive(text), "sample-app")
        self.assertEqual(local_directive("请在 Unit_42 项目里开发接口"), "unit_42")

    def test_ordinary_mentions_are_not_directives(self):
        for text in (
            "sample-app 项目",
            "请介绍 sample-app 项目。",
            "在 sample-app 项目中",
            "在 sample-app 项目中有一个示例。",
            "在 sample-app 项目中开发者如何使用 API？",
            "任务说明\n请在 sample-app 项目中开发。",
            "不要在 sample-app 项目中开发。",
            "请在 sample-app 项目之外开发。",
            "请在 sample-app 云环境中开发项目。",
            "In the sample-app project, there are two modules.",
            "Do not work in the sample-app project.",
        ):
            with self.subTest(text=text):
                self.assertIsNone(local_directive(text))

    def test_malformed_targets_and_conflicting_requests_fail_closed(self):
        for text in (
            "请在 ../sample-app 项目中开发。",
            r"请在 C:\dev\sample-app 项目里测试。",
            "请在 Kit 项目里开发。",
            "请在 " + "a" * 64 + " 项目中开发。",
            "请在 `sample-app 项目中开发。",
            "请在 a 和 b 项目中开发。",
            "请在 a 项目和 b 项目中开发。",
            "请在 a 项目中开发并在 b 项目中测试。",
            "请在 a 项目中开发，云环境：b",
            "请在 a 项目中开发。请在 b 云环境中测试。",
            "请在 a 项目中\nproject: b\n更新配置。",
            "In the a and b projects, add tests.",
            "In the a project and the b repository, add tests.",
            "In the a project, add tests and in the b repo, check lint.",
        ):
            with self.subTest(text=text):
                self.assertEqual(local_directive(text), "")
