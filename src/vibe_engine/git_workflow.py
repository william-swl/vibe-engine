from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from .agents import PREPARE_TIMEOUT
from .config import Config, ConfigError, GitWorkflow, load_config
from .files import git, write_atomic
from .guard import run_guard
from .install_state import locked
from .report import render
from .runner import command_env, run_check

NETWORK_TIMEOUT = 30
PREPARE_BUDGET = PREPARE_TIMEOUT - 5


def _run(root: Path, *args: str) -> str:
    result = git(root, *args)
    if result.returncode:
        raise ConfigError(result.stderr.strip() or f"Git 操作失败：{args[0]}")
    return result.stdout.rstrip("\n")


def _network(root: Path, *args: str, timeout: float = NETWORK_TIMEOUT) -> str:
    try:
        result = subprocess.run(args, cwd=root, env=command_env({"GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"}),
                                capture_output=True, text=True, errors="replace", timeout=timeout, check=False)
    except subprocess.TimeoutExpired as error:
        raise ConfigError(f"{args[0]} 网络操作超时，请核对远端状态后重试。") from error
    except OSError as error:
        raise ConfigError(f"无法启动 {args[0]}：{error}") from error
    if result.returncode:
        raise ConfigError(result.stderr.strip() or f"{args[0]} 操作失败。")
    return result.stdout.strip()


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


def _sha(root: Path, ref: str) -> str | None:
    result = git(root, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}")
    if result.returncode == 1:
        return None
    if result.returncode:
        raise ConfigError(result.stderr.strip() or f"无法读取提交 {ref}。")
    return result.stdout.strip()


def _ancestor(root: Path, older: str, newer: str) -> bool:
    result = git(root, "merge-base", "--is-ancestor", older, newer)
    if result.returncode not in (0, 1):
        raise ConfigError(result.stderr.strip() or "无法比较 Git 历史。")
    return result.returncode == 0


def _fetch(root: Path, policy: GitWorkflow, *, timeout: float = NETWORK_TIMEOUT) -> str:
    _network(root, "git", "fetch", "--no-tags", "--no-write-fetch-head", "--", policy.remote,
             f"+{policy.base_ref}:{policy.remote_ref}", timeout=timeout)
    commit = _sha(root, policy.remote_ref)
    if commit is None:
        raise ConfigError(f"没有取得 {policy.remote}/{policy.base}。")
    return commit


def _branch(root: Path) -> str:
    result = git(root, "symbolic-ref", "--quiet", "HEAD")
    if result.returncode:
        raise ConfigError("当前没有检出分支。请先检出命名分支。")
    return result.stdout.strip()


def _idle(root: Path) -> None:
    for operation in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply", "rebase-merge", "sequencer", "BISECT_START"):
        if (root / _run(root, "rev-parse", "--git-path", operation)).exists():
            raise ConfigError(f"{root} 有尚未结束的 Git 操作（{operation}）。")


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


def _sync_base(root: Path, policy: GitWorkflow, remote: str, *, other_worktree: bool = True) -> None:
    local = _sha(root, policy.base_ref)
    if local == remote:
        return
    if local and not _ancestor(root, local, remote):
        state = "领先" if _ancestor(root, remote, local) else "已分叉"
        raise ConfigError(f"本地 {policy.base} {state}：本地 {local}，远程 {remote}。请先处理本地提交。")
    checked = _base_worktree(root, policy)
    if checked is None:
        if local is None:
            _run(root, "branch", "--", policy.base, remote)
        else:
            _run(root, "update-ref", "-m", "vibe-engine: 同步基准", policy.base_ref, remote, local)
    elif checked == root or other_worktree:
        _clean(checked)
        if _branch(checked) != policy.base_ref or _sha(checked, "HEAD") != local:
            raise ConfigError("基准工作树已变化，请重新同步。")
        _run(checked, "merge", "--ff-only", remote)
    else:
        print(f"已刷新远程基准。{checked} 中的 {policy.base} 可用 `vibe-engine git sync` 更新。")


