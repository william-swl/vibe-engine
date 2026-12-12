from __future__ import annotations

import json
import os
import re
import secrets
import socket
import subprocess
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple
from urllib.parse import urlsplit

from .messages import tr
from .config import ConfigError
from .files import git
from .install_state import locked
from .runner import command_env

NETWORK_TIMEOUT = 30
_PUSH_PROOF_FD = "VIBE_ENGINE_PUSH_PROOF_FD"
_PUSH_PROOF_LIMIT = 16384


class PushUpdate(NamedTuple):
    root: str
    remote: str
    url: str
    target: str
    previous: str
    candidate: str


@contextmanager
def _push_proof(update: PushUpdate) -> Iterator[tuple[dict[str, str], tuple[int, ...]]]:
    env: dict[str, str] = {}
    fds: tuple[int, ...] = ()
    with ExitStack() as stack:
        try:
            folder = stack.enter_context(TemporaryDirectory(prefix="vibe-engine-push-"))
            sender, receiver = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
            stack.enter_context(sender)
            stack.enter_context(receiver)
            trace = str(Path(folder) / "trace.jsonl")
            scope = secrets.token_hex(16)
            sender.send(json.dumps([update, scope, trace]).encode())
            fds = (receiver.fileno(),)
            env = {_PUSH_PROOF_FD: str(fds[0]), "GIT_TRACE2_PARENT_SID": scope, "GIT_TRACE2_EVENT": trace}
        except OSError:
            pass
        yield env, fds


def _is_push_process(push_pid: int) -> bool:
    pid = os.getppid()
    while pid > 1:
        if pid == push_pid:
            return True
        result = subprocess.run(("ps", "-o", "ppid=,comm=", "-p", str(pid)), capture_output=True,
                                text=True, errors="replace", timeout=1, check=False)
        parent, command = result.stdout.strip().split(maxsplit=1)
        if result.returncode or Path(command).name == "git":
            return False
        pid = int(parent)
    return False


def _traced_hook(trace: str, scope: str, remote: str, url: str) -> bool:
    sid = os.environ.get("GIT_TRACE2_PARENT_SID", "")
    match = re.fullmatch(re.escape(scope) + r"/[^/]+-P([0-9a-fA-F]+)", sid)
    if match is None or not _is_push_process(int(match[1], 16)):
        return False
    with Path(trace).open(encoding="utf-8") as stream:
        for line in stream:
            event = json.loads(line)
            if not isinstance(event, dict):
                continue
            identity = event.get("sid"), event.get("event"), event.get("hook_name")
            argv = event.get("argv")
            if identity == (sid, "child_start", "pre-push") and isinstance(argv, list) and argv[1:] == [remote, url]:
                return True
    return False


def _reuse_push_validation(root: Path, remote: str, update: list[str]) -> bool:
    try:
        fd = int(os.environ.get(_PUSH_PROOF_FD, "-1"))
        if fd < 3:
            return False
        with socket.fromfd(fd, socket.AF_UNIX, socket.SOCK_DGRAM) as proof:
            if proof.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_DGRAM:
                return False
            payload = proof.recv(_PUSH_PROOF_LIMIT, socket.MSG_PEEK | socket.MSG_DONTWAIT)
            (directory, name, url, target, previous, candidate), scope, trace = json.loads(payload)
            if (str(root), remote, update) != (directory, name, [candidate, candidate, target, previous]):
                return False
            if _traced_hook(trace, scope, remote, url):
                return proof.recv(_PUSH_PROOF_LIMIT, socket.MSG_DONTWAIT) == payload
    except (OSError, ValueError, TypeError, OverflowError, subprocess.TimeoutExpired):
        pass
    return False


def _push(root: Path, update: PushUpdate) -> None:
    with _push_proof(update) as (env, fds):
        _network(root, "git", "push", "--", update.remote, f"{update.candidate}:{update.target}",
                 timeout=600, extra_env=env, pass_fds=fds)


@contextmanager
def worktree_lock(admin: Path) -> Iterator[None]:
    directory = admin / "vibe-engine-operation"
    try:
        directory.mkdir(exist_ok=True)
        with locked(directory):
            yield
    except OSError as error:
        raise ConfigError(tr("Worktree operation failed: {0}").format(error)) from error


def _run(root: Path, *args: str) -> str:
    result = git(root, *args)
    if result.returncode:
        raise ConfigError(result.stderr.strip() or tr("Git operation failed: {0}").format(args[0]))
    return result.stdout.rstrip("\n")


def _network(root: Path, *args: str, timeout: float = NETWORK_TIMEOUT, extra_env: dict[str, str] | None = None,
             pass_fds: tuple[int, ...] = ()) -> str:
    env = command_env({"GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"})
    env.pop(_PUSH_PROOF_FD, None)
    env.update(extra_env or {})
    try:
        result = subprocess.run(args, cwd=root, env=env, pass_fds=pass_fds,
                                capture_output=True, text=True, errors="replace", timeout=timeout, check=False)
    except subprocess.TimeoutExpired as error:
        raise ConfigError(tr("{0} timed out. Check the remote before retrying.").format(args[0])) from error
    except OSError as error:
        raise ConfigError(tr("Cannot start {0}: {1}").format(args[0], error)) from error
    if result.returncode:
        raise ConfigError(result.stderr.strip() or tr("{0} failed.").format(args[0]))
    return result.stdout.strip()


def _sha(root: Path, ref: str) -> str | None:
    result = git(root, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}")
    if result.returncode == 1:
        return None
    if result.returncode:
        raise ConfigError(result.stderr.strip() or tr("Cannot read commit {0}.").format(ref))
    return result.stdout.strip()


def _ancestor(root: Path, older: str, newer: str) -> bool:
    result = git(root, "merge-base", "--is-ancestor", older, newer)
    if result.returncode not in (0, 1):
        raise ConfigError(result.stderr.strip() or tr("Cannot compare Git history."))
    return result.returncode == 0


def _branch(root: Path) -> str:
    result = git(root, "symbolic-ref", "--quiet", "HEAD")
    if result.returncode:
        raise ConfigError(tr("Check out a named branch first."))
    return result.stdout.strip()


def _idle(root: Path, *, allow_merge: bool = False) -> None:
    for operation in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply", "rebase-merge", "sequencer", "BISECT_START"):
        if allow_merge and operation == "MERGE_HEAD":
            continue
        if (root / _run(root, "rev-parse", "--git-path", operation)).exists():
            raise ConfigError(tr("Unfinished Git operation in {0} ({1}).").format(root, operation))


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
        raise ConfigError(tr("Unrecognized PR remote URL.")) from error
    path = path.removesuffix("/").removesuffix(".git")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", host) or not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", path):
        raise ConfigError(tr("PR mode requires an HTTPS or SSH GitHub remote."))
    return host, f"{host}/{path}"
