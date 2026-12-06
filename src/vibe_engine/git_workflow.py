from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from . import candidate_snapshot, worktree_deps, worktree_tasks
from .agents import PREPARE_TIMEOUT
from .config import CONFIG_NAME, Config, ConfigError, GitWorkflow, load_config, parse_config
from .files import write_atomic
from .git_workflow_git import (
    NETWORK_TIMEOUT,
    PushUpdate,
    _ancestor,
    _branch,
    _github_repo,
    _idle,
    _is_sha,
    _network,
    _push,
    _reuse_push_validation,
    _run,
    _sha,
    worktree_lock,
)
from .guard import run_guard
from .install_state import locked
from .loosening import reader_at
from .report import render
from .runner import GIT_BINDING, run_check

PREPARE_BUDGET = PREPARE_TIMEOUT - 5


def _layout(config: Config) -> tuple[Path, GitWorkflow]:
    root = Path(_run(config.root, "rev-parse", "--show-toplevel")).resolve()
    if root != config.root:
        raise ConfigError("Git 工作流要求 engine.toml 位于 Git 工作树根目录。")
    policy = config.git_workflow
    if policy.mode == "off":
        raise ConfigError("Git 工作流未启用。请在 engine.toml 中设置 [git_workflow] mode。")
    _run(root, "check-ref-format", policy.base_ref)
    _run(root, "remote", "get-url", "--", policy.remote)
    return root, policy


def _fetch(root: Path, policy: GitWorkflow, *, timeout: float = NETWORK_TIMEOUT) -> str:
    _network(root, "git", "fetch", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules", "--", policy.remote,
             f"+{policy.base_ref}:{policy.remote_ref}", timeout=timeout)
    commit = _sha(root, policy.remote_ref)
    if commit is None:
        raise ConfigError(f"没有取得 {policy.remote}/{policy.base}。")
    return commit


