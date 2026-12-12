from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import yaml

from .messages import tr
from . import baseline, detect, install_state, worktree_deps
from .checks import mypy
from .checks.ruff import selector_covers
from .config import CONFIG_NAME, Config, ConfigError, parse_config, under
from .files import discover, python_stubs, write_atomic
from .runner import command_env

ANNOTATIONS = ("ANN001", "ANN201")
PYTEST_RULES = ("PT010", "PT011", "PT012", "PT015", "PT017")
RULE_GUIDANCE = {
    "ANN": "Annotate function parameters and public return types with concrete contract types.",
    "PT": "Use pytest.raises around only the call that raises, and pytest.fail for explicit failures.",
}


def dependency_preview(config: Config) -> list[str]:
    mode = tr("Git workflow: {0} · {1}/{2}").format(config.git_workflow.mode, config.git_workflow.remote, config.git_workflow.base)
    try:
        roots = detect.dependency_roots(config)
    except ConfigError as error:
        return [tr("Dependency setup pending: {0}").format(error), mode]
    if not roots:
        return [mode, tr("No worktree dependency actions configured.")]
    return [mode, *(tr("Worktree dependencies: {0} · {1} · ").format(item.path, item.manager) + " && ".join(
        shlex.join(cmd) for cmd in worktree_deps.commands(item, config.root / item.path)) for item in roots)]


def register_dependency_roots(text: str, config: Config) -> str:
    if config.git_workflow.mode == "off" or config.dependency_roots is not None:
        return text
    try:
        roots = detect.dependency_roots(config)
    except ConfigError:
        return text
    for item in roots:
        text = text.rstrip() + "\n\n[[dependency_root]]\n"
        text += f"path = {json.dumps(item.path, ensure_ascii=False)}\nmanager = {json.dumps(item.manager)}\n"
        if item.args:
            text += f"args = {json.dumps(item.args, ensure_ascii=False)}\n"
    return text


def profile_rules(text: str, *, typed: bool, pytest: bool, strict: bool) -> str:
    selected = [*(ANNOTATIONS if typed or strict else ()), *(("PT",) if pytest and strict else PYTEST_RULES if pytest else ())]
    if not selected:
        return text
    previous = detect.toml(text)["ruff"]["extend_select"]
    updated = text.replace(f"extend_select = {json.dumps(previous)}", f"extend_select = {json.dumps([*previous, *selected])}", 1)
    categories = sorted({"ANN" if rule.startswith("ANN") else "PT" for rule in selected})
    guidance = [f'[[guidance]]\nrule = "ruff:{name}"\ninstead = {json.dumps(RULE_GUIDANCE[name], ensure_ascii=False)}' for name in categories]
    return updated.rstrip() + "\n\n" + "\n\n".join(guidance) + "\n"


@dataclass(frozen=True)
class Task:
    text: str
    command: str = ""
    optional: bool = False

    def render(self) -> str:
        return tr("{0}: {1}").format(self.text, self.command) if self.command else self.text


_COMMIT_CHECK = re.compile(
    r"(?:exec[ \t]+)?(?:"
    r"(?:[^# \t]*/)?vibe-engine|"
    r"(?:sh[ \t]+)?(?:\./)?scripts/vibe-engine\.sh|"
    r"(?:[^# \t]*/)?python(?:3(?:\.\d+)?)?[ \t]+-m[ \t]+vibe_engine\.cli"
    r")[ \t]+check[ \t]+--gate(?:[ \t]+|=)commit(?:[ \t]+#.*)?"
)
_COMMIT_MESSAGE = re.compile(r"(?:sh[ \t]+)?(?:\./)?\.githooks/commit-msg")


def direct_commit(text: str) -> bool:
    return any(_COMMIT_CHECK.fullmatch(line.strip()) for line in text.splitlines())


def _framework_hooks(repo: object) -> list[dict]:
    if not isinstance(repo, dict) or not isinstance(repo.get("hooks"), list):
        return []
    return [hook for hook in repo["hooks"] if isinstance(hook, dict)]


