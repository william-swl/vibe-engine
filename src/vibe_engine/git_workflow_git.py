from __future__ import annotations

import re
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from .config import ConfigError
from .files import git
from .install_state import locked
from .runner import command_env

NETWORK_TIMEOUT = 30


@contextmanager
def worktree_lock(admin: Path) -> Iterator[None]:
    directory = admin / "vibe-engine-operation"
    try:
        directory.mkdir(exist_ok=True)
        with locked(directory):
            yield
    except OSError as error:
        raise ConfigError(f"工作树操作失败：{error}") from error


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


def _branch(root: Path) -> str:
    result = git(root, "symbolic-ref", "--quiet", "HEAD")
    if result.returncode:
        raise ConfigError("当前没有检出分支。请先检出命名分支。")
    return result.stdout.strip()


def _idle(root: Path, *, allow_merge: bool = False) -> None:
    for operation in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply", "rebase-merge", "sequencer", "BISECT_START"):
        if allow_merge and operation == "MERGE_HEAD":
            continue
        if (root / _run(root, "rev-parse", "--git-path", operation)).exists():
            raise ConfigError(f"{root} 有尚未结束的 Git 操作（{operation}）。")


def _is_sha(value: str) -> bool:
    return len(value) in (40, 64) and all(character in "0123456789abcdef" for character in value)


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
