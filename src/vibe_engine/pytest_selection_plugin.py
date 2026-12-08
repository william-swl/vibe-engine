from __future__ import annotations

import json
import os
from pathlib import Path

import pytest


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    plan = Path(os.environ["VIBE_ENGINE_PYTEST_SELECTION"])
    scope = json.loads(plan.read_text(encoding="utf-8"))
    relative = [os.path.relpath(item.path if hasattr(item, "path") else item.fspath, config.invocation_params.dir) for item in items]
    collected = set(relative)
    groups = scope["affected"]
    complete = collected.issubset(scope["known"]) and all(collected.intersection(group) for group in groups)
    selected = set(scope["always"]).union(*groups) if complete else collected
    kept = [item for item, path in zip(items, relative) if path in selected]
    removed = [item for item, path in zip(items, relative) if path not in selected]
    if removed:
        config.hook.pytest_deselected(items=removed)
        items[:] = kept
    files = sorted(collected & selected)
    plan.with_suffix(".result").write_text(json.dumps([len(kept), len(relative), files]), encoding="utf-8")