def _framework_has_entry(path: Path, stage: str, command: re.Pattern[str]) -> bool:
    data = _yaml_mapping(path)
    repos = data.get("repos")
    if not isinstance(repos, list):
        return False
    stages = data.get("default_stages", [])
    accepted = {"pre-commit", "commit"} if stage == "pre-commit" else {stage}
    for repo in repos:
        for hook in _framework_hooks(repo):
            entry = hook.get("entry")
            selected = hook.get("stages", [])
            if selected == []:
                selected = stages
            if (isinstance(entry, str) and command.fullmatch(entry.strip()) and isinstance(selected, list)
                    and (not selected or any(isinstance(item, str) and item in accepted for item in selected))):
                return True
    return False


def framework_commit(path: Path) -> bool:
    return _framework_has_entry(path, "pre-commit", _COMMIT_CHECK)


def framework_commit_message(path: Path) -> bool:
    return _framework_has_entry(path, "commit-msg", _COMMIT_MESSAGE)


def github_workflows(root: Path) -> list[Path]:
    folder = root / ".github" / "workflows"
    return sorted(path for path in folder.glob("*.y*") if path.suffix in (".yml", ".yaml") and path.is_file())


_CI_CHECK = re.compile(r"vibe-engine[ \t]+check[ \t]+--gate(?:[ \t]+|=)ci(?:[ \t]+#[^\r\n]*)?")


_CI_GUARD = re.compile(r"vibe-engine[ \t]+guard[ \t]+--base(?:[ \t]+|=)[\w./\"'$:{}-]+(?:[ \t]+#[^\r\n]*)?")


def _yaml_mapping(path: Path) -> dict:
    try:
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return {}
    return workflow if isinstance(workflow, dict) else {}


def _on_pull_request(workflow: dict) -> bool:
    events = workflow.get("on", workflow.get(True))
    if isinstance(events, dict):
        return "pull_request" in events and events["pull_request"] in (None, {})
    if isinstance(events, list):
        return "pull_request" in events
    return events == "pull_request"


def _pr_required(entry: dict) -> bool:
    condition = str(entry.get("if", "")).strip()
    if condition.startswith("${{") and condition.endswith("}}"):
        condition = condition[3:-2].strip()
    return condition in ("", "github.event_name == 'pull_request'") and entry.get("continue-on-error", False) is False


def _commands(workflow: dict, *, pr: bool) -> list[str]:
    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict):
        return []
    commands: list[str] = []
    for job in jobs.values():
        if not isinstance(job, dict) or (pr and (not _pr_required(job) or "needs" in job)):
            continue
        steps = job.get("steps")
        if isinstance(steps, list):
            commands.extend(step["run"].strip() for step in steps if isinstance(step, dict)
                            and isinstance(step.get("run"), str) and (not pr or _pr_required(step)))
    return commands


def direct_ci_checks(root: Path, workflows: list[Path]) -> list[Path]:
    return [path.relative_to(root) for path in workflows if any(_CI_CHECK.fullmatch(cmd) for cmd in _commands(_yaml_mapping(path), pr=False))]


def _literal_branch_filter(push: dict, key: str) -> list[str]:
    branches = push.get(key)
    if isinstance(branches, list) and all(isinstance(branch, str) and re.fullmatch(r"[^*?+\[\]!\\\s${}]+", branch) for branch in branches):
        return branches
    return []


def ci_branch_warnings(config: Config) -> list[str]:
    base = config.git_workflow.base
    found = []
    for path in github_workflows(config.root):
        workflow = _yaml_mapping(path)
        events = workflow.get("on", workflow.get(True))
        push = events.get("push") if isinstance(events, dict) else None
        if not isinstance(push, dict):
            continue
        relative = path.relative_to(config.root).as_posix()
        if relative != install_state.WORKFLOW and not any(
            _CI_CHECK.fullmatch(cmd) or _CI_GUARD.fullmatch(cmd) for cmd in _commands(workflow, pr=False)
        ):
            continue
        branches = _literal_branch_filter(push, "branches")
        ignored = _literal_branch_filter(push, "branches-ignore")
        if branches and base not in branches:
            found.append(tr("{0} push branches ({1}) exclude the base branch ({2}). Check triggers.").format(relative, tr(', ').join(branches), base))
        elif base in ignored:
            found.append(tr("{0} excludes base branch {1} via branches-ignore.").format(relative, base))
    return found


