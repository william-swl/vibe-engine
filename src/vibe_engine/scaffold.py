from __future__ import annotations

import json
import os
import re
import shlex
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path

from . import (
    __version__,
    baseline,
    codex_status,
    detect,
    development_plans,
    engine_dir,
    gitignore,
    install_state,
    onboarding,
)
from . import agents as agents_mod
from .checks import mypy, tsc
from .config import BASELINE_NAME, CONFIG_NAME, Config, ConfigError, load_config, parse_config
from .files import discover, git, write_atomic

TEMPLATES = Path(__file__).parent / "templates"
HOOK_COMMAND = agents_mod.BARE_COMMAND
SPEC_MARKER = "__INSTALL_SPEC__"
def template_skill(name: str) -> str:
    return f"skills/{name}/SKILL.md"


GIT_HOOK = "#!/bin/sh\nexec vibe-engine check --gate commit\n"
PRE_PUSH_HOOK = '#!/bin/sh\nexec vibe-engine git pre-push -- "$@"\n'
PRE_COMMIT_SNIPPET = """  - repo: local
    hooks:
      - id: vibe-engine
        name: vibe-engine check
        entry: vibe-engine check --gate commit
        language: system
        pass_filenames: false
        always_run: true"""


PROFILES = ("minimal", "balanced", "strict")
PROFILE_VALUES = {
    "minimal": {"comment_ban": "false", "no_suppression": "false", "docstrings": '"allow"', "extend_select": "[]", "severity": '"warning"'},
    "balanced": {"comment_ban": "false", "no_suppression": "true", "docstrings": '"allow"', "extend_select": "[]", "severity": '"info"'},
    "strict": {"import_cycles": '"on"', "comment_ban": "true", "no_suppression": "true", "docstrings": '"public"', "extend_select": '["SIM", "UP"]', "severity": '"style"'},
}


def _template(name: str) -> str:
    return (TEMPLATES / name).read_text(encoding="utf-8")


def render_config(profile: str) -> str:
    text = _template("engine.toml")
    for key, value in PROFILE_VALUES[profile].items():
        text, count = re.subn(rf"^{key} = .*$", f"{key} = {value}", text, flags=re.MULTILINE)
        if count != 1:
            raise ValueError(f"模板里找不到 {key}")
    return text


def _create(path: Path, content: str, root: Path, overwrite: bool = False) -> str:
    rel = path.relative_to(root).as_posix()
    if path.exists() and not overwrite:
        return f"保留已有 {rel}"
    existed = path.exists()
    write_atomic(path, content)
    return f"{'更新' if existed else '创建'} {rel}"


def _commit_gate(root: Path, state: install_state.InstallState) -> list[str]:
    framework = root / ".pre-commit-config.yaml"
    if framework.exists():
        if onboarding.framework_commit(framework):
            return ["提交关卡：.pre-commit-config.yaml 里已接入"]
        return ["提交关卡：本仓用 pre-commit 框架，请把下面这段加进 .pre-commit-config.yaml 的 repos：", PRE_COMMIT_SNIPPET]
    if not (root / ".git").exists():
        return [*_shared_hook(root), "提交关卡：这里还不是 git 仓库，`git init` 后重新运行 `vibe-engine init`"]
    configured = git(root, "config", "--get", "core.hooksPath")
    if configured.returncode not in (0, 1):
        return [*_shared_hook(root), "提交关卡：无法读取 Git 钩子配置：" + configured.stderr.strip()]
    current = configured.stdout.strip()
    if current == ".githooks":
        lines = _shared_hook(root)
        if state.shared and install_state.uses_local_hooks_path(root) and install_state.local_hooks_path(root) == ".githooks\n":
            if state.hooks_path:
                state.shared.owns_path = True
            if state.shared.owns_path:
                state.shared.claim(install_state.HOOKS_PATH)
        return [*lines, "提交关卡：core.hooksPath 已指向 .githooks"]
    if configured.returncode == 0:
        return [*_shared_hook(root), f"提交关卡：core.hooksPath 已指向 {current}，请把 .githooks/pre-commit 的内容并入那里"]
    return _default_commit_gate(root, state)


