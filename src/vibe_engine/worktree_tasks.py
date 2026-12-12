"""Ownership and delivery receipts, accessed under the caller's common Git lock."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from .messages import tr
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
        raise ConfigError(tr("Inaccessible parent directory: {0}").format(parent))
    return path.resolve() if path.name == ".." else parent.resolve() / path.name


def managed_path(root: Path, branch: str) -> Path:
    primary = _trees(root)[0][0]
    label = re.sub(r"[^a-zA-Z0-9_-]+", "-", branch).strip("-")[:48] or "task"
    return _resolve_parent(primary.parent / f"{primary.name}.worktrees" / f"{label}-{_key(branch)[:16]}")


def _registry(root: Path) -> Path:
    common = wf._run(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    directory = Path(common) / "vibe-engine-tasks"
    if directory.is_symlink():
        raise ConfigError(tr("Task registry directory cannot be a symlink: {0}").format(directory))
    return directory


def _file(root: Path, branch: str) -> Path:
    return _registry(root) / f"{_key(branch)}.json"


def _load(file: Path) -> _Task:
    try:
        if file.is_symlink():
            raise ValueError(tr("symlink"))
        data = json.loads(file.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("creating", "")
        if not isinstance(data, dict) or not all(isinstance(data.get(f.name), str) for f in fields(_Task)):
            raise ValueError(tr("incomplete record"))
        task = _Task(**data)
        if file.stem != _key(task.branch) or not re.fullmatch(r"[0-9a-f]{32}", task.token):
            raise ValueError(tr("record ID mismatch"))
        return task
    except (TypeError, ValueError, OSError) as error:
        raise ConfigError(tr("Cannot read worktree registration {0}: {1}").format(file, error)) from error


def _save(file: Path, task: _Task) -> None:
    write_atomic(file, json.dumps(asdict(task), ensure_ascii=False), mode=0o600)


def _marker(root: Path, path: Path, branch: str) -> Path:
    trees = _trees(root)
    if path.resolve() != path or not any(p == path and f"branch refs/heads/{branch}" in info for p, info in trees[1:]):
        raise ConfigError(tr("Registered worktree path or branch changed: {0}, {1}").format(branch, path))
    if Path(wf._run(path, "rev-parse", "--show-toplevel")) != path:
        raise ConfigError(tr("Worktree directory mismatch: {0}").format(path))
    admin = Path(wf._run(path, "rev-parse", "--absolute-git-dir"))
    if admin.parent != _registry(root).parent / "worktrees" or wf._branch(path) != f"refs/heads/{branch}":
        raise ConfigError(tr("Worktree ownership mismatch: {0}").format(path))
    return admin / "vibe-engine-task-id"


def _available(root: Path, branch: str, path: Path) -> None:
    if os.path.lexists(path):
        raise ConfigError(tr("Path already exists: {0}").format(path))
    if any(path.is_relative_to(tree.resolve()) for tree, _ in _trees(root)):
        raise ConfigError(tr("Specify a path outside existing worktrees."))
    if not _ref_is_missing(root, f"refs/heads/{branch}"):
        raise ConfigError(tr("Branch {0} exists. Continue in the original worktree.").format(branch))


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
                raise ConfigError(tr("{0}\nCould not roll back worktree creation: {1}").format(error, rollback_error)) from rollback_error
            raise
    marker = _marker(root, path, task.branch)
    owned_lock = any(tree == path and f"locked {reason}" in info for tree, info in _trees(root))
    if not _matches_marker(marker, task):
        if not owned_lock or os.path.lexists(marker):
            raise ConfigError(tr("Cannot confirm ownership of previously created worktree: {0}").format(path))
        write_atomic(marker, task.token, mode=0o600)
    if owned_lock:
        wf._run(root, "worktree", "unlock", "--", str(path))
    task.path, task.creating = str(path), ""
    _save(file, task)
    return path


def create(root: Path, branch: str, destination: Path | None, base: str, policy: GitWorkflow) -> Path:
    if branch == policy.base or branch.startswith("-"):
        raise ConfigError(tr("Cannot register the base or an invalid branch."))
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
                raise ConfigError(tr("Task {0} registered in {1}. Check its worktree.").format(branch, task.path))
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
        raise ConfigError(tr("{0} is not the original worktree.").format(path))
    return path


def lookup(root: Path, branch: str) -> Path | None:
    file = _file(root, branch)
    return _owned(root, _load(file)) if os.path.lexists(file) else None


def _target(task: _Task, policy: GitWorkflow) -> None:
    if (task.mode, task.remote, task.base) != (policy.mode, policy.remote, policy.base) or task.branch == policy.base:
        raise ConfigError(tr("Registered delivery policy differs from current target."))


def check_target(root: Path, branch: str, policy: GitWorkflow, *, retarget: bool) -> bool:
    file = _file(root, branch)
    if not os.path.lexists(file):
        if retarget:
            raise ConfigError(tr("Only managed tasks support --retarget."))
        return False
    task = _load(file)
    if _owned(root, task) != root:
        raise ConfigError(tr("Deliver from the registered worktree."))
    if retarget and not task.sha:
        task.mode, task.remote, task.base = policy.mode, policy.remote, policy.base
        _save(file, task)
    else:
        _target(task, policy)
    return True


def _pr(root: Path, task: _Task) -> tuple[str, str]:
    match = re.fullmatch(r"https://([A-Za-z0-9._-]+/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+)/pull/([1-9][0-9]*)", task.pr_url)
    if not match:
        raise ConfigError(tr("Cannot verify PR URL."))
    repository, number = match.groups()
    url = wf._run(root, "remote", "get-url", "--", task.remote)
    if wf._github_repo(url)[1].casefold() != repository.casefold():
        raise ConfigError(tr("PR repository differs from remote."))
    return repository, number


def delivered(root: Path, branch: str, sha: str, policy: GitWorkflow, pr_url: str = "") -> None:
    file = _file(root, branch)
    task = _load(file)
    _target(task, policy)
    if not wf._is_sha(sha) or wf._sha(_owned(root, task), "HEAD") != sha:
        raise ConfigError(tr("Delivery SHA differs from registered HEAD."))
    task.sha, task.pr_url, task.removing = sha, pr_url, ""
    if policy.mode == "pr":
        _pr(root, task)
    _save(file, task)


def _confirmed(root: Path, task: _Task, policy: GitWorkflow) -> None:
    if not wf._is_sha(task.sha):
        raise ConfigError(tr("No confirmed delivery SHA."))
    if policy.mode == "local":
        if not wf._ancestor(root, task.sha, policy.base_ref):
            raise ConfigError(tr("Local {0} lacks delivered commit {1}.").format(task.base, task.sha))
        return
    repo, number = _pr(root, task)
    answer = json.loads(wf._network(root, "gh", "pr", "view", number, "--repo", repo, "--json",
                                    "url,state,baseRefName,headRefName,headRefOid,isCrossRepository"))
    if not isinstance(answer, dict) or answer.get("state") != "MERGED":
        raise ConfigError(tr("PR not merged: {0}").format(task.pr_url))
    expected = {"baseRefName": task.base, "headRefName": task.branch, "headRefOid": task.sha}
    if (answer.get("isCrossRepository") is not False or str(answer.get("url")).casefold() != task.pr_url.casefold()
            or any(answer.get(key) != value for key, value in expected.items())):
        raise ConfigError(tr("Merged PR repository, branch or head SHA differs from registration."))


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
        raise ConfigError(tr("Cannot verify worktree status: {0}").format(result.stderr.strip()))
    entries = [item for item in result.stdout.split("\0") if item]
    if any(not item.startswith("!! ") for item in entries):
        raise ConfigError(tr("Uncommitted changes: {0}").format(entries[:4]))
    allowed = regenerable_dirs(path) if entries else ()
    known = evidence.generated(path, admin) if entries else {}
    unknown = [item[3:] for item in entries if not any((path / item[3:]).is_relative_to(p) for p in allowed)
               and not _owned_evidence(path, path / item[3:], known)]
    if unknown:
        raise ConfigError(tr("Keeping ignored files of unknown origin: {0}").format(unknown[:8]))
    flags = wf._run(path, "ls-files", "-v", "-z").split("\0")
    if any(item and (item[0].islower() or item.startswith("S ")) for item in flags):
        raise ConfigError(tr("Index entries skip worktree checks. Cannot confirm a clean state."))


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
        raise ConfigError(tr("Branch or directory reused. Keeping branch configuration."))
    if any(key.rpartition(".")[0] == section for key in keys):
        wf._run(root, "config", "--local", "--remove-section", section)


def _remove(root: Path, task: _Task, policy: GitWorkflow, file: Path) -> str:
    path, ref = Path(task.path), f"refs/heads/{task.branch}"
    if Path.cwd().resolve().is_relative_to(path):
        raise ConfigError(tr("Return to the main directory before cleanup."))
    if _unoccupied(root, path, ref) and _ref_is_missing(root, ref):
        if task.removing:
            _remove_branch_config(root, task, path, ref)
        file.unlink()
        return tr("Removed orphaned task record")
    _target(task, policy)
    _confirmed(root, task, policy)
    if wf._sha(root, ref) != task.sha or git(root, "symbolic-ref", "--quiet", ref).returncode != 1:
        raise ConfigError(tr("Local branch changed. Keeping branch and directory."))
    generation = _generation(root, ref)
    if os.path.lexists(path) or not task.removing:
        _owned(root, task)
        admin = Path(wf._run(path, "rev-parse", "--absolute-git-dir"))
        with wf.worktree_lock(admin), locked(admin):
            _safe_files(path, admin)
            if wf._sha(path, "HEAD") != task.sha:
                raise ConfigError(tr("Worktree HEAD changed."))
            task.removing = generation
            _save(file, task)
            wf._run(root, "worktree", "remove", "--", str(path))
    elif task.removing != generation or generation == "no-reflog":
        raise ConfigError(tr("Cannot confirm original branch ownership after interruption."))
    if not _unoccupied(root, path, ref):
        raise ConfigError(tr("Branch or worktree path still occupied."))
    if _generation(root, ref) != generation:
        raise ConfigError(tr("Local branch changed after worktree removal."))
    wf._run(root, "update-ref", "--no-deref", "-d", ref, task.sha)
    _remove_branch_config(root, task, path, ref)
    file.unlink()
    return tr("Removed worktree and branch")


def reconcile(root: Path, policy: GitWorkflow, branch: str | None = None) -> int:
    directory = _registry(root)
    files = [_file(root, branch)] if branch is not None else sorted(directory.glob("*.json"))
    primary = _trees(root)[0][0]
    for file in files:
        label = branch or file.stem
        if not os.path.lexists(file):
            if branch:
                print(tr("No cleanup record for {0}.").format(branch))
            continue
        try:
            task = _load(file)
            label = task.branch
            if not task.sha and branch is None:
                continue
            print(tr("{0}: {1}").format(_remove(primary, task, policy, file), label))
        except (ConfigError, OSError, ValueError) as error:
            print(tr("Deferred cleanup of {0}: {1}").format(label, error))
            if branch is not None:
                return 1
    return 0