def _clean(root: Path) -> None:
    _idle(root)
    if _run(root, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"):
        raise ConfigError(f"{root} 有未提交改动。请先处理这些改动。")


def _base_worktree(root: Path, policy: GitWorkflow) -> Path | None:
    for entry in _run(root, "worktree", "list", "--porcelain", "-z").split("\0\0"):
        fields = entry.split("\0")
        if fields[0].startswith("worktree ") and f"branch {policy.base_ref}" in fields:
            return Path(fields[0].removeprefix("worktree ")).resolve()
    return None


def _sync_base(root: Path, policy: GitWorkflow, remote: str) -> str:
    local = _sha(root, policy.base_ref)
    if local == remote:
        return remote
    if local and not _ancestor(root, local, remote):
        ahead = _ancestor(root, remote, local)
        if ahead and policy.mode == "local":
            return local
        state = "领先" if ahead else "已分叉"
        raise ConfigError(f"本地 {policy.base} {state}：本地 {local}，远程 {remote}。请先处理本地提交。")
    checked = _base_worktree(root, policy)
    if checked is None:
        if local is None:
            _run(root, "branch", "--", policy.base, remote)
        else:
            _run(root, "update-ref", "-m", "vibe-engine: 同步基准", policy.base_ref, remote, local)
    else:
        _clean(checked)
        if _branch(checked) != policy.base_ref or _sha(checked, "HEAD") != local:
            raise ConfigError("基准工作树已变化，请重新同步。")
        _run(checked, "-c", "submodule.recurse=false", "merge", "--no-squash", "--no-overwrite-ignore", "--ff-only", remote)
    return remote


@contextmanager
def _operation(root: Path, *, deadline: float = 0) -> Iterator[None]:
    common = Path(_run(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    with locked(common, deadline=deadline):
        yield


def sync(config: Config) -> int:
    root, policy = _layout(config)
    with _operation(root):
        remote = _fetch(root, policy)
        base = _sync_base(root, policy, remote)
        worktree_tasks.reconcile(root, policy)
    if base == remote:
        print(f"已同步 {policy.base} 到 {policy.remote}/{policy.base}（{remote}）。")
    else:
        print(f"已刷新 {policy.remote}/{policy.base}（{remote}）；保留领先的本地 {policy.base}（{base}）。")
    return 0


def _start_policy(root: Path, base: str, remote: str, previous: GitWorkflow) -> GitWorkflow:
    text = _run(root, "show", f"{base}:{CONFIG_NAME}")
    policy = parse_config(text, root, reader_at(base)).git_workflow
    if policy.mode == "off" or (policy.remote, policy.base) != (previous.remote, previous.base):
        raise ConfigError("基准中的 Git 工作流已停用或更换目标。请核对同步后的配置，再重新开工。")
    if policy.mode == "pr" and base != remote:
        raise ConfigError("基准已切换到 PR 模式；请先处理领先远程的本地提交，再重新开工。")
    return policy


def start(config: Config, name: str, destination: Path | None = None, *, compact: bool = False) -> int:
    root, policy = _layout(config)
    ref = f"refs/heads/{name}"
    _run(root, "check-ref-format", ref)
    if name.startswith("-") or ref == policy.base_ref:
        raise ConfigError("请指定有效的功能分支名。")
    with _operation(root):
        remote = _fetch(root, policy)
        base = _sync_base(root, policy, remote)
        policy = _start_policy(root, base, remote, policy)
        worktree_tasks.reconcile(root, policy)
        path = worktree_tasks.create(root, name, destination, base, policy)
    print(f"{name} 工作树：{path}\n进入工作树：cd {shlex.quote(str(path))}", flush=True)
    started = time.monotonic()
    worktree_deps.prepare(path, require_ignored=True, compact=compact)
    if compact:
        print(f"依赖已就绪（{time.monotonic() - started:.2f} 秒）。")
    return 0


def prepare(config: Config, session: str) -> None:
    deadline = time.monotonic() + PREPARE_BUDGET
    root, policy = _layout(config)
    with _operation(root, deadline=deadline):
        _prepare(root, policy, session, deadline)


def _prepare(root: Path, policy: GitWorkflow, session: str, deadline: float) -> None:
    _idle(root)
    branch = _branch(root)
    if branch == policy.base_ref:
        raise ConfigError(f"当前在 {policy.base}，请先运行 `vibe-engine git start <功能分支>`。")
    head = _sha(root, "HEAD")
    if head is None:
        raise ConfigError("当前分支还没有提交。")
    location = Path(_run(root, "rev-parse", "--absolute-git-dir"))
    receipt = location / "vibe-engine-prepare.json"
    reflog = Path(_run(root, "rev-parse", "--path-format=absolute", "--git-path", f"logs/{branch}"))
    birth = ""
    if reflog.is_file():
        with reflog.open(encoding="utf-8", errors="replace") as handle:
            birth = handle.readline()
    checkout = next((line for line in _run(root, "reflog", "show", "--format=%H %gs", "HEAD").splitlines()
                     if "checkout: moving from " in line), "")
    key = [session, branch, policy.mode, policy.remote, policy.base, birth, checkout]
    if session and birth and _prepared(root, receipt, key, head):
        return
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ConfigError("等待 Git 准备检查超时，请重试。")
    remote = _fetch(root, policy, timeout=min(NETWORK_TIMEOUT, remaining))
    if not _ancestor(root, remote, head):
        raise ConfigError(f"当前分支未包含 {policy.remote}/{policy.base}（{remote}）。请先集成基准或从它新建分支。")
    if session and birth:
        write_atomic(receipt, json.dumps({"key": key, "base": remote}), mode=0o600)


def _prepared(root: Path, receipt: Path, key: list[str], head: str) -> bool:
    if not receipt.is_file():
        return False
    try:
        previous = json.loads(receipt.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(previous, dict) or previous.get("key") != key:
        return False
    base = previous.get("base")
    return isinstance(base, str) and _is_sha(base) and bool(_sha(root, base)) and _ancestor(root, base, head)


@contextmanager
def _checkout(root: Path, commit: str) -> Iterator[tuple[Path, tuple[str, ...]]]:
    with TemporaryDirectory(prefix="vibe-engine-git-") as folder:
        checkout = Path(folder).resolve() / "candidate"
        _run(root, "worktree", "add", "--detach", "--no-checkout", str(checkout), commit)
        try:
            reset = candidate_snapshot.local_git(checkout, "-c", "core.sparseCheckout=false", "-c", "index.sparse=false",
                                                 "reset", "--hard", "--no-recurse-submodules", commit)
            if reset.returncode:
                raise ConfigError("无法完整检出交付候选：" + reset.stderr.strip())
            yield checkout, candidate_snapshot.materialize_submodules(root, checkout, commit)
        finally:
            _run(root, "worktree", "remove", "--force", str(checkout))


def _require_candidate(root: Path, candidate: str, branch: str) -> None:
    if _sha(root, "HEAD") != candidate or _run(root, "rev-parse", "--symbolic-full-name", "HEAD") != branch:
        raise ConfigError("验证期间候选提交或分支已变化，请重新交付。")
    _clean(root)


def _file_stamp(path: Path) -> tuple[int, str]:
    mode = path.lstat().st_mode
    if stat.S_ISLNK(mode):
        return mode, str(path.readlink())
    if not stat.S_ISREG(mode):
        raise ConfigError(f"候选子模块文件类型已变化：{path}")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return mode, digest.hexdigest()


def _submodule_stamps(root: Path, files: tuple[str, ...]) -> dict[str, tuple[int, str]]:
    try:
        return {file: _file_stamp(root / file) for file in files}
    except OSError as error:
        raise ConfigError(f"无法验证候选子模块文件：{error}") from error


def _require_submodule_stamps(root: Path, before: dict[str, tuple[int, str]]) -> None:
    if _submodule_stamps(root, tuple(before)) != before:
        raise ConfigError("验证期间候选子模块文件已变化，请核对依赖或检查命令后重试。")


def _validate(root: Path, base: str, candidate: str, *, compact: bool = False) -> None:
    with _checkout(root, candidate) as (checkout, submodule_files):
        _require_candidate(checkout, candidate, "HEAD")
        stamps = _submodule_stamps(checkout, submodule_files)
        started = time.monotonic()
        worktree_deps.prepare(checkout, require_ignored=True, compact=compact)
        elapsed = time.monotonic() - started
        print(f"依赖已就绪（{elapsed:.2f} 秒）。" if compact else f"交付依赖准备：{elapsed:.2f} 秒。")
        _require_candidate(checkout, candidate, "HEAD")
        _require_submodule_stamps(checkout, stamps)
        started = time.monotonic()
        ok, messages = run_guard(checkout, base)
        print(f"交付基线守卫：{time.monotonic() - started:.2f} 秒。")
        if not ok:
            raise ConfigError("\n".join(messages))
        config = load_config(checkout)
        if submodule_files:
            tracked = _run(checkout, "ls-files", "-z").split("\0")
            config = replace(config, staged_paths=tuple(sorted({path for path in (*tracked, *submodule_files) if path})))
        gate = "commit" if config.git_workflow.changed_checks else "ci"
        changed = candidate_snapshot.changed_paths(checkout, base, candidate) if gate == "commit" else None
        result = run_check(config, gate, command_paths=changed, record_evidence=False)
        print(render(result, compact=compact))
        if not result.ok:
            label = "本地交付" if gate == "commit" else " CI "
            raise ConfigError(f"待交付提交未通过{label}关卡。")
        _require_candidate(checkout, candidate, "HEAD")
        _require_submodule_stamps(checkout, stamps)


def _install(root: Path, policy: GitWorkflow, before: str, candidate: str) -> None:
    if not _ancestor(root, before, candidate):
        raise ConfigError(f"拒绝非快进更新本地 {policy.base}：候选 {candidate} 不包含原基准 {before}。")
    checked = _base_worktree(root, policy)
    if checked is None:
        _run(root, "update-ref", "-m", "vibe-engine: 本地交付", policy.base_ref, candidate, before)
    else:
        _clean(checked)
        if _branch(checked) != policy.base_ref or _sha(checked, "HEAD") != before:
            raise ConfigError("基准工作树已变化，请重试交付。")
        _run(checked, "-c", "submodule.recurse=false", "merge", "--no-squash", "--no-overwrite-ignore", "--ff-only", candidate)


def _merge_signature(root: Path, merge_head: Path) -> list[str | int | None]:
    state = merge_head.stat()
    return [state.st_dev, state.st_ino, state.st_mtime_ns, state.st_ctime_ns, merge_head.read_text(), _sha(root, "HEAD"), _branch(root)]


def _unmerged(root: Path, *paths: str) -> list[str]:
    return _run(root, "diff", "--name-only", "--diff-filter=U", "-z", "--", *paths).split("\0")[:-1]


def can_resolve_conflict(root: Path, path: Path) -> bool:
    if not (root / ".git").exists() or not path.is_relative_to(root):
        return False
    try:
        admin = Path(_run(root, "rev-parse", "--absolute-git-dir"))
        receipt = admin / "vibe-engine-finish-merge.json"
        merge_head = admin / "MERGE_HEAD"
        if not merge_head.exists():
            receipt.unlink(missing_ok=True)
            return False
        record = json.loads(receipt.read_text())
        relative = path.relative_to(root).as_posix()
        if record != _merge_signature(root, merge_head) or relative not in _unmerged(root, f":(literal){relative}"):
            return False
        _idle(root, allow_merge=True)
    except (OSError, ValueError, ConfigError):
        return False
    return True


def _merge_delivery_base(root: Path, base: str) -> None:
    try:
        _run(root, "-c", "submodule.recurse=false", "merge", "--no-squash", "--no-overwrite-ignore", "-m", "chore: 同步交付基准", base)
    except ConfigError as error:
        admin = Path(_run(root, "rev-parse", "--absolute-git-dir"))
        merge_head = admin / "MERGE_HEAD"
        if not merge_head.is_file() or merge_head.read_text().strip() != base:
            raise
        conflicts = _unmerged(root)
        if not conflicts:
            raise
        write_atomic(admin / "vibe-engine-finish-merge.json", json.dumps(_merge_signature(root, merge_head)), mode=0o600)
        files = "\n".join(f"  {shlex.quote(path)}" for path in conflicts)
        raise ConfigError(f"在 {root} 整合基准时出现冲突：\n{files}\n"
                          "解决后暂存冲突文件、运行 `git commit --no-edit`，再重试原 finish 命令。可用 `git merge --abort` 中止。") from error


def _integrate(root: Path, base: str, branch: str, policy: GitWorkflow) -> str:
    if not _ancestor(root, base, "HEAD"):
        _merge_delivery_base(root, base)
    if load_config(root).git_workflow != policy:
        raise ConfigError("整合后 Git 交付目标或模式已变化，请核对配置并重新交付。")
    candidate = _sha(root, "HEAD")
    if candidate is None or _branch(root) != branch:
        raise ConfigError("候选分支已变化，请重试。")
    if not _ancestor(root, base, candidate):
        raise ConfigError(f"整合没有将基准 {base} 纳入候选提交。请核对 Git 合并设置后重试。")
    return candidate


def _local_base(root: Path, policy: GitWorkflow, remote: str) -> tuple[str, str]:
    local = _sha(root, policy.base_ref)
    if local is None:
        raise ConfigError(f"本地尚无 {policy.base}，请先运行 `vibe-engine git sync`。")
    if _ancestor(root, remote, local):
        return local, local
    if not _ancestor(root, local, remote):
        raise ConfigError(f"{policy.base} 与远程已分叉，请先集成远程提交。")
    return local, remote


def _finish_local(root: Path, policy: GitWorkflow, branch: str, remote: str, push_url: str, *, compact: bool) -> str:
    with _operation(root):
        local, base = _local_base(root, policy, remote)
    candidate = _integrate(root, base, branch, policy)
    _validate(root, remote, candidate, compact=compact)
    with _operation(root):
        if _fetch(root, policy) != remote or _sha(root, policy.base_ref) != local:
            raise ConfigError("验证期间基准已变化，请重新运行 git finish 以整合并重验。")
        _require_candidate(root, candidate, branch)
        if candidate != local:
            _install(root, policy, local, candidate)
    print(f"本地 {policy.base} 已验证（{candidate}）。")
    if push_url and candidate != remote:
        _push_local(root, policy, PushUpdate(str(root), policy.remote, push_url, policy.base_ref, remote, candidate))
    return candidate


def _push_target(root: Path, policy: GitWorkflow) -> tuple[str, str, str]:
    push = _run(root, "remote", "get-url", "--push", "--all", "--", policy.remote).splitlines()
    if len(push) != 1:
        raise ConfigError("交付要求远程只有一个推送地址，请核对 Git remote 配置。")
    fetch = _run(root, "remote", "get-url", "--", policy.remote)
    if policy.mode == "pr":
        host, repository = _github_repo(push[0])
        if _github_repo(fetch)[1].casefold() != repository.casefold():
            raise ConfigError("远程的获取和推送地址指向不同仓库。请配置同仓库的 GitHub 远程。")
        return host, repository, push[0]
    if push[0] != fetch:
        raise ConfigError("local 交付要求获取和推送地址一致，以便向同一远程确认提交。")
    return "", "", fetch


def _push_local(root: Path, policy: GitWorkflow, update: PushUpdate) -> None:
    candidate = update.candidate
    try:
        if _push_target(root, policy)[2] != update.url:
            raise ConfigError("验证期间远程地址已变化，请重新交付。")
        _push(root, update)
        with _operation(root):
            actual = _fetch(root, policy)
    except ConfigError as error:
        raise ConfigError(f"本地交付已完成（{candidate}），推送未确认：{error}。核对远端后，可重试 `vibe-engine git finish --push`。") from error
    if actual != candidate:
        raise ConfigError(f"推送后远程已变化：预期 {candidate}，实际 {actual}。本地交付已完成（{candidate}）。")
    print(f"远程 {policy.remote}/{policy.base} 已确认（{candidate}）。")


def _open_pr(root: Path, repository: str, name: str, base: str) -> str:
    raw = _network(root, "gh", "pr", "list", "--repo", repository, "--state", "open", "--head", name,
                   "--limit", "100", "--json", "url,baseRefName,headRefName,isCrossRepository")
    try:
        rows = json.loads(raw)
    except ValueError as error:
        raise ConfigError("无法读取开放 PR 列表，已停止发布。") from error
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ConfigError("开放 PR 列表格式异常，已停止发布。")
    existing = ""
    for row in rows:
        if row.get("headRefName") != name or row.get("isCrossRepository") is not False:
            continue
        url = row.get("url")
        if not isinstance(url, str) or not url:
            raise ConfigError("开放 PR 缺少地址，已停止发布。")
        if row.get("baseRefName") != base:
            raise ConfigError(f"{name} 已有指向 {row.get('baseRefName')} 的开放 PR（{url}）。请核对目标后重试。")
        existing = url
    return existing


def _publish_pr(root: Path, policy: GitWorkflow, branch: str, feature: str, remote: str) -> str:
    if not shutil.which("gh"):
        raise ConfigError("创建 PR 需要安装并登录 GitHub CLI（gh）。")
    host, repository, _ = _push_target(root, policy)
    _network(root, "gh", "auth", "status", "--hostname", host)
    name = branch.removeprefix("refs/heads/")
    existing = _open_pr(root, repository, name, policy.base)
    _require_candidate(root, feature, branch)
    _network(root, "git", "push", "--", policy.remote, f"{feature}:{branch}")
    if existing:
        return existing
    title = _run(root, "log", "-1", "--format=%s", feature)
    body = _run(root, "log", "--reverse", "--format=- %s", f"{remote}..{feature}")
    return _network(root, "gh", "pr", "create", "--repo", repository, "--head", name, "--base", policy.base,
                   "--title", title, "--body", body)


def _finish_pr(root: Path, policy: GitWorkflow, branch: str, remote: str, push: bool, *, compact: bool) -> tuple[str, str]:
    if _ancestor(root, "HEAD", remote):
        raise ConfigError("当前功能分支没有待交付的提交。")
    feature = _integrate(root, remote, branch, policy)
    if _run(root, "rev-parse", f"{feature}^{{tree}}") == _run(root, "rev-parse", f"{remote}^{{tree}}"):
        raise ConfigError("当前功能分支没有待交付的内容。")
    _validate(root, remote, feature, compact=compact)
    with _operation(root):
        if _fetch(root, policy) != remote:
            raise ConfigError("验证期间远程基准已变化，请重新交付。")
    _require_candidate(root, feature, branch)
    if push:
        url = _publish_pr(root, policy, branch, feature, remote)
        print(url)
        return feature, url
    print("功能分支已验证。加 --push 可推送并创建或复用 PR。")
    return feature, ""


def finish(config: Config, push: bool, name: str | None = None, *, retarget: bool = False, compact: bool = False) -> int:
    origin, policy = _layout(config)
    root = worktree_tasks.lookup(origin, name) if name else origin
    if root is None:
        raise ConfigError(f"找不到受管任务 {name}。")
    _, task_policy = _layout(load_config(root))
    if policy != task_policy:
        raise ConfigError("任务与调用目录的 Git 工作流配置不同，请在任务目录核对交付目标。")
    admin = Path(_run(root, "rev-parse", "--absolute-git-dir"))
    with worktree_lock(admin):
        _clean(root)
        branch = _branch(root)
        short = branch.removeprefix("refs/heads/")
        if branch == policy.base_ref or (name and short != name):
            raise ConfigError("请在特性工作树执行，或在主目录指定已登记的特性分支。")
        with _operation(root):
            push_url = _push_target(root, policy)[2] if push else ""
            managed = worktree_tasks.check_target(root, short, policy, retarget=retarget)
            remote = _fetch(root, policy)
        if policy.mode == "local":
            sha, url = _finish_local(root, policy, branch, remote, push_url, compact=compact), ""
        else:
            sha, url = _finish_pr(root, policy, branch, remote, push, compact=compact)
        if managed and (url or policy.mode == "local"):
            with _operation(root):
                worktree_tasks.delivered(root, short, sha, policy, url)
    if managed and policy.mode == "local":
        with _operation(origin):
            worktree_tasks.reconcile(origin, policy, short)
    return 0


def cleanup(config: Config, name: str) -> int:
    root, policy = _layout(config)
    with _operation(root):
        return worktree_tasks.reconcile(root, policy, name)


@contextmanager
def _without_git_binding() -> Iterator[None]:
    previous = {key: os.environ.pop(key) for key in GIT_BINDING if key in os.environ}
    try:
        yield
    finally:
        os.environ.update(previous)


def pre_push(config: Config, remote_name: str, refs: str) -> int:
    policy = config.git_workflow
    if policy.mode == "off":
        return 0
    root, _ = _layout(config)
    lines = refs.splitlines()
    for line in lines:
        fields = line.split()
        if len(fields) != 4:
            raise ConfigError("无法读取 Git pre-push 的引用更新。")
        _, source, target, previous = fields
        if target != policy.base_ref:
            continue
        _require_push_update(root, policy, remote_name, previous, source)
        if len(lines) != 1 or not _reuse_push_validation(root, remote_name, fields):
            with _without_git_binding():
                _validate(root, previous, source)
    return 0


def _require_push_update(root: Path, policy: GitWorkflow, remote_name: str, previous: str, source: str) -> None:
    if remote_name != policy.remote:
        raise ConfigError(f"基准分支只允许推送到配置的远程 {policy.remote}。")
    if policy.mode == "pr":
        raise ConfigError(f"PR 模式禁止直接更新远程 {policy.base}。")
    if not _is_sha(source) or not _is_sha(previous) or not source.strip("0") or not previous.strip("0"):
        raise ConfigError("Git 工作流要求远程基准已存在，并禁止删除它。")
    if _sha(root, previous) is None:
        raise ConfigError(f"本地缺少远程旧提交 {previous}，请先运行 `vibe-engine git sync`。")
    if not _ancestor(root, previous, source):
        raise ConfigError("拒绝非快进推送基准分支。")