def _default_commit_gate(root: Path, state: install_state.InstallState, *, prefer_shared: bool = True) -> list[str]:
    active = _active_hooks(root)
    if active is None:
        return [*_shared_hook(root), "提交关卡：无法查找当前 Git 钩子，请手动接入 .githooks/pre-commit"]
    if prefer_shared and not active[1]:
        lines = _shared_hook(root)
        if state.shared is None or install_state.local_hooks_path(root) is not None:
            return [*lines, "提交关卡：无法安全设置 Git 钩子配置，请手动接入 .githooks/pre-commit"]
        installed = git(root, "config", "--local", "--add", install_state.HOOKS_PATH, ".githooks")
        if installed.returncode:
            return [*lines, "提交关卡：无法设置 Git 钩子配置：" + installed.stderr.strip()]
        state.shared.owns_path = True
        state.shared.claim(install_state.HOOKS_PATH)
        return [*lines, "提交关卡：已设置 git core.hooksPath = .githooks（每个新克隆需重新运行 `vibe-engine init`）"]
    folder, names = active
    kept = "、".join(names)
    target = folder / "pre-commit"
    existing = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else None
    if existing is None or existing == GIT_HOOK:
        with state.track(install_state.LOCAL_HOOK):
            write_atomic(target, GIT_HOOK, mode=0o755)
        if not names:
            return [f"提交关卡：已启用 {target}"]
        return [
            (f"提交关卡：本仓已有 Git 钩子（{kept}），没有改 core.hooksPath，以免停用它们；"
             f"提交检查装进了 {target}（不随仓库提交，每个克隆需重新运行 `vibe-engine init`）")
        ]
    if "vibe-engine" in existing:
        return [f"提交关卡：{target} 已接入，含自定义内容，没有改"]
    return [f"提交关卡：{target} 已有别的内容，没有改，也没有改 core.hooksPath；请手动加一行 `vibe-engine check --gate commit`"]


def activate_local(config: Config, agents: tuple[str, ...] | None) -> list[str]:
    root = config.root
    with installation(root) as state:
        with state.track(install_state.IGNORE):
            engine_dir.ensure_ignore(root, (*engine_dir.LOCAL_FILES, Path(install_state.STATE).name))
        lines = _activate_commit_gate(state)
        lines += _install_agent_hooks(state, selected_agents(config, agents), restore_unselected=False)
        if git(root, "config", "--get", "core.hooksPath").returncode == 1 and not (root / ".pre-commit-config.yaml").is_file():
            if config.init_commit_msg:
                lines += _commit_message_gate(state)
            if config.git_workflow.mode != "off":
                lines += _pre_push_gate(state)
        state.save()
        return lines


def _activate_commit_gate(state: install_state.InstallState) -> list[str]:
    root = state.root
    if git(root, "config", "--get", "core.hooksPath").returncode != 1 or (root / ".pre-commit-config.yaml").is_file():
        return []
    local = install_state.target(root, install_state.LOCAL_HOOK)
    if (local is not None and local.is_file() and os.access(local, os.X_OK)
            and onboarding.direct_commit(local.read_text(encoding="utf-8", errors="replace"))):
        with state.track(install_state.LOCAL_HOOK):
            return [f"提交关卡：保留已生效的 {local}"]
    shared = root / install_state.SHARED_HOOK
    usable = shared.is_file() and os.access(shared, os.X_OK) and onboarding.direct_commit(shared.read_text(encoding="utf-8"))
    return _default_commit_gate(root, state, prefer_shared=usable)


def _shared_hook(root: Path) -> list[str]:
    hook = root / ".githooks" / "pre-commit"
    existing = hook.read_text(encoding="utf-8") if hook.exists() else None
    if existing == GIT_HOOK and os.access(hook, os.X_OK):
        return ["保留已有 .githooks/pre-commit"]
    if existing is not None and existing != GIT_HOOK:
        if "vibe-engine" not in existing:
            return ["提交关卡：.githooks/pre-commit 已有别的内容，请手动加一行 `vibe-engine check --gate commit`"]
        return ["提交关卡：.githooks/pre-commit 已接入，含自定义内容，没有改"]
    line = _create(hook, GIT_HOOK, root, overwrite=True)
    hook.chmod(0o755)
    return [line]