@contextmanager
def _operation(root: Path, *, deadline: float = 0) -> Iterator[None]:
    common = Path(_run(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    with locked(common, deadline=deadline):
        yield


def sync(config: Config) -> int:
    root, policy = _layout(config)
    with _operation(root):
        remote = _fetch(root, policy)
        _sync_base(root, policy, remote)
    print(f"已同步 {policy.base} 到 {policy.remote}/{policy.base}（{remote}）。")
    return 0


def start(config: Config, name: str) -> int:
    root, policy = _layout(config)
    ref = f"refs/heads/{name}"
    _run(root, "check-ref-format", ref)
    if name.startswith("-") or ref == policy.base_ref:
        raise ConfigError("请指定有效的功能分支名。")
    with _operation(root):
        _clean(root)
        if _sha(root, ref) is not None:
            raise ConfigError(f"分支 {name} 已存在。")
        remote = _fetch(root, policy)
        _sync_base(root, policy, remote, other_worktree=False)
        _run(root, "switch", "--no-track", "-c", name, remote)
    print(f"已从 {policy.remote}/{policy.base}（{remote}）创建 {name}。")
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


def _is_sha(value: str) -> bool:
    return len(value) in (40, 64) and all(character in "0123456789abcdef" for character in value)


@contextmanager
def _checkout(root: Path, commit: str) -> Iterator[Path]:
    with TemporaryDirectory(prefix="vibe-engine-git-") as folder:
        checkout = Path(folder).resolve() / "candidate"
        _run(root, "worktree", "add", "--detach", str(checkout), commit)
        try:
            yield checkout
        finally:
            _run(root, "worktree", "remove", "--force", str(checkout))


def _validate(root: Path, base: str) -> None:
    head = _sha(root, "HEAD")
    ok, messages = run_guard(root, base)
    if not ok:
        raise ConfigError("\n".join(messages))
    result = run_check(load_config(root), "ci")
    print(render(result))
    if not result.ok:
        raise ConfigError("待交付提交未通过 CI 关卡。")
    if _sha(root, "HEAD") != head:
        raise ConfigError("检查期间候选提交已变化。")
    _clean(root)


def _install(root: Path, policy: GitWorkflow, before: str, candidate: str) -> None:
    checked = _base_worktree(root, policy)
    if checked is None:
        _run(root, "update-ref", "-m", "vibe-engine: 本地交付", policy.base_ref, candidate, before)
    else:
        _clean(checked)
        if _branch(checked) != policy.base_ref or _sha(checked, "HEAD") != before:
            raise ConfigError("基准工作树已变化，请重试交付。")
        _run(checked, "merge", "--ff-only", candidate)


def _finish_local(root: Path, policy: GitWorkflow, feature: str, remote: str, push: bool) -> None:
    local = _sha(root, policy.base_ref)
    if local is None:
        raise ConfigError(f"本地尚无 {policy.base}，请先运行 `vibe-engine git sync`。")
    if not _ancestor(root, remote, local) and not _ancestor(root, local, remote):
        raise ConfigError(f"{policy.base} 与远程已分叉：本地 {local}，远程 {remote}。请先集成远程提交后重试。")
    checked = _base_worktree(root, policy)
    if checked is not None:
        _clean(checked)
    base = local if _ancestor(root, remote, local) else remote
    with _checkout(root, base) as checkout:
        if not _ancestor(root, feature, base):
            _run(checkout, "merge", "-m", "feat: 合并功能分支", feature)
        candidate = _sha(checkout, "HEAD")
        if candidate is None:
            raise ConfigError("没有生成候选提交。")
        _validate(checkout, remote)
        if _sha(root, policy.base_ref) != local:
            raise ConfigError("检查期间本地基准已变化，请重试。")
        if candidate != local:
            _install(root, policy, local, candidate)
    print(f"本地 {policy.base} 已验证（{candidate}）。")
    if push and candidate != remote:
        _push_local(root, policy, candidate)


def _push_local(root: Path, policy: GitWorkflow, candidate: str) -> None:
    try:
        _network(root, "git", "push", "--", policy.remote, f"{candidate}:{policy.base_ref}", timeout=600)
    except ConfigError as error:
        raise ConfigError(f"本地交付已完成（{candidate}），推送未确认：{error}。核对远端后，可重试 `vibe-engine git finish --push`。") from error
    actual = _fetch(root, policy)
    if actual != candidate:
        raise ConfigError(f"推送后远程已变化：预期 {candidate}，实际 {actual}。")
    print(f"远程 {policy.remote}/{policy.base} 已确认（{candidate}）。")


def _github_repo(url: str) -> tuple[str, str]:
    try:
        if "://" in url:
            parsed = urlsplit(url)
            host, path = parsed.hostname or "", parsed.path.lstrip("/")
        else:
            match = re.fullmatch(r"(?:[^@/:]+@)?([^/:]+):([^:]+)", url)
            host, path = match.groups() if match else ("", "")
    except ValueError as error:
        raise ConfigError("无法识别 PR 远程地址。") from error
    path = path.removesuffix("/").removesuffix(".git")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", host) or not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", path):
        raise ConfigError("PR 模式需要可识别为 GitHub 仓库的 HTTPS 或 SSH 远程。")
    return host, f"{host}/{path}"


def _finish_pr(root: Path, policy: GitWorkflow, branch: str, feature: str, remote: str, push: bool) -> None:
    if branch == policy.base_ref or feature == remote or not _ancestor(root, remote, feature):
        raise ConfigError(f"PR 功能分支必须包含当前远程基准 {remote}，并有待交付的提交。")
    with _checkout(root, feature) as checkout:
        _validate(checkout, remote)
    if not push:
        print("功能分支已验证。加 --push 可推送并创建或复用 PR。")
        return
    if not shutil.which("gh"):
        raise ConfigError("创建 PR 需要安装并登录 GitHub CLI（gh）。")
    url = _run(root, "remote", "get-url", "--push", "--", policy.remote)
    fetch_url = _run(root, "remote", "get-url", "--", policy.remote)
    host, repository = _github_repo(url)
    if _github_repo(fetch_url)[1].casefold() != repository.casefold():
        raise ConfigError("远程的获取和推送地址指向不同仓库。请配置同仓库的 GitHub 远程。")
    _network(root, "gh", "auth", "status", "--hostname", host)
    name = branch.removeprefix("refs/heads/")
    _network(root, "git", "push", "--", policy.remote, f"{feature}:{branch}")
    existing = _network(root, "gh", "pr", "list", "--repo", repository, "--head", name, "--base", policy.base,
                        "--json", "url,isCrossRepository", "--jq", ".[] | select(.isCrossRepository == false) | .url")
    if existing:
        print(existing)
        return
    title = _run(root, "log", "-1", "--format=%s", feature)
    body = _run(root, "log", "--reverse", "--format=- %s", f"{remote}..{feature}")
    print(_network(root, "gh", "pr", "create", "--repo", repository, "--head", name, "--base", policy.base,
                   "--title", title, "--body", body))


def finish(config: Config, push: bool) -> int:
    root, policy = _layout(config)
    with _operation(root):
        _clean(root)
        branch = _branch(root)
        feature = _sha(root, "HEAD")
        if feature is None:
            raise ConfigError("当前分支没有可交付的提交。")
        remote = _fetch(root, policy)
        if policy.mode == "local":
            _finish_local(root, policy, feature, remote, push)
        else:
            _finish_pr(root, policy, branch, feature, remote, push)
    return 0


def pre_push(config: Config, remote_name: str, refs: str) -> int:
    policy = config.git_workflow
    if policy.mode == "off":
        return 0
    root, _ = _layout(config)
    for line in refs.splitlines():
        fields = line.split()
        if len(fields) != 4:
            raise ConfigError("无法读取 Git pre-push 的引用更新。")
        _, source, target, previous = fields
        if target != policy.base_ref:
            continue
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
        with _checkout(root, source) as checkout:
            _validate(checkout, previous)
    return 0
