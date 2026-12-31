from pathlib import Path
import tempfile
import unittest

from yobiru_bridge.catalog import local_projects
from yobiru_bridge.config import Project


def entry(identifier, name, *paths):
    return {"id": identifier, "name": name, "roots": [{"path": str(p)} for p in paths]}


class CatalogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.api = self.base / "Demo-API"
        self.ui = self.base / "demo_ui"
        self.api.mkdir()
        self.ui.mkdir()

    def test_single_root_aliases_and_existing_policy(self):
        policy = Project(self.api, frozenset({"example.invalid"}), read_only_shell=True)
        projects = iter([entry("app", "WebService", self.api, self.api)])
        aliases = local_projects(projects, {"custom": policy})
        self.assertEqual(aliases, {"webservice": Project(self.api, frozenset()),
                                   "demo-api": Project(self.api, frozenset()), "custom": policy})
        self.assertIs(aliases["custom"], policy)

    def test_multi_root_display_name_needs_match_or_explicit_binding(self):
        project = entry("app", "Suite", self.api, self.ui)
        aliases = local_projects([project], {})
        self.assertEqual({k: v.path for k, v in aliases.items()},
                         {"demo-api": self.api, "demo_ui": self.ui})
        policy = Project(self.ui, frozenset())
        self.assertIs(local_projects([project], {"suite": policy})["suite"], policy)
        project["name"] = "DEMO-API"
        self.assertEqual(local_projects([project], {})["demo-api"].path, self.api)
        self.assertNotIn("demo-api", local_projects([project], {"demo-api": policy}))

    def test_duplicate_display_name_and_cross_alias_collision_never_pick_by_order(self):
        projects = [entry("a", "Service", self.api), entry("b", "service", self.ui)]
        for rows in (projects, reversed(projects)):
            self.assertEqual(set(local_projects(rows, {})), {"demo-api", "demo_ui"})
        projects[1]["name"] = "demo-api"
        self.assertEqual(set(local_projects(projects, {})), {"service", "demo_ui"})

    def test_same_directory_name_distinct_paths_and_ambiguous_owner(self):
        other = self.ui / self.api.name
        other.mkdir()
        first = entry("a", "alpha", self.api)
        second = entry("b", "beta", other)
        self.assertEqual(set(local_projects([first, second], {})), {"alpha", "beta"})
        aliases = local_projects([first, entry("b", "beta", self.api)],
                                 {"custom": Project(self.api, frozenset())})
        self.assertEqual(aliases, {})

    def test_ignore_stale_bindings_and_invalid_registry_entries(self):
        file = self.base / "file"
        file.touch()
        rows = [
            entry("empty", "missing", self.base / "absent", file, ".", "relative"),
            entry("", "invalid", self.api),
            entry("ok", "bad name", self.ui),
            {"id": "incomplete", "roots": [{}, None, {"path": 123}]},
        ]
        stale = Project(self.api, frozenset())
        self.assertEqual(set(local_projects(rows, {"stale": stale})), {"demo_ui"})
        self.assertEqual(local_projects(rows, {"demo_ui": stale}), {})