def _commit_message_gate(state: install_state.InstallState) -> list[str]:
    root = state.root
    key = install_state.SHARED_COMMIT_MSG
    note = ""
    if not (root / ".git").exists():
        note = "`git init` 后重新运行 `vibe-engine init` 启用检查。"
    else:
        configured = git(root, "config", "--get", "core.hooksPath")
        if configured.returncode == 1 and not (root / ".pre-commit-config.yaml").exists():
            key = install_state.LOCAL_COMMIT_MSG
        elif configured.returncode != 0 or configured.stdout.strip() != ".githooks":
            if (root / ".pre-commit-config.yaml").exists():
                note = "请将 `.githooks/commit-msg` 配为 pre-commit 的本地条目，设置 `stages: [commit-msg]`，并运行 `pre-commit install --hook-type commit-msg`。"
            else:
                note = "请将 `.githooks/commit-msg` 接入当前使用的 Git 钩子目录。"
    try:
        hook = install_state.target(root, key)
        existing = install_state.snapshot(hook)
    except ConfigError as error:
        return [f"提交消息检查：{error}"]
    if hook is None:
        return ["提交消息检查：找不到 Git 钩子目录。"]
    content = _template("commit-msg")
    if existing is not None and existing.text != content:
        return [f"提交消息检查：保留已有 {hook}，请核对它是否已实现所需校验。"]
    with state.track(key):
        if existing is None or not existing.mode & 0o111:
            write_atomic(hook, content, mode=0o755)
    label = key if key == install_state.SHARED_COMMIT_MSG else str(hook)
    return [f"提交消息检查：{'已生成' if note else '已启用'} {label}。", *([note] if note else [])]


def _pre_push_gate(state: install_state.InstallState) -> list[str]:
    root = state.root
    active = _active_hooks(root)
    key = install_state.SHARED_PRE_PUSH
    if active is not None and git(root, "config", "--get", "core.hooksPath").returncode == 1:
        key = install_state.LOCAL_PRE_PUSH
    target = install_state.target(root, key)
    if target is None:
        return ["推送关卡：无法找到 Git 钩子目录。"]
    existing = install_state.snapshot(target)
    manual = "请在实际的 pre-push 钩子中接入 `vibe-engine git pre-push -- \"$@\"`，并传递 Git 提供的标准输入。"
    if existing is not None and existing.text != PRE_PUSH_HOOK:
        return [f"推送关卡：保留已有 {target}。{manual}"]
    with state.track(key):
        if existing is None or not existing.mode & 0o111:
            write_atomic(target, PRE_PUSH_HOOK, mode=0o755)
    if active is None or active[0] != target.parent:
        return [f"推送关卡：已生成 {target}。{manual}"]
    return [f"推送关卡：已启用 {target}。"]


def _restore_generated_file(state: install_state.InstallState, key: str, label: str) -> str | None:
    history = state.changes.get(key)
    if not history:
        return None
    try:
        hook = install_state.target(state.root, key)
        current = install_state.snapshot(hook)
    except ConfigError as error:
        return f"{label}：{error}"
    if hook is None:
        return None
    kept = f"{label}：保留安装后修改过的 {hook}，请手动核对。"
    desired = current
    for change in reversed(history):
        if desired is None or desired == change.before:
            continue
        if desired == change.after:
            desired = change.before
        elif key in install_state.HOOKS:
            desired = install_state.undo_hooks(desired, change)
        else:
            return kept
    if desired != current:
        install_state.replace(hook, desired)
    elif current is not None and current != history[0].before:
        return kept
    del state.changes[key]
    state.save()
    return f"{label}：已撤销对 {hook} 的安装。" if desired != current else None


def _restore_generated(state: install_state.InstallState, keys: tuple[str, ...], label: str) -> list[str]:
    lines = []
    for key in keys:
        if key in install_state.LOCAL_HOOKS and state.shared and key in state.shared.changes:
            line = _restore_local_gate(state, key, label)
        else:
            line = _restore_generated_file(state, key, label)
        if line is not None:
            lines.append(line)
    return lines


