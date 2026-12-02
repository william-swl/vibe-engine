from __future__ import annotations

import contextlib
import io
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

OPTIONS = ("-q", "-p", "no:cacheprovider")


class _Collection:
    nodeids: tuple[str, ...] = ()

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.nodeids = tuple(item.nodeid for item in session.items)


def _run(nodeids: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-m", "pytest", *OPTIONS, "--", *nodeids],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False)


def main() -> int:
    found = _Collection()
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        collected = pytest.main([*OPTIONS, "--collect-only"], plugins=[found])
    if collected or not found.nodeids:
        print(log.getvalue(), end="")
        return int(collected or pytest.ExitCode.NO_TESTS_COLLECTED)

    shards = [shard for shard in (found.nodeids[::2], found.nodeids[1::2]) if shard]
    print(f"随源码包发布的测试：收集 {len(found.nodeids)} 项，分 {len(shards)} 组运行", flush=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(_run, shards))
    for index, result in enumerate(results, 1):
        lines = result.stdout.strip().splitlines()
        shown = lines[-30:] if result.returncode else lines[-1:]
        print(f"第 {index}/{len(results)} 组：\n" + "\n".join(shown))
    return int(any(result.returncode for result in results))


if __name__ == "__main__":
    raise SystemExit(main())
