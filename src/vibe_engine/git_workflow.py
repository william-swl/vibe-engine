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

from .messages import tr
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
        raise ConfigError(tr("Git workflow requires engine.toml at the worktree root."))
    policy = config.git_workflow
    if policy.mode == "off":
        raise ConfigError(tr("Git workflow is disabled. Set [git_workflow].mode in engine.toml."))
    _run(root, "check-ref-format", policy.base_ref)
    _run(root, "remote", "get-url", "--", policy.remote)
    return root, policy


def _fetch(root: Path, policy: GitWorkflow, *, timeout: float = NETWORK_TIMEOUT) -> str:
    _network(root, "git", "fetch", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules", "--", policy.remote,
             f"+{policy.base_ref}:{policy.remote_ref}", timeout=timeout)
    commit = _sha(root, policy.remote_ref)
    if commit is None:
        raise ConfigError(tr("Could not fetch {0}/{1}.").format(policy.remote, policy.base))
    return commit


def _clean(root: Path) -> None:
    _idle(root)
    if _run(root, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"):
        raise ConfigError(tr("Resolve uncommitted changes in {0} first.").format(root))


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
        state = tr("ahead") if ahead else tr("diverged")
        raise ConfigError(tr("Local {0} is {1} (local {2}, remote {3}). Resolve local commits first.").format(policy.base, state, local, remote))
    checked = _base_worktree(root, policy)
    if checked is None:
        if local is None:
            _run(root, "branch", "--", policy.base, remote)
        else:
            _run(root, "update-ref", "-m", "vibe-engine: sync base", policy.base_ref, remote, local)
    else:
        _clean(checked)
        if _branch(checked) != policy.base_ref or _sha(checked, "HEAD") != local:
            raise ConfigError(tr("Base worktree changed. Sync again."))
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
        print(tr("Synced {0} to {1}/{2} ({3}).").format(policy.base, policy.remote, policy.base, remote))
    else:
        print(tr("Refreshed {0}/{1} ({2}). Kept local {3} ({4}) ahead.").format(policy.remote, policy.base, remote, policy.base, base))
    return 0


def _start_policy(root: Path, base: str, remote: str, previous: GitWorkflow) -> GitWorkflow:
    text = _run(root, "show", f"{base}:{CONFIG_NAME}")
    policy = parse_config(text, root, reader_at(base)).git_workflow
    if policy.mode == "off" or (policy.remote, policy.base) != (previous.remote, previous.base):
        raise ConfigError(tr("Workflow disabled or target changed on the base. Review settings and retry."))
    if policy.mode == "pr" and base != remote:
        raise ConfigError(tr("Base switched to PR mode. Resolve local commits ahead of the remote."))
    return policy


def start(config: Config, name: str, destination: Path | None = None, *, compact: bool = False) -> int:
    root, policy = _layout(config)
    ref = f"refs/heads/{name}"
    _run(root, "check-ref-format", ref)
    if name.startswith("-") or ref == policy.base_ref:
        raise ConfigError(tr("Provide a valid feature branch name."))
    with _operation(root):
        remote = _fetch(root, policy)
        base = _sync_base(root, policy, remote)
        policy = _start_policy(root, base, remote, policy)
        worktree_tasks.reconcile(root, policy)
        path = worktree_tasks.create(root, name, destination, base, policy)
    print(tr("{0} worktree: {1}\nEnter worktree: cd {2}").format(name, path, shlex.quote(str(path))), flush=True)
    started = time.monotonic()
    worktree_deps.prepare(path, require_ignored=True, compact=compact)
    if compact:
        print(tr("Dependencies ready ({0:.2f}s).").format(time.monotonic() - started))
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
        raise ConfigError(tr("On {0}. Run vibe-engine git start BRANCH first.").format(policy.base))
    head = _sha(root, "HEAD")
    if head is None:
        raise ConfigError(tr("No commits on the current branch."))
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
        raise ConfigError(tr("Git preparation timed out. Retry."))
    remote = _fetch(root, policy, timeout=min(NETWORK_TIMEOUT, remaining))
    if not _ancestor(root, remote, head):
        raise ConfigError(tr("Current branch lacks {0}/{1} ({2}). Integrate the base or start from it.").format(policy.remote, policy.base, remote))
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
                raise ConfigError(tr("Cannot check out the entire candidate: ") + reset.stderr.strip())
            yield checkout, candidate_snapshot.materialize_submodules(root, checkout, commit)
        finally:
            _run(root, "worktree", "remove", "--force", str(checkout))


def _require_candidate(root: Path, candidate: str, branch: str) -> None:
    if _sha(root, "HEAD") != candidate or _run(root, "rev-parse", "--symbolic-full-name", "HEAD") != branch:
        raise ConfigError(tr("Candidate commit or branch changed during verification. Retry."))
    _clean(root)


def _file_stamp(path: Path) -> tuple[int, str]:
    mode = path.lstat().st_mode
    if stat.S_ISLNK(mode):
        return mode, str(path.readlink())
    if not stat.S_ISREG(mode):
        raise ConfigError(tr("Submodule file type changed: {0}").format(path))
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return mode, digest.hexdigest()


def _submodule_stamps(root: Path, files: tuple[str, ...]) -> dict[str, tuple[int, str]]:
    try:
        return {file: _file_stamp(root / file) for file in files}
    except OSError as error:
        raise ConfigError(tr("Cannot validate submodule file: {0}").format(error)) from error


def _require_submodule_stamps(root: Path, before: dict[str, tuple[int, str]]) -> None:
    if _submodule_stamps(root, tuple(before)) != before:
        raise ConfigError(tr("Candidate submodule changed during checks. Review dependencies or commands."))


def _validate(root: Path, base: str, candidate: str, *, compact: bool = False) -> None:
    with _checkout(root, candidate) as (checkout, submodule_files):
        _require_candidate(checkout, candidate, "HEAD")
        stamps = _submodule_stamps(checkout, submodule_files)
        started = time.monotonic()
        worktree_deps.prepare(checkout, require_ignored=True, compact=compact)
        elapsed = time.monotonic() - started
        print(tr("Dependencies ready ({0:.2f}s).").format(elapsed) if compact else tr("Delivery dependency setup: {0:.2f}s.").format(elapsed))
        _require_candidate(checkout, candidate, "HEAD")
        _require_submodule_stamps(checkout, stamps)
        started = time.monotonic()
        ok, messages = run_guard(checkout, base)
        print(tr("Delivery baseline guard: {0:.2f}s.").format(time.monotonic() - started))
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
            label = tr("local delivery") if gate == "commit" else " CI "
            raise ConfigError(tr("Candidate failed the {0} gate.").format(label))
        _require_candidate(checkout, candidate, "HEAD")
        _require_submodule_stamps(checkout, stamps)


def _install(root: Path, policy: GitWorkflow, before: str, candidate: str) -> None:
    if not _ancestor(root, before, candidate):
        raise ConfigError(tr("Refusing non-fast-forward update to {0}. Candidate {1} lacks base {2}.").format(policy.base, candidate, before))
    checked = _base_worktree(root, policy)
    if checked is None:
        _run(root, "update-ref", "-m", "vibe-engine: local delivery", policy.base_ref, candidate, before)
    else:
        _clean(checked)
        if _branch(checked) != policy.base_ref or _sha(checked, "HEAD") != before:
            raise ConfigError(tr("Base worktree changed. Retry delivery."))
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
        _run(root, "-c", "submodule.recurse=false", "merge", "--no-squash", "--no-overwrite-ignore", "-m", "chore: sync delivery base", base)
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
        raise ConfigError(tr("Conflict integrating the base in {0}:\n{1}\nStage resolved files, run git commit --no-edit and retry finish, or run git merge --abort.").format(root, files)) from error


def _integrate(root: Path, base: str, branch: str, policy: GitWorkflow) -> str:
    if not _ancestor(root, base, "HEAD"):
        _merge_delivery_base(root, base)
    if load_config(root).git_workflow != policy:
        raise ConfigError(tr("Delivery target or mode changed after integration. Check configuration and retry."))
    candidate = _sha(root, "HEAD")
    if candidate is None or _branch(root) != branch:
        raise ConfigError(tr("Candidate branch changed. Retry."))
    if not _ancestor(root, base, candidate):
        raise ConfigError(tr("Base {0} missing from candidate. Review merge settings and retry.").format(base))
    return candidate


def _local_base(root: Path, policy: GitWorkflow, remote: str) -> tuple[str, str]:
    local = _sha(root, policy.base_ref)
    if local is None:
        raise ConfigError(tr("Missing local {0}. Run vibe-engine git sync.").format(policy.base))
    if _ancestor(root, remote, local):
        return local, local
    if not _ancestor(root, local, remote):
        raise ConfigError(tr("{0} diverged. Integrate remote commits first.").format(policy.base))
    return local, remote


def _finish_local(root: Path, policy: GitWorkflow, branch: str, remote: str, push_url: str, *, compact: bool) -> str:
    with _operation(root):
        local, base = _local_base(root, policy, remote)
    candidate = _integrate(root, base, branch, policy)
    _validate(root, remote, candidate, compact=compact)
    with _operation(root):
        if _fetch(root, policy) != remote or _sha(root, policy.base_ref) != local:
            raise ConfigError(tr("Base changed during validation. Run git finish again."))
        _require_candidate(root, candidate, branch)
        if candidate != local:
            _install(root, policy, local, candidate)
    print(tr("Verified local {0} ({1}).").format(policy.base, candidate))
    if push_url and candidate != remote:
        _push_local(root, policy, PushUpdate(str(root), policy.remote, push_url, policy.base_ref, remote, candidate))
    return candidate


def _push_target(root: Path, policy: GitWorkflow) -> tuple[str, str, str]:
    push = _run(root, "remote", "get-url", "--push", "--all", "--", policy.remote).splitlines()
    if len(push) != 1:
        raise ConfigError(tr("Configure exactly one push URL for delivery."))
    fetch = _run(root, "remote", "get-url", "--", policy.remote)
    if policy.mode == "pr":
        host, repository = _github_repo(push[0])
        if _github_repo(fetch)[1].casefold() != repository.casefold():
            raise ConfigError(tr("Fetch and push URLs must point to the same GitHub repository."))
        return host, repository, push[0]
    if push[0] != fetch:
        raise ConfigError(tr("Local delivery requires identical fetch and push URLs."))
    return "", "", fetch


def _push_local(root: Path, policy: GitWorkflow, update: PushUpdate) -> None:
    candidate = update.candidate
    try:
        if _push_target(root, policy)[2] != update.url:
            raise ConfigError(tr("Remote URL changed during verification. Retry delivery."))
        _push(root, update)
        with _operation(root):
            actual = _fetch(root, policy)
    except ConfigError as error:
        raise ConfigError(tr("Local delivery succeeded ({0}). Push unconfirmed: {1}. Check the remote and retry vibe-engine git finish --push.").format(candidate, error)) from error
    if actual != candidate:
        raise ConfigError(tr("Remote changed after push. Expected {0}, found {1}. Local delivery complete ({2}).").format(candidate, actual, candidate))
    print(tr("Confirmed {0}/{1} ({2}).").format(policy.remote, policy.base, candidate))


def _open_pr(root: Path, repository: str, name: str, base: str) -> str:
    raw = _network(root, "gh", "pr", "list", "--repo", repository, "--state", "open", "--head", name,
                   "--limit", "100", "--json", "url,baseRefName,headRefName,isCrossRepository")
    try:
        rows = json.loads(raw)
    except ValueError as error:
        raise ConfigError(tr("Cannot read open PRs. Publication stopped.")) from error
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ConfigError(tr("Invalid open PR list. Publication stopped."))
    existing = ""
    for row in rows:
        if row.get("headRefName") != name or row.get("isCrossRepository") is not False:
            continue
        url = row.get("url")
        if not isinstance(url, str) or not url:
            raise ConfigError(tr("Open PR lacks a URL. Publication stopped."))
        if row.get("baseRefName") != base:
            raise ConfigError(tr("{0} has an open PR targeting {1} ({2}). Check the target.").format(name, row.get('baseRefName'), url))
        existing = url
    return existing


def _publish_pr(root: Path, policy: GitWorkflow, branch: str, feature: str, remote: str) -> str:
    if not shutil.which("gh"):
        raise ConfigError(tr("Install and authenticate GitHub CLI (gh) to open PRs."))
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
        raise ConfigError(tr("No commits to deliver on this feature branch."))
    feature = _integrate(root, remote, branch, policy)
    if _run(root, "rev-parse", f"{feature}^{{tree}}") == _run(root, "rev-parse", f"{remote}^{{tree}}"):
        raise ConfigError(tr("No changes to deliver on this feature branch."))
    _validate(root, remote, feature, compact=compact)
    with _operation(root):
        if _fetch(root, policy) != remote:
            raise ConfigError(tr("Remote base changed during verification. Retry delivery."))
    _require_candidate(root, feature, branch)
    if push:
        url = _publish_pr(root, policy, branch, feature, remote)
        print(url)
        return feature, url
    print(tr("Verified feature branch. Use --push to push and open or reuse a PR."))
    return feature, ""


def finish(config: Config, push: bool, name: str | None = None, *, retarget: bool = False, compact: bool = False) -> int:
    origin, policy = _layout(config)
    root = worktree_tasks.lookup(origin, name) if name else origin
    if root is None:
        raise ConfigError(tr("Managed task not found: {0}.").format(name))
    _, task_policy = _layout(load_config(root))
    if policy != task_policy:
        raise ConfigError(tr("Workflow settings differ. Review the target in the task directory."))
    admin = Path(_run(root, "rev-parse", "--absolute-git-dir"))
    with worktree_lock(admin):
        _clean(root)
        branch = _branch(root)
        short = branch.removeprefix("refs/heads/")
        if branch == policy.base_ref or (name and short != name):
            raise ConfigError(tr("Run in a feature worktree or specify a registered branch from the main directory."))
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
            raise ConfigError(tr("Cannot read Git pre-push updates."))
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
        raise ConfigError(tr("Only the configured remote {0} can receive base pushes.").format(policy.remote))
    if policy.mode == "pr":
        raise ConfigError(tr("PR mode forbids direct updates to remote {0}.").format(policy.base))
    if not _is_sha(source) or not _is_sha(previous) or not source.strip("0") or not previous.strip("0"):
        raise ConfigError(tr("The remote base must exist and cannot be deleted."))
    if _sha(root, previous) is None:
        raise ConfigError(tr("Missing previous remote commit {0}. Run vibe-engine git sync.").format(previous))
    if not _ancestor(root, previous, source):
        raise ConfigError(tr("Refusing a non-fast-forward push to the base branch."))