def _restore_local_gate(state: install_state.InstallState, key: str, label: str) -> str | None:
    shared = state.shared
    if shared is None:
        return None
    if shared.other_users(key):
        shared.finish_local({key})
        return f"{label}：保留 {key}，其他工作树仍在使用。"
    try:
        hook = install_state.target(state.root, key)
        current = install_state.snapshot(hook)
    except ConfigError as error:
        return f"{label}：{error}"
    change = shared.changes[key]
    if hook is None or current not in (None, change.before, change.after):
        return f"{label}：保留安装后修改过的 {hook}，请手动核对。"
    changed = current == change.after and current != change.before
    if changed:
        install_state.replace(hook, change.before)
    shared.finish_local({key})
    return f"{label}：已撤销对 {hook} 的安装。" if changed else None


def selected_agents(config: Config, override: tuple[str, ...] | None) -> tuple[str, ...]:
    if override is not None:
        return override
    if config.init_agents is not None:
        return config.init_agents
    return agents_mod.detect_agents(config.root)


def _active_hooks(root: Path) -> tuple[Path, list[str]] | None:
    located = git(root, "rev-parse", "--git-path", "hooks")
    if located.returncode != 0 or not located.stdout.strip():
        return None
    folder = (root / located.stdout.strip()).resolve()
    if not folder.is_dir():
        return folder, []
    names = sorted(
        entry.name
        for entry in folder.iterdir()
        if entry.is_file() and not entry.name.endswith(".sample") and os.access(entry, os.X_OK)
    )
    return folder, names


def _agent_gates(root: Path, agents: tuple[str, ...]) -> list[str]:
    lines = []
    for agent in agents:
        for line in agents_mod.ensure_hooks(
            root / agents_mod.HOOK_FILES[agent],
            agent,
            agents_mod.BARE_COMMAND,
            agents_mod.BARE_PROMPT_COMMAND,
            session_command=agents_mod.BARE_SESSION_COMMAND,
            edit_command=agents_mod.BARE_EDIT_COMMAND,
        ):
            lines.append("agent 关卡：" + line)
    return lines


def _ci_mypy_setup(root: Path) -> str:
    if (root / "uv.lock").is_file():
        return (
            "      - uses: astral-sh/setup-uv@v7\n"
            "      - name: Install project dependencies and Mypy\n"
            "        run: |\n"
            "          uv sync --locked --all-packages --dev\n"
            "          if ! .venv/bin/python -m mypy --version; then\n"
            "            uv pip install --python .venv/bin/python mypy\n"
            "          fi\n"
            '          printf "%s\\n" "$PWD/.venv/bin" >> "$GITHUB_PATH"\n'
        )
    project = detect.pyproject(root)
    metadata = project.get("project")
    extras = metadata.get("optional-dependencies") if isinstance(metadata, dict) else None
    install = ["mypy"]
    for name in ("requirements.txt", "requirements-dev.txt"):
        if (root / name).is_file():
            install.extend(["-r", name])
    if "build-system" in project or isinstance(metadata, dict) and "name" in metadata or (root / "setup.py").is_file():
        install.append(".[dev]" if isinstance(extras, dict) and "dev" in extras else ".")
    return (
        "      - name: Install project dependencies and Mypy\n"
        "        run: |\n"
        f"          python -m pip install {shlex.join(install)}\n"
    )


def _ci_dependency_setup(deps: tuple[str, ...], mypy_enabled: bool) -> str:
    setup = "      - uses: astral-sh/setup-uv@v7\n" if "uv" in deps else ""
    if "pnpm" in deps:
        setup += "      - uses: actions/setup-node@v4\n        with:\n          node-version: '22'\n      - run: corepack enable pnpm\n"
    setup += "      - run: vibe-engine deps prepare\n"
    if mypy_enabled:
        install = "uv pip install --python .venv/bin/python mypy" if "uv" in deps else ".venv/bin/python -m pip install mypy"
        setup += ("      - run: |\n          if [ -x .venv/bin/python ]; then\n"
                  f"            .venv/bin/python -m mypy --version || {install}\n"
                  "          else\n            python -m pip install mypy\n          fi\n")
    return setup


def workflow_template(root: Path, mypy_enabled: bool, base: str = "main", *, deps: tuple[str, ...] = ()) -> str:
    setup = _ci_mypy_setup(root) if mypy_enabled else ""
    if deps:
        setup = _ci_dependency_setup(deps, mypy_enabled)
    branch = "main" if base == "main" else json.dumps(base)
    return _template("workflow.yml").replace("__MYPY_SETUP__", setup).replace("branches: [main]", f"branches: [{branch}]")


