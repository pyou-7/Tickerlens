"""Collection hooks for fixtures that are not in the git checkout.

See ``tests/ci_fixtures.py`` for the path rules and the stale-database list.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.ci_fixtures import (
    BLAST_HTML_DIR,
    BLAST_REASON,
    GUIDANCE_JSONS,
    GUIDANCE_JSON_REASON,
    STALE_DB_NODEIDS,
    STALE_DB_REASON,
    fixture_dependencies,
)

_deps_by_file: dict[Path, dict[str, set[str]]] = {}


def _dependencies(path: Path) -> dict[str, set[str]]:
    cached = _deps_by_file.get(path)
    if cached is None:
        cached = fixture_dependencies(path)
        _deps_by_file[path] = cached
    return cached


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    blast_missing = not BLAST_HTML_DIR.is_dir()
    guidance_missing = any(not path.is_file() for path in GUIDANCE_JSONS)
    blast_skip = pytest.mark.skipif(blast_missing, reason=BLAST_REASON)
    guidance_skip = pytest.mark.skipif(guidance_missing, reason=GUIDANCE_JSON_REASON)
    stale_db = pytest.mark.xfail(reason=STALE_DB_REASON, strict=False)

    for item in items:
        if item.nodeid in STALE_DB_NODEIDS:
            item.add_marker(stale_db)

        path = Path(str(item.path))
        name = getattr(item, "originalname", None) or item.name
        kinds = _dependencies(path).get(name, set())
        if "blast_html" in kinds:
            item.add_marker(blast_skip)
        if "guidance_json" in kinds:
            item.add_marker(guidance_skip)