def ci_gate(config: Config) -> dict[str, str]:
    workflows = github_workflows(config.root)
    checks, guards = [], []
    for path in workflows:
        workflow = _yaml_mapping(path)
        if not _on_pull_request(workflow):
            continue
        commands = _commands(workflow, pr=True)
        if any(_CI_CHECK.fullmatch(cmd) for cmd in commands):
            checks.append(str(path.relative_to(config.root)))
        if any(_CI_GUARD.fullmatch(cmd) for cmd in commands):
            guards.append(str(path.relative_to(config.root)))
    if checks and guards:
        status, detail = "configured", tr("Found pull_request checks ({0}) and guard ({1}).").format(checks[0], guards[0])
    elif not config.init_generate_ci:
        status, detail = "skipped", tr("Keeping existing CI.")
    elif workflows:
        missing = [name for name, found in (("check --gate ci", checks), ("guard --base", guards)) if not found]
        status, detail = "unknown", tr("Could not confirm {0} on pull requests. Check triggers and steps.").format(tr(', ').join(missing))
    else:
        status, detail = "missing", tr("No GitHub Actions workflows found.")
    return {"status": status, "detail": detail + tr(" Only local files were checked. Confirm runs and branch protection on GitHub.")}


def tasks(config: Config, *, has_baseline: bool, python_files: bool, include_ci: bool = True) -> list[Task]:
    root = config.root
    found = []
    if not has_baseline:
        found.append(Task(tr("Record existing findings to enforce the stop gate"), "vibe-engine baseline"))
    if include_ci and config.init_generate_ci and not github_workflows(root):
        found.append(Task(tr("Set up GitHub Actions (optional)"), "vibe-engine init", optional=True))
    candidates = detect.candidates(root)
    commands = {command.name for command in config.commands}
    if any(item.name != "mypy" and detect.suggested(config, item) and not detect.configured_command(config, item)
           for item in candidates):
        found.append(Task(tr("Review existing test and type check commands"), "vibe-engine commands"))
    typecheck = next((candidate for candidate in candidates if candidate.name == "typecheck"), None)
    if not config.tsc.enabled and detect.native_tsc_available(config) and not detect.has_custom_typecheck(config, typecheck):
        found.append(Task(tr("Set up a TypeScript baseline (optional)"), "vibe-engine init --advanced", optional=True))
    if config.mypy.enabled and config.ruff_enabled and config.ruff_select is not None and not signature_checks_enabled(config):
        found.append(Task(tr("Optionally add ANN001 and ANN201 to [ruff].extend_select for signature checks"), optional=True))
    if python_files and not config.mypy.enabled and "mypy" not in commands:
        if detect.has_mypy_config(root) or (root / "uv.lock").is_file():
            found.append(Task(tr("Enable Mypy (optional)"), "vibe-engine init --with-mypy", optional=True))
        else:
            found.append(Task(tr("Optional: add Mypy as a dev dependency and run vibe-engine init --with-mypy."), optional=True))
    return found


def signature_checks_enabled(config: Config) -> bool:
    selected = (*(config.ruff_select or ()), *config.ruff_extend_select)
    return config.ruff_enabled and any(selector_covers(code, annotation) for annotation in ANNOTATIONS for code in selected)


def uv_command(root: Path, package: str | None) -> list[str]:
    if not (root / "uv.lock").is_file() or not shutil.which("uv"):
        raise ConfigError(tr("Install Mypy in the project environment first. Automatic installation requires uv and uv.lock."))
    project = detect.pyproject(root)
    workspace = project.get("tool", {}).get("uv", {}).get("workspace", {})
    if workspace.get("members") and not package:
        raise ConfigError(tr("Specify the workspace member using --package."))
    return ["uv", "add", "--dev", *(["--package", package] if package else []), "mypy"]