def _ci_gate(config: Config, install_spec: str | None, force: bool) -> list[str]:
    root = config.root
    path = root / install_state.WORKFLOW
    deps: tuple[str, ...] = ()
    if config.git_workflow.mode != "off" or config.dependency_roots:
        try:
            deps = tuple(item.manager for item in detect.dependency_roots(config))
        except ConfigError:
            deps = ("unresolved",)
    workflow = workflow_template(root, config.mypy.enabled, config.git_workflow.base, deps=deps)
    content = workflow.replace(SPEC_MARKER, shlex.quote(install_spec or f"vibe-engine=={__version__}"))
    lines = ["CI 关卡：" + _create(path, content, root, overwrite=force)]
    others = [item for item in onboarding.github_workflows(root) if item != path]
    direct = onboarding.direct_ci_checks(root, others)
    lines.extend(f"CI 关卡：在 {item.as_posix()} 中也找到 `vibe-engine check --gate ci`，请检查是否重复运行。" for item in direct)
    return lines


def validate_install_spec(install_spec: str | None) -> None:
    if install_spec is not None and (not install_spec.strip() or any(token in install_spec for token in ("\n", "\r", "${{"))):
        raise ConfigError("--install-spec 必须是单行的 pip 安装来源。")


@contextmanager
def installation(root: Path) -> Iterator[install_state.InstallState]:
    root.mkdir(parents=True, exist_ok=True)
    with install_state.locked(root), install_state.git_locked(root) as shared:
        state = install_state.InstallState.load(root) or install_state.InstallState(root)
        state.shared = shared
        yield state


def init(
    root: Path,
    install_spec: str | None = None,
    force: bool = False,
    agents: tuple[str, ...] | None = None,
    profile: str = "balanced",
    record_baseline: bool = False,
    *,
    with_mypy: bool = False,
    package: str | None = None,
    dry_run: bool = False,
) -> list[str]:
    root = root.resolve()
    validate_install_spec(install_spec)
    if dry_run:
        config = load_config(root) if (root / CONFIG_NAME).exists() else parse_config(render_config(profile), root)
        return onboarding.configure_mypy(config, explicit=True, package=package, preview=True)
    with installation(root) as state:
        lines = apply_init(state, install_spec, force, agents, profile, record_baseline, with_mypy=with_mypy, package=package)
        config = load_config(root)
        agents = selected_agents(config, agents)
        tasks = onboarding.tasks(config, has_baseline=baseline.load(root) is not None, python_files=bool(discover(config).get("python")), include_ci=False)
        pending = [task.render() for task in tasks]
    if agents_mod.CODEX in agents and (task := codex_status.todo(codex_status.inspect(root))):
        pending.append(task)
    if pending:
        lines += ["还需要你做：", *(f"  - {item}" for item in pending)]
    else:
        lines.append("接入完整。")
    return lines


def _install_agent_hooks(state: install_state.InstallState, chosen: tuple[str, ...], *, restore_unselected: bool) -> list[str]:
    lines = []
    if restore_unselected:
        for agent in agents_mod.AGENTS:
            if agent not in chosen:
                keys = (agents_mod.HOOK_FILES[agent], *(agents_mod.skill_path(agent, name) for name in agents_mod.SKILL_NAMES))
                lines += _restore_generated(state, keys, "Agent 接入")
    with state.track(*[agents_mod.HOOK_FILES[agent] for agent in chosen]):
        lines += _agent_gates(state.root, chosen)
    return lines


def _install_optional_gates(state: install_state.InstallState, config: Config, install_spec: str | None, force: bool) -> list[str]:
    lines = []
    if config.init_commit_msg is True:
        lines += _commit_message_gate(state)
    elif config.init_commit_msg is False:
        lines += _restore_generated(state, (install_state.SHARED_COMMIT_MSG, install_state.LOCAL_COMMIT_MSG), "提交消息检查")
    if config.git_workflow.mode != "off":
        lines += _pre_push_gate(state)
    else:
        lines += _restore_generated(state, (install_state.SHARED_PRE_PUSH, install_state.LOCAL_PRE_PUSH), "推送关卡")
    if config.init_generate_ci:
        with state.track(install_state.WORKFLOW):
            lines += _ci_gate(config, install_spec, force)
    else:
        lines.append("CI 关卡：沿用已有 CI，跳过生成 GitHub Actions 模板。")
    return lines


