"""Ownership and delivery receipts, accessed under the caller's common Git lock."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from . import evidence
from . import git_workflow_git as wf
from .config import ConfigError, GitWorkflow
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
    creating: str = ""


def _key(branch: str) -> str:
    return hashlib.sha256(branch.encode()).hexdigest()


def _trees(root: Path) -> list[tuple[Path, list[str]]]:
    entries = wf._run(root, "worktree", "list", "--porcelain", "-z").split("\0\0")
    return [(Path(items[0][9:]), items[1:]) for entry in entries if entry
            if (items := entry.split("\0"))[0].startswith("worktree ")]


def _resolve_parent(path: Path) -> Path:
    parent = path.parent
    if os.path.lexists(parent) and not parent.is_dir():
        raise ConfigError(f"目标父目录不是可访问的目录：{parent}")
    return path.resolve() if path.name == ".." else parent.resolve() / path.name


def managed_path(root: Path, branch: str) -> Path:
    primary = _trees(root)[0][0]
    label = re.sub(r"[^a-zA-Z0-9_-]+", "-", branch).strip("-")[:48] or "task"
    return _resolve_parent(primary.parent / f"{primary.name}.worktrees" / f"{label}-{_key(branch)[:16]}")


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
        if isinstance(data, dict):
            data.setdefault("creating", "")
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


def _available(root: Path, branch: str, path: Path) -> None:
    if os.path.lexists(path):
        raise ConfigError(f"目标路径已存在：{path}")
    if any(path.is_relative_to(tree.resolve()) for tree, _ in _trees(root)):
        raise ConfigError("请在已有工作树之外指定新的工作树目录。")
    if not _ref_is_missing(root, f"refs/heads/{branch}"):
        raise ConfigError(f"分支 {branch} 已存在，请进入原工作树继续开发。")


def _complete_creation(root: Path, file: Path, task: _Task) -> Path:
    path = _resolve_parent(Path(task.path))
    ref = f"refs/heads/{task.branch}"
    reason = f"vibe-engine: {task.token}"
    if str(path) == task.path and _ref_is_missing(root, ref) and _unoccupied(root, path, ref):
        _available(root, task.branch, path)
        try:
            wf._run(root, "worktree", "add", "--lock", "--reason", reason, "-b", task.branch,
                    "--", str(path), task.creating)
        except ConfigError as error:
            try:
                _rollback_creation(root, file, path, ref, task.creating)
            except (ConfigError, OSError) as rollback_error:
                raise ConfigError(f"{error}\n回滚工作树创建失败：{rollback_error}") from rollback_error
            raise
    marker = _marker(root, path, task.branch)
    owned_lock = any(tree == path and f"locked {reason}" in info for tree, info in _trees(root))
    if not _matches_marker(marker, task):
        if not owned_lock or os.path.lexists(marker):
            raise ConfigError(f"无法确认工作树是由此前的任务创建操作生成的：{path}")
        write_atomic(marker, task.token, mode=0o600)
    if owned_lock:
        wf._run(root, "worktree", "unlock", "--", str(path))
    task.path, task.creating = str(path), ""
    _save(file, task)
    return path


def create(root: Path, branch: str, destination: Path | None, base: str, policy: GitWorkflow) -> Path:
    if branch == policy.base or branch.startswith("-"):
        raise ConfigError("不能登记基准或无效分支。")
    if destination is not None:
        destination = _resolve_parent(destination)
    file = _file(root, branch)
    if os.path.lexists(file):
        task = _load(file)
        registered = _resolve_parent(Path(task.path)) if task.creating else Path(task.path)
        ref = f"refs/heads/{branch}"
        can_restart = task.creating and _ref_is_missing(root, ref) and _unoccupied(root, registered, ref)
        if not can_restart:
            if destination is not None and destination != registered:
                raise ConfigError(f"任务 {branch} 已登记在 {task.path}，请核对工作树。")
            if task.creating:
                _target(task, policy)
                return _complete_creation(root, file, task)
            return _owned(root, task)
    path = destination or managed_path(root, branch)
    _available(root, branch, path)
    file.parent.mkdir(mode=0o700, exist_ok=True)
    task = _Task(branch, str(path), secrets.token_hex(16), policy.mode, policy.remote, policy.base, creating=base)
    _save(file, task)
    return _complete_creation(root, file, task)


def _matches_marker(marker: Path, task: _Task) -> bool:
    return not marker.is_symlink() and marker.is_file() and marker.read_text() == task.token


def _owned(root: Path, task: _Task) -> Path:
    path = Path(task.path)
    marker = _marker(root, path, task.branch)
    if task.creating or not _matches_marker(marker, task):
        raise ConfigError(f"{path} 不是最初登记的工作树。")
    return path


def lookup(root: Path, branch: str) -> Path | None:
    file = _file(root, branch)
    return _owned(root, _load(file)) if os.path.lexists(file) else None


def _target(task: _Task, policy: GitWorkflow) -> None:
    if (task.mode, task.remote, task.base) != (policy.mode, policy.remote, policy.base) or task.branch == policy.base:
        raise ConfigError("登记的交付策略与当前目标不符。")


def check_target(root: Path, branch: str, policy: GitWorkflow, *, retarget: bool) -> bool:
    file = _file(root, branch)
    if not os.path.lexists(file):
        if retarget:
            raise ConfigError("只有受管任务可以使用 --retarget。")
        return False
    task = _load(file)
    if _owned(root, task) != root:
        raise ConfigError("请在已登记的任务工作树中交付。")
    if retarget and not task.sha:
        task.mode, task.remote, task.base = policy.mode, policy.remote, policy.base
        _save(file, task)
    else:
        _target(task, policy)
    return True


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


def _owned_evidence(root: Path, path: Path, known: dict[str, str]) -> bool:
    directory = root / evidence.EVIDENCE_DIR
    if path == directory and directory.resolve() == directory and directory.is_dir():
        return all(p.name in known for p in directory.iterdir())
    return path.parent == directory and path.name in known


def _safe_files(path: Path, admin: Path) -> None:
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
    known = evidence.generated(path, admin) if entries else {}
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


def _unoccupied(root: Path, path: Path, ref: str) -> bool:
    return not os.path.lexists(path) and not _registered_worktree(root, path, ref)


def _registered_worktree(root: Path, path: Path, ref: str) -> bool:
    location = path.resolve()
    return any(p == path or p.resolve() == location or f"branch {ref}" in info for p, info in _trees(root))


def _ref_is_missing(root: Path, ref: str) -> bool:
    if git(root, "symbolic-ref", "--quiet", ref).returncode != 1:
        return False
    result = git(root, "rev-parse", "--verify", "--quiet", "--end-of-options", ref)
    return result.returncode == 1 and not result.stderr


def _rollback_creation(root: Path, file: Path, path: Path, ref: str, base: str) -> None:
    if _registered_worktree(root, path, ref):
        return
    if git(root, "symbolic-ref", "--quiet", ref).returncode == 1 and wf._sha(root, ref) == base:
        wf._run(root, "update-ref", "--no-deref", "-d", ref, base)
    if _ref_is_missing(root, ref):
        file.unlink()


def _remove_branch_config(root: Path, task: _Task, path: Path, ref: str) -> None:
    section = f"branch.{task.branch}"
    keys = wf._run(root, "config", "--local", "--no-includes", "--null", "--name-only", "--list").split("\0")
    if not _unoccupied(root, path, ref) or not _ref_is_missing(root, ref):
        raise ConfigError("分支或工作树路径已被重新占用，保留分支配置。")
    if any(key.rpartition(".")[0] == section for key in keys):
        wf._run(root, "config", "--local", "--remove-section", section)


def _remove(root: Path, task: _Task, policy: GitWorkflow, file: Path) -> str:
    path, ref = Path(task.path), f"refs/heads/{task.branch}"
    if Path.cwd().resolve().is_relative_to(path):
        raise ConfigError("当前目录位于任务工作树，请返回主目录后重试。")
    if _unoccupied(root, path, ref) and _ref_is_missing(root, ref):
        if task.removing:
            _remove_branch_config(root, task, path, ref)
        file.unlink()
        return "已清除孤立任务登记"
    _target(task, policy)
    _confirmed(root, task, policy)
    if wf._sha(root, ref) != task.sha or git(root, "symbolic-ref", "--quiet", ref).returncode != 1:
        raise ConfigError("本地分支已变化，不删除分支或目录。")
    generation = _generation(root, ref)
    if os.path.lexists(path) or not task.removing:
        _owned(root, task)
        admin = Path(wf._run(path, "rev-parse", "--absolute-git-dir"))
        with wf.worktree_lock(admin), locked(admin):
            _safe_files(path, admin)
            if wf._sha(path, "HEAD") != task.sha:
                raise ConfigError("工作树 HEAD 已变化。")
            task.removing = generation
            _save(file, task)
            wf._run(root, "worktree", "remove", "--", str(path))
    elif task.removing != generation or generation == "no-reflog":
        raise ConfigError("无法确认中断后分支仍属原任务。")
    if not _unoccupied(root, path, ref):
        raise ConfigError("分支或工作树路径仍被占用。")
    if _generation(root, ref) != generation:
        raise ConfigError("工作树移除后本地分支已变化。")
    wf._run(root, "update-ref", "--no-deref", "-d", ref, task.sha)
    _remove_branch_config(root, task, path, ref)
    file.unlink()
    return "已回收工作树和分支"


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
            print(f"{_remove(primary, task, policy, file)}：{label}")
        except (ConfigError, OSError, ValueError) as error:
            print(f"暂缓回收 {label}：{error}")
            if branch is not None:
                return 1
    return 0