def _mypy_paths(config: Config, text: str, *, explicit: bool) -> set[str]:
    paths = {*discover(config).get("python", []), *python_stubs(config)} if "python" in config.languages else set()
    if not paths:
        if explicit:
            raise ConfigError(tr("No Python source files or stubs in scope."))
        return set()
    if (text and "mypy" in detect.toml(text)) or any(item.name == "mypy" for item in config.commands):
        if explicit:
            raise ConfigError(tr("Mypy settings already exist. Update them in place."))
        return set()
    if not explicit and not detect.has_mypy_config(config.root):
        return set()
    return paths


def _mypy_block(config: Config, paths: set[str]) -> str:
    candidates = (*config.paths, *config.source_roots)
    roots = sorted({Path(path).as_posix() for path in candidates if (config.root / path).is_dir()}, key=lambda path: (-len(path), path))
    selected = {next((base for base in roots if under(path, base)), path) for path in paths}
    targets = sorted(path for path in selected if not any(other != path and under(path, other) for other in selected))
    return '[mypy]\nenabled = true\n' + (f"targets = {json.dumps(targets, ensure_ascii=False)}\n" if targets else "")


def _install_mypy(config: Config, install: list[str]) -> str:
    try:
        subprocess.run(install, cwd=config.root, check=True, timeout=180)
    except (OSError, subprocess.SubprocessError) as failure:
        raise ConfigError(tr("uv could not add Mypy: {0}").format(failure)) from failure
    version = mypy.version(config)
    if not version:
        raise ConfigError(tr("Mypy is still unavailable. Run uv sync --dev."))
    return version


def _record_mypy(bound: Config, paths: set[str], stored: Counter | None, version: str | None) -> tuple[int, list[str]]:
    violations, error, notices = mypy.check(bound, {path for path in paths if bound.mypy.covers(path)}, command_env(), False)
    if error:
        raise ConfigError(error)
    entries = Counter({key: count for key, count in (stored or {}).items() if not key[0].startswith(mypy.PREFIX)})
    entries.update(baseline.count(violations))
    if stored is None:
        from .runner import collect_full

        other = collect_full(bound, with_mypy=False)
        if other.errors:
            raise ConfigError(tr("No configuration or baseline changes: ") + tr("; ").join(other.errors))
        entries.update(baseline.count(other.violations))
    baseline.save(bound.root, entries, bound.languages, bound.shared_digests, bound.shared_rule_names, mypy_version=version)
    return len(violations), notices


def configure_mypy(
    config: Config, *, explicit: bool, package: str | None, preview: bool, record_baseline: bool = True,
) -> list[str]:
    root = config.root
    target = root / CONFIG_NAME
    text = target.read_text(encoding="utf-8") if target.is_file() else ""
    if config.mypy.enabled:
        if explicit and not preview and not mypy.version(config):
            raise ConfigError(tr("Mypy is configured but unavailable. Check the environment or [mypy].command."))
        return [tr("Mypy already configured.")] if explicit else []
    paths = _mypy_paths(config, text, explicit=explicit)
    if not paths:
        return []
    if preview:
        version = "pending" if (root / mypy.command(config)[0]).is_file() else shutil.which(mypy.command(config)[0])
    else:
        version = mypy.version(config)
    install = uv_command(root, package) if explicit and (not version or package) else []
    if not version and not explicit:
        return []
    block = _mypy_block(config, paths)
    if preview:
        return [*([tr("Would run: ") + shlex.join(install)] if install else []), tr("Would write to engine.toml:"), block, *([tr("Would record a Mypy baseline.")] if record_baseline else [])]
    if install:
        version = _install_mypy(config, install)
    updated = text.rstrip() + "\n\n" + block
    bound = parse_config(updated, root)
    stored = baseline.load(root)
    if record_baseline and (explicit or stored is not None):
        count, notices = _record_mypy(bound, paths, stored, version)
        write_atomic(target, updated)
        return [tr("Enabled Mypy {0} ({1}) with {2} baseline entries.").format(version, ' '.join(mypy.command(bound)), count), *notices]
    write_atomic(target, updated)
    return [tr("Enabled Mypy {0} ({1}).").format(version, ' '.join(mypy.command(bound)))]
