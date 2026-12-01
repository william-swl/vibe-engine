"""Ownership and delivery receipts, accessed under the caller's common Git lock."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from . import evidence
from . import git_workflow_git as wf
from .config import Config, ConfigError, GitWorkflow
from .files import git, write_atomic
from .install_state import locked


@dataclass
class _Task:
    branch: str
    path: str
    token: str
    mode: str
    remote: str
    base: str
    sha: str = ""
    pr_url: str = ""
    removing: str = ""


def _key(branch: str) -> str:
    return hashlib.sha256(branch.encode()).hexdigest()


def _trees(root: Path) -> list[tuple[Path, list[str]]]:
    entries = wf._run(root, "worktree", "list", "--porcelain", "-z").split("\0\0")
    return [(Path(items[0][9:]), items[1:]) for entry in entries if entry
            if (items := entry.split("\0"))[0].startswith("worktree ")]


def managed_path(root: Path, branch: str) -> Path:
    primary = _trees(root)[0][0]
    label = re.sub(r"[^a-zA-Z0-9_-]+", "-", branch).strip("-")[:48] or "task"
    return primary.parent / f"{primary.name}.worktrees" / f"{label}-{_key(branch)[:16]}"


def _registry(root: Path) -> Path:
    common = wf._run(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    directory = Path(common) / "vibe-engine-tasks"
    if directory.is_symlink():
        raise ConfigError(f"任务登记目录不能是符号链接：{directory}")
    return directory


def _file(root: Path, branch: str) -> Path:
    return _registry(root) / f"{_key(branch)}.json"


def _load(file: Path) -> _Task:
    try:
        if file.is_symlink():
            raise ValueError("符号链接")
        data = json.loads(file.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not all(isinstance(data.get(f.name), str) for f in fields(_Task)):
            raise ValueError("不完整的登记")
        task = _Task(**data)
        if file.stem != _key(task.branch) or not re.fullmatch(r"[0-9a-f]{32}", task.token):
            raise ValueError("登记标识不符")
        return task
    except (TypeError, ValueError, OSError) as error:
        raise ConfigError(f"无法读取工作树登记 {file}：{error}") from error


def _save(file: Path, task: _Task) -> None:
    write_atomic(file, json.dumps(asdict(task), ensure_ascii=False), mode=0o600)


def _marker(root: Path, path: Path, branch: str) -> Path:
    trees = _trees(root)
    if path.resolve() != path or not any(p == path and f"branch refs/heads/{branch}" in info for p, info in trees[1:]):
        raise ConfigError(f"登记的工作树路径或分支已变化：{branch}，{path}")
    if Path(wf._run(path, "rev-parse", "--show-toplevel")) != path:
        raise ConfigError(f"工作树目录不匹配：{path}")
    admin = Path(wf._run(path, "rev-parse", "--absolute-git-dir"))
    if admin.parent != _registry(root).parent / "worktrees" or wf._branch(path) != f"refs/heads/{branch}":
        raise ConfigError(f"工作树归属不符：{path}")
    return admin / "vibe-engine-task-id"


def register(root: Path, branch: str, path: Path, policy: GitWorkflow) -> None:
    """Caller must have just created this linked worktree (never adopt a user's checkout)."""
    path = path.resolve(strict=True)
    if branch == policy.base or branch.startswith("-"):
        raise ConfigError("不能登记基准或无效分支。")
    file = _file(root, branch)
    if file.exists() or file.is_symlink():
        raise ConfigError(f"{branch} 已登记，请先核对任务。")
    marker = _marker(root, path, branch)
    file.parent.mkdir(mode=0o700, exist_ok=True)
    task = _Task(branch, str(path), secrets.token_hex(16), policy.mode, policy.remote, policy.base)
    write_atomic(marker, task.token, mode=0o600)
    _save(file, task)


def _owned(root: Path, task: _Task) -> Path:
    path = Path(task.path)
    marker = _marker(root, path, task.branch)
    if marker.is_symlink() or not marker.is_file() or marker.read_text() != task.token:
        raise ConfigError(f"{path} 不是最初登记的工作树。")
    return path


def lookup(root: Path, branch: str) -> Path | None:
    file = _file(root, branch)
    return _owned(root, _load(file)) if os.path.lexists(file) else None


def _target(task: _Task, policy: GitWorkflow) -> None:
    if (task.mode, task.remote, task.base) != (policy.mode, policy.remote, policy.base) or task.branch == policy.base:
        raise ConfigError("登记的交付策略与当前目标不符。")


def _pr(root: Path, task: _Task) -> tuple[str, str]:
    match = re.fullmatch(r"https://([A-Za-z0-9._-]+/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+)/pull/([1-9][0-9]*)", task.pr_url)
    if not match:
        raise ConfigError("无法核对 PR 地址。")
    repository, number = match.groups()
    url = wf._run(root, "remote", "get-url", "--", task.remote)
    if wf._github_repo(url)[1].casefold() != repository.casefold():
        raise ConfigError("PR 目标仓库与远程不符。")
    return repository, number


def delivered(root: Path, branch: str, sha: str, policy: GitWorkflow, pr_url: str = "") -> None:
    file = _file(root, branch)
    task = _load(file)
    _target(task, policy)
    if not wf._is_sha(sha) or wf._sha(_owned(root, task), "HEAD") != sha:
        raise ConfigError("交付 SHA 与登记工作树的 HEAD 不符。")
    task.sha, task.pr_url, task.removing = sha, pr_url, ""
    if policy.mode == "pr":
        _pr(root, task)
    _save(file, task)


def _confirmed(root: Path, task: _Task, policy: GitWorkflow) -> None:
    if not wf._is_sha(task.sha):
        raise ConfigError("尚无已确认的交付 SHA。")
    if policy.mode == "local":
        if not wf._ancestor(root, task.sha, policy.base_ref):
            raise ConfigError(f"本地 {task.base} 尚未包含交付提交 {task.sha}。")
        return
    repo, number = _pr(root, task)
    answer = json.loads(wf._network(root, "gh", "pr", "view", number, "--repo", repo, "--json",
                                    "url,state,baseRefName,headRefName,headRefOid,isCrossRepository"))
    if not isinstance(answer, dict) or answer.get("state") != "MERGED":
        raise ConfigError(f"PR 尚未合并：{task.pr_url}")
    expected = {"baseRefName": task.base, "headRefName": task.branch, "headRefOid": task.sha}
    if (answer.get("isCrossRepository") is not False or str(answer.get("url")).casefold() != task.pr_url.casefold()
            or any(answer.get(key) != value for key, value in expected.items())):
        raise ConfigError("已合并 PR 的仓库、分支或 head SHA 与登记不符。")


def _digest(path: Path) -> str:
    if path.resolve() != path or not path.is_file():
        return ""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _manifest(path: Path) -> Path:
    return Path(wf._run(path, "rev-parse", "--absolute-git-dir")) / "vibe-engine-generated.json"


def _generated(path: Path) -> dict[str, str]:
    file = _manifest(path)
    if file.is_symlink() or not file.is_file():
        return {}
    rows = json.loads(file.read_text(encoding="utf-8"))
    if not isinstance(rows, dict):
        return {}
    return {name: digest for name, digest in rows.items() if re.fullmatch(r"[a-zA-Z0-9._-]+-[a-f0-9]{8}\.json", name)
            and isinstance(digest, str) and digest == _digest(path / evidence.EVIDENCE_DIR / name)}


@contextmanager
def track_evidence(config: Config) -> Iterator[None]:
    root = config.root
    branch = wf._run(root, "rev-parse", "--symbolic-full-name", "HEAD").removeprefix("refs/heads/")
    if lookup(root, branch) != root:
        yield
        return
    known = _generated(root)
    candidates = [(cmd, evidence._target(root, cmd.name)) for cmd in config.commands if cmd.verify]
    eligible = [(cmd, path) for cmd, path in candidates if path.name in known or not os.path.lexists(path)]
    yield
    for command, path in eligible:
        digest = _digest(path)
        if digest and evidence.is_fresh(config, command):
            known[path.name] = digest
    write_atomic(_manifest(root), json.dumps(known), mode=0o600)


def _owned_evidence(root: Path, path: Path, known: dict[str, str]) -> bool:
    directory = root / evidence.EVIDENCE_DIR
    if path == directory and directory.resolve() == directory and directory.is_dir():
        return all(p.name in known for p in directory.iterdir())
    return path.parent == directory and path.name in known


def _safe_files(path: Path) -> None:
    from .worktree_deps import regenerable_dirs

    wf._idle(path)
    result = git(path, "-c", "core.fsmonitor=false", "status", "--porcelain=v1", "-z", "--ignored=matching",
                 "--untracked-files=all", "--ignore-submodules=none")
    if result.returncode or result.stderr:
        raise ConfigError(f"无法确认工作树文件状态：{result.stderr.strip()}")
    entries = [item for item in result.stdout.split("\0") if item]
    if any(not item.startswith("!! ") for item in entries):
        raise ConfigError(f"有未提交的改动：{entries[:4]}")
    allowed = regenerable_dirs(path) if entries else ()
    known = _generated(path) if entries else {}
    unknown = [item[3:] for item in entries if not any((path / item[3:]).is_relative_to(p) for p in allowed)
               and not _owned_evidence(path, path / item[3:], known)]
    if unknown:
        raise ConfigError(f"保留未确认可再生的忽略文件：{unknown[:8]}")
    flags = wf._run(path, "ls-files", "-v", "-z").split("\0")
    if any(item and (item[0].islower() or item.startswith("S ")) for item in flags):
        raise ConfigError("索引含跳过工作树检查的文件，不能确认清洁状态。")


def _generation(root: Path, ref: str) -> str:
    log = Path(wf._run(root, "rev-parse", "--path-format=absolute", "--git-path", f"logs/{ref}"))
    try:
        st = log.stat()
    except FileNotFoundError:
        return "no-reflog"
    return f"{st.st_dev}:{st.st_ino}:{st.st_ctime_ns}:{st.st_size}"


def _remove(root: Path, task: _Task, policy: GitWorkflow, file: Path) -> None:
    _target(task, policy)
    _confirmed(root, task, policy)
    path, ref = Path(task.path), f"refs/heads/{task.branch}"
    if Path.cwd().resolve().is_relative_to(path):
        raise ConfigError("当前目录位于任务工作树，请返回主目录后重试。")
    tip = wf._sha(root, ref)
    if (tip is None and task.removing and not os.path.lexists(path)
            and not any(p == path or f"branch {ref}" in info for p, info in _trees(root))):
        file.unlink()
        return
    if tip != task.sha or git(root, "symbolic-ref", "--quiet", ref).returncode != 1:
        raise ConfigError("本地分支已变化，不删除分支或目录。")
    generation = _generation(root, ref)
    if os.path.lexists(path) or not task.removing:
        _owned(root, task)
        admin = Path(wf._run(path, "rev-parse", "--absolute-git-dir"))
        lock = admin / "vibe-engine-operation"
        lock.mkdir(exist_ok=True)
        with locked(lock):
            _safe_files(path)
            if wf._sha(path, "HEAD") != task.sha:
                raise ConfigError("工作树 HEAD 已变化。")
            task.removing = generation
            _save(file, task)
            wf._run(root, "worktree", "remove", "--", str(path))
    elif task.removing != generation or generation == "no-reflog":
        raise ConfigError("无法确认中断后分支仍属原任务。")
    if any(p == path or f"branch {ref}" in info for p, info in _trees(root)) or os.path.lexists(path):
        raise ConfigError("分支或工作树路径仍被占用。")
    if _generation(root, ref) != generation:
        raise ConfigError("工作树移除后本地分支已变化。")
    wf._run(root, "update-ref", "--no-deref", "-d", ref, task.sha)
    file.unlink()


def reconcile(root: Path, policy: GitWorkflow, branch: str | None = None) -> int:
    directory = _registry(root)
    files = [_file(root, branch)] if branch is not None else sorted(directory.glob("*.json"))
    primary = _trees(root)[0][0]
    for file in files:
        label = branch or file.stem
        if not os.path.lexists(file):
            if branch:
                print(f"{branch} 无待回收登记。")
            continue
        try:
            task = _load(file)
            label = task.branch
            if not task.sha and branch is None:
                continue
            _remove(primary, task, policy, file)
            print(f"已回收工作树和分支：{label}")
        except (ConfigError, OSError, ValueError) as error:
            print(f"暂缓回收 {label}：{error}")
            if branch is not None:
                return 1
    return 0
