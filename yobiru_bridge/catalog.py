"""Build unambiguous local aliases from Codex App project roots."""

from collections import Counter, defaultdict
from collections.abc import Iterable
from pathlib import Path
import re

from .config import Project
from .directives import NAME


def _directory(root: dict) -> Path | None:
    value = root.get("path") if isinstance(root, dict) else None
    if not isinstance(value, str) or not Path(value).is_absolute():
        return None
    try:
        path = Path(value).resolve(strict=True)
        return path if path.is_dir() else None
    except (OSError, RuntimeError, ValueError):
        return None


def local_projects(projects: Iterable[dict], configured: dict[str, Project]) -> dict[str, Project]:
    """Only expose aliases resolving to one directory owned by one App project."""
    owners = Counter()
    candidates = defaultdict(set)
    for alias, policy in configured.items():
        candidates[alias].add(policy.path)

    for project in projects:
        identifier, roots = project.get("id"), project.get("roots")
        if not isinstance(identifier, str) or not identifier.strip() or not isinstance(roots, list):
            continue
        paths = {path for root in roots if (path := _directory(root)) is not None}
        owners.update(paths)
        for path in paths:
            candidates[path.name.lower()].add(path)

        name = project.get("name")
        if not isinstance(name, str) or not paths:
            continue
        name = name.lower()
        matching = {path for path in paths if path.name.lower() == name}
        # A multi-root display name alone cannot choose a working directory.
        # An explicit binding may disambiguate when no root shares the name.
        if not matching and name in configured and configured[name].path in paths:
            matching.add(configured[name].path)
        candidates[name].update(matching or paths)

    result = {}
    for alias, paths in candidates.items():
        if len(paths) != 1 or not re.fullmatch(NAME, alias):
            continue
        path, = paths
        if owners[path] == 1:
            result[alias] = configured.get(alias) or Project(path, frozenset())
    return result