def _install_settings(
    root: Path, text: str, existed: bool, *, configure_mypy: bool, with_mypy: bool, package: str | None,
    mypy_baseline: bool, import_ignores: bool,
) -> list[str]:
    lines = ["已完成：", _create(root / CONFIG_NAME, text, root)]
    try:
        if configure_mypy:
            lines += onboarding.configure_mypy(load_config(root), explicit=with_mypy, package=package, preview=False, record_baseline=mypy_baseline)
        if not existed and import_ignores:
            lines += gitignore.import_defaults(load_config(root))
    except ConfigError:
        if not existed:
            (root / CONFIG_NAME).unlink(missing_ok=True)
        raise
    return lines


def apply_init(
    state: install_state.InstallState,
    install_spec: str | None,
    force: bool,
    agents: tuple[str, ...] | None,
    profile: str,
    record_baseline: bool = False,
    *,
    with_mypy: bool = False,
    package: str | None = None,
    config_text: str | None = None,
    auto_mypy: bool = True,
    mypy_baseline: bool = True,
    import_ignores: bool = True,
) -> list[str]:
    root = state.root
    existed = (root / CONFIG_NAME).exists()
    with state.track(install_state.IGNORE):
        engine_dir.ensure_ignore(root, (*engine_dir.LOCAL_FILES, Path(install_state.STATE).name))
    state.save()
    text = config_text if config_text is not None else render_config(profile)
    if not existed and config_text is None:
        fresh = parse_config(text, root)
        python_files = bool(discover(fresh).get("python"))
        typed = python_files and (with_mypy or (detect.has_mypy_config(root) and bool(mypy.version(fresh))))
        pytest = python_files and any(item.name == "pytest" for item in detect.candidates(root))
        text = onboarding.profile_rules(text, typed=typed, pytest=pytest, strict=profile == "strict" and python_files)
    update_ignore = development_plans.updating_ignore(parse_config(text, root)) if not existed else nullcontext()
    with state.track(CONFIG_NAME, BASELINE_NAME), update_ignore:
        lines = _install_settings(
            root, text, existed, configure_mypy=with_mypy or auto_mypy and (not existed or config_text is not None),
            with_mypy=with_mypy, package=package, mypy_baseline=mypy_baseline, import_ignores=import_ignores,
        )
    if existed and config_text is None:
        lines.append(f"（已有 {CONFIG_NAME}，所以 --profile {profile} 没有用上）")
    config = load_config(root)
    chosen = selected_agents(config, agents)
    lines += _install_agent_hooks(state, chosen, restore_unselected=agents is None and config.init_agents is not None)
    with state.track(install_state.SHARED_HOOK):
        lines += _commit_gate(root, state)
    if existed:
        development_plans.sync_ignore(config)
    lines += _install_optional_gates(state, config, install_spec, force)
    for agent in chosen:
        for name in agents_mod.SKILL_NAMES:
            skill = agents_mod.skill_path(agent, name)
            with state.track(skill):
                lines.append(_create(root / skill, _template(template_skill(name)), root, overwrite=True))
    with state.track(install_state.FEATURE_MAP):
        lines.append(_create(root / install_state.FEATURE_MAP, _template("feature-map.md"), root))
    if record_baseline:
        with state.track(BASELINE_NAME):
            lines.append(record_existing_baseline(root))
    return lines


def record_existing_baseline(root: Path) -> str:
    from .runner import collect_full

    config = load_config(root)
    if baseline.load(root) is not None:
        return "基线已存在，没有重建。"
    collected = collect_full(config)
    if collected.errors:
        details = "；".join(collected.errors[:2])
        raise ConfigError(f"没有记录基线，已生成的接入文件已保留。检查器出错：{details}。修复后重新运行 `vibe-engine init --baseline`。")
    entries = baseline.count(collected.violations)
    version = mypy.version(config) if config.mypy.enabled else None
    tsc_version = tsc.version(config) if config.tsc.enabled else None
    baseline.save(root, entries, config.languages, config.shared_digests, config.shared_rule_names,
                  mypy_version=version, tsc_version=tsc_version)
    return f"基线已写入：{sum(entries.values())} 处存量违规。"
