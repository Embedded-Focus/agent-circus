"""Read-only diagnostics for one agent-circus workspace.

``agent-circus doctor`` answers one question: can this workspace create
and run its agent sandbox, and if not, what must the user fix? The
module keeps three layers apart:

1. The result model (:class:`DoctorStatus`, :class:`DoctorResult`) and
   the report formatters. They are pure and testable without msb.
2. The individual checks. Each check converts its inputs into one
   :class:`DoctorResult`; expected environmental problems become
   results instead of exceptions.
3. The orchestration (:class:`DoctorContext`, :func:`build_context`,
   :func:`collect_results`). It gathers the shared inputs (config, msb
   binary, one ``msb list``, one ``msb inspect``) so every check works
   from the same snapshot, and never runs a state-changing command.

Redaction contract: results carry names, paths, ports, and versions,
but never environment variable values, key material, tokens, or file
contents. Subprocess output is reduced to short fixed summaries at the
probe boundary; :func:`sanitize_error` is the single place where an
exception becomes report text.
"""

from __future__ import annotations

import logging
import os
import platform as _platform
import shutil
import socket
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from . import __version__
from .config import (
    AGENT_CONFIG_DIR_MOUNTS,
    AgentCircusConfig,
    effective_mounts,
    load_config,
    resolve_agent_config_mounts,
    resolve_agent_skill_mounts,
    resolve_proxy_port,
    sandbox_name_for_workspace,
)
from .exceptions import AgentCircusError, ConfigurationError
from .gitworktree import (
    ensure_not_linked_worktree,
    find_missing_worktrees,
)
from .hostports import find_occupied_ports
from .msb import (
    MsbInvoker,
    expected_msb_version,
    is_bundled_msb,
    probe_version,
    resolve_msb_binary,
)
from .sandbox import (
    build_inspect_args,
    build_list_args,
    parse_inspect_ports_ordered,
    parse_sandbox_list_output,
)
from .skills import (
    CONFIG_MOUNT_SKILL_DIRS,
    PROJECT_SKILL_DIRS,
    find_broken_skill_links,
)
from .system_skills import resolve_system_skill_mounts

if TYPE_CHECKING:
    from .sandbox import SandboxInfo

logger = logging.getLogger(__name__)

#: Longest error text a result detail may carry. Longer output is
#: truncated; full command output never belongs in a report.
_MAX_DETAIL_CHARS = 300


class DoctorStatus(StrEnum):
    """Outcome of one diagnostic check."""

    #: The condition is healthy.
    PASS = "pass"
    #: The condition can cause trouble but does not block normal use.
    WARN = "warn"
    #: The condition breaks the relevant agent-circus operation.
    FAIL = "fail"
    #: The check does not apply, or a prerequisite is unavailable.
    SKIP = "skip"


@dataclass(frozen=True)
class DoctorResult:
    """One diagnostic finding.

    ``check_id`` is a stable, lowercase dotted identifier. It is never
    derived from display text, so reports stay comparable across
    releases. ``summary`` is one short sentence; ``detail`` carries
    safe diagnostic context; ``remedy`` names the fix.
    """

    check_id: str
    status: DoctorStatus
    summary: str
    detail: str | None = None
    remedy: str | None = None


@dataclass(frozen=True)
class DoctorReport:
    """An ordered set of diagnostic results.

    :ivar results: Results in stable check order.
    :ivar ok: ``True`` exactly when no result is ``FAIL``.
    """

    results: tuple[DoctorResult, ...]

    @property
    def ok(self) -> bool:
        """Return whether the report contains no ``FAIL`` result."""
        return all(r.status != DoctorStatus.FAIL for r in self.results)

    @property
    def summary(self) -> dict[str, int]:
        """Return the result count per status, keyed by status value."""
        counts = {status.value: 0 for status in DoctorStatus}
        for result in self.results:
            counts[result.status.value] += 1
        return counts

    def to_json(self) -> dict[str, object]:
        """Return the versioned JSON document for this report.

        The shape is covered by ``schema_version`` 1: ``ok``, the four
        summary counters, and every result with explicit ``null`` for
        absent detail and remedy, in stable order.

        :returns: JSON-serializable dictionary.
        """
        return {
            "schema_version": 1,
            "ok": self.ok,
            "summary": self.summary,
            "results": [
                {
                    "id": r.check_id,
                    "status": r.status.value,
                    "summary": r.summary,
                    "detail": r.detail,
                    "remedy": r.remedy,
                }
                for r in self.results
            ],
        }

    def to_text(self) -> str:
        """Render the human-readable report.

        One row per result, optional indented detail and remedy lines,
        and a final count line. Result order is preserved. The column
        spacing is presentation detail and not a compatibility promise.

        :returns: The report text without a trailing newline.
        """
        lines = ["Agent Circus Doctor"]
        id_width = max((len(r.check_id) for r in self.results), default=0)
        status_width = max(len(s.value) for s in DoctorStatus)
        indent = " " * (status_width + 1 + id_width + 1)
        for r in self.results:
            lines.append(
                f"{r.status.value.upper():<{status_width}} "
                f"{r.check_id:<{id_width}} {r.summary}"
            )
            if r.detail:
                detail_lines = r.detail.splitlines() or [""]
                lines.append(f"{indent}Detail: {detail_lines[0]}")
                lines.extend(f"{indent}        {line}" for line in detail_lines[1:])
            if r.remedy:
                lines.append(f"{indent}Remedy: {r.remedy}")
        segments = _summary_segments(self.summary)
        lines.append(", ".join(segments) if segments else "No checks ran.")
        return "\n".join(lines)


def _summary_segments(summary: dict[str, int]) -> list[str]:
    """Render non-zero summary counters as human-readable segments.

    :param summary: Count per status value (see
        :meth:`DoctorReport.summary`).
    :returns: Segments like ``"2 passed"``, in status order.
    """
    words = {"pass": "passed", "warn": "warning", "fail": "failed", "skip": "skipped"}
    segments = []
    for status in DoctorStatus:
        count = summary[status.value]
        if not count:
            continue
        if status is DoctorStatus.WARN and count > 1:
            segments.append(f"{count} warnings")
        else:
            segments.append(f"{count} {words[status.value]}")
    return segments


def sanitize_error(error: BaseException, limit: int = _MAX_DETAIL_CHARS) -> str:
    """Reduce an exception to a redacted one-line report string.

    This is the single boundary where an exception becomes report text.
    It keeps only the message (which for agent-circus errors is built
    from known fields, never from raw environment data) and truncates
    it. Never use ``repr()`` of configuration or environment objects.

    :param error: The caught exception.
    :param limit: Maximum character count.
    :returns: A single-line, truncated message.
    """
    text = " ".join(str(error).split())
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def skip_result(check_id: str, reason: str) -> DoctorResult:
    """Build a ``SKIP`` result for a check whose prerequisite is missing.

    :param check_id: Stable check identifier.
    :param reason: Why the check does not apply.
    :returns: The ``SKIP`` result.
    """
    return DoctorResult(check_id, DoctorStatus.SKIP, reason)


def _run_git_version() -> str | None:
    """Run ``git --version`` and return its output, or ``None``.

    :returns: Stripped stdout on success, ``None`` when Git is missing,
        times out, or cannot be executed.
    """
    git = shutil.which("git")
    if git is None:
        return None
    try:
        result = subprocess.run(
            [git, "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return (result.stdout or "").strip() or None


def check_host_platform() -> DoctorResult:
    """Report the host context: OS, architecture, Python, agent-circus.

    This is report context, not an OS support policy check.

    :returns: The ``host.platform`` result.
    """
    return DoctorResult(
        "host.platform",
        DoctorStatus.PASS,
        f"{_platform.system()} {_platform.machine()}, "
        f"Python {_platform.python_version()}, agent-circus {__version__}",
    )


def check_host_git(runner: Callable[[], str | None] = _run_git_version) -> DoctorResult:
    """Check that Git is installed and usable.

    A missing or unusable Git is only a warning, because some sandbox
    flows (for example a workspace without a Git repository) work
    without it.

    :param runner: Returns the ``git --version`` output, or ``None``
        when Git is missing or unusable. Overridable for tests.
    :returns: The ``host.git`` result.
    """
    version_output = runner()
    if version_output is None:
        return DoctorResult(
            "host.git",
            DoctorStatus.WARN,
            "Git was not found or does not answer.",
            remedy="Install Git; some sandbox flows need it.",
        )
    return DoctorResult("host.git", DoctorStatus.PASS, version_output)


def check_config_parse(
    config: AgentCircusConfig | None, config_error: str | None
) -> DoctorResult:
    """Report whether the merged configuration could be loaded.

    :param config: The loaded configuration, or ``None`` on failure.
    :param config_error: Sanitized error text when loading failed.
    :returns: The ``config.parse`` result.
    """
    if config is None:
        return DoctorResult(
            "config.parse",
            DoctorStatus.FAIL,
            "The configuration is invalid.",
            detail=config_error,
            remedy=(
                "Fix the error in .agent-circus/config.toml (project) or in "
                "the user config ~/.config/agent-circus/config.toml."
            ),
        )
    return DoctorResult("config.parse", DoctorStatus.PASS, "Configuration is valid.")


def check_msb_binary(
    binary: Path | None, binary_error: str | None, *, verbose: bool
) -> DoctorResult:
    """Report whether an ``msb`` binary could be resolved.

    :param binary: The resolved binary path, or ``None`` on failure.
    :param binary_error: Sanitized error text when resolution failed.
    :param verbose: Add the resolved path as detail.
    :returns: The ``msb.binary`` result.
    """
    if binary is None:
        return DoctorResult(
            "msb.binary",
            DoctorStatus.FAIL,
            "No msb binary was found.",
            detail=binary_error,
            remedy=(
                "Install the 'microsandbox' Python package (it bundles msb), "
                "put msb on PATH, or set [msb] binary in the config file."
            ),
        )
    return DoctorResult(
        "msb.binary",
        DoctorStatus.PASS,
        "msb binary found.",
        detail=f"Resolved msb binary: {binary}" if verbose else None,
    )


def check_msb_version(binary: Path) -> DoctorResult:
    """Probe the msb binary version and compare it with the package.

    An unreadable version fails, because compatibility cannot be
    established. A version drift from the installed ``microsandbox``
    package warns, matching the runtime behavior of other commands.
    The bundled wheel binary always matches its package, so it is never
    compared.

    :param binary: The resolved msb binary.
    :returns: The ``msb.version`` result.
    """
    version = probe_version(binary)
    if version is None:
        return DoctorResult(
            "msb.version",
            DoctorStatus.FAIL,
            "The msb version could not be determined.",
            remedy=f"Check that the binary runs: {binary} --version",
        )
    if is_bundled_msb(binary):
        return DoctorResult(
            "msb.version", DoctorStatus.PASS, f"msb {version} (bundled binary)."
        )
    expected = expected_msb_version()
    if expected is None:
        return DoctorResult(
            "msb.version",
            DoctorStatus.PASS,
            f"msb {version} (installed microsandbox version unknown).",
        )
    if version != expected:
        return DoctorResult(
            "msb.version",
            DoctorStatus.WARN,
            f"msb {version} differs from microsandbox {expected}.",
            remedy="Update the msb binary and the microsandbox package so they match.",
        )
    return DoctorResult(
        "msb.version",
        DoctorStatus.PASS,
        f"msb {version} matches microsandbox {expected}.",
    )


def check_msb_storage(
    sandboxes: list[SandboxInfo] | None,
    list_error: str | None,
) -> DoctorResult:
    """Report whether msb can read its sandbox storage.

    A successful ``msb list`` proves that msb can read its selected
    storage. A known ownership or permission error fails with the
    matching remediation hint from :mod:`agent_circus.msb`.

    :param sandboxes: Parsed ``msb list`` output, or ``None`` when the
        list failed.
    :param list_error: Sanitized error text when the list failed.
    :returns: The ``msb.storage`` result.
    """
    if sandboxes is None:
        return DoctorResult(
            "msb.storage",
            DoctorStatus.FAIL,
            "msb cannot read its sandbox storage.",
            detail=list_error,
            remedy="Fix the msb storage permissions named in the detail.",
        )
    return DoctorResult(
        "msb.storage",
        DoctorStatus.PASS,
        f"msb can read its sandbox storage ({len(sandboxes)} sandbox(es) known).",
    )


@dataclass
class DoctorContext:
    """Shared inputs for one doctor run.

    The context is built once per invocation so every check works from
    the same snapshot: one config load, one msb binary resolution, one
    ``msb list``, and one ``msb inspect`` of the workspace sandbox.
    Fields are ``None`` when their prerequisite failed; each check
    decides what that means for its own result.

    :ivar workspace: Workspace directory (absolute).
    :ivar verbose: Whether safe diagnostic detail should be included.
    :ivar config: Loaded configuration, or ``None`` when invalid.
    :ivar config_error: Sanitized configuration error, if any.
    :ivar binary: Resolved msb binary, or ``None``.
    :ivar binary_error: Sanitized binary resolution error, if any.
    :ivar invoker: Invoker bound to *binary*, or ``None``.
    :ivar sandboxes: All sandboxes from ``msb list``, or ``None`` when
        the list failed or msb is unavailable.
    :ivar list_error: Sanitized ``msb list`` error, if any.
    :ivar sandbox: This workspace's sandbox entry, or ``None``.
    :ivar inspect_output: Raw ``msb inspect`` output of the workspace
        sandbox, or ``None`` when the sandbox does not exist or the
        inspect failed.
    :ivar inspect_error: Sanitized ``msb inspect`` error, if any.
    :ivar published_ports: The workspace sandbox's published port
        mappings as ``(host, host_port, guest_port, protocol)`` tuples,
        or ``None`` when unknown.
    """

    workspace: Path
    verbose: bool = False
    config: AgentCircusConfig | None = None
    config_error: str | None = None
    binary: Path | None = None
    binary_error: str | None = None
    invoker: MsbInvoker | None = None
    sandboxes: list[SandboxInfo] | None = None
    list_error: str | None = None
    sandbox: SandboxInfo | None = None
    inspect_output: str | None = None
    inspect_error: str | None = None
    published_ports: tuple[tuple[str, int, int, str], ...] | None = None


def build_context(workspace: Path, *, verbose: bool = False) -> DoctorContext:
    """Gather the shared inputs for a doctor run (read-only).

    Runs the same load/resolution steps as the other workspace
    commands, converts every expected failure into a context field,
    and never raises for environmental problems. A failing step does
    not stop the later ones: binary resolution still runs without a
    config, and the msb list still runs without a workspace sandbox.

    :param workspace: Workspace directory.
    :param verbose: Whether safe diagnostic detail should be included.
    :returns: The populated context.
    """
    context = DoctorContext(workspace=workspace.absolute(), verbose=verbose)
    try:
        context.config = load_config(context.workspace)
    except AgentCircusError as e:
        context.config_error = sanitize_error(e)
    try:
        context.binary = resolve_msb_binary(
            context.config.binary if context.config else None
        )
    except AgentCircusError as e:
        context.binary_error = sanitize_error(e)
    if context.binary is not None:
        context.invoker = MsbInvoker(context.binary)
        try:
            result = context.invoker.run(build_list_args(running_only=False))
            context.sandboxes = parse_sandbox_list_output(result.stdout)
        except AgentCircusError as e:
            context.list_error = sanitize_error(e)
    if context.config is not None and context.sandboxes is not None:
        try:
            name = sandbox_name_for_workspace(context.workspace)
        except AgentCircusError as e:
            logger.debug("No sandbox name for workspace %s: %s", context.workspace, e)
        else:
            context.sandbox = next(
                (s for s in context.sandboxes if s.name == name), None
            )
    if context.sandbox is not None and context.invoker is not None:
        try:
            result = context.invoker.run(build_inspect_args(context.sandbox.name))
            context.inspect_output = result.stdout
            context.published_ports = tuple(
                parse_inspect_ports_ordered(context.inspect_output)
            )
        except AgentCircusError as e:
            context.inspect_error = sanitize_error(e)
    return context


#: The checks in their fixed, stable order. The order is part of the
#: feature contract and is covered by tests.
CHECK_ORDER: tuple[str, ...] = (
    "host.platform",
    "host.git",
    "config.parse",
    "config.paths",
    "workspace.worktree",
    "workspace.worktrees",
    "workspace.skill_links",
    "msb.binary",
    "msb.version",
    "msb.storage",
    "ports.forwarded",
    "ports.proxy",
)


def collect_results(context: DoctorContext) -> tuple[DoctorResult, ...]:
    """Run all checks in fixed order and collect their results.

    Every check is independent: an expected environmental failure
    becomes one result and later checks still run. Checks whose
    prerequisite failed return ``SKIP`` results instead.

    :param context: Shared inputs for this run.
    :returns: All results in :data:`CHECK_ORDER` order.
    """
    results = [
        check_host_platform(),
        check_host_git(),
        check_config_parse(context.config, context.config_error),
    ]
    if context.config is None:
        results.extend(
            (
                skip_result("config.paths", "Skipped: the configuration is invalid."),
                skip_result(
                    "workspace.skill_links",
                    "Skipped: the configuration is invalid.",
                ),
                skip_result(
                    "ports.forwarded", "Skipped: the configuration is invalid."
                ),
            )
        )
    else:
        assert context.config is not None
        results.extend(
            (
                check_config_paths(context.config, context.workspace),
                check_workspace_skill_links(context.config, context.workspace),
            )
        )
        owned = frozenset(
            (host, host_port, protocol)
            for host, host_port, _guest, protocol in (context.published_ports or ())
        )
        results.append(check_ports_forwarded(context.config, owned_ports=owned))
    results.extend(
        (
            check_workspace_worktree(context.workspace),
            check_workspace_worktrees(context.workspace),
            check_msb_binary(
                context.binary, context.binary_error, verbose=context.verbose
            ),
        )
    )
    if context.binary is None:
        results.extend(
            (
                skip_result("msb.version", "Skipped: no msb binary was found."),
                skip_result("msb.storage", "Skipped: no msb binary was found."),
            )
        )
    else:
        results.extend(
            (
                check_msb_version(context.binary),
                check_msb_storage(context.sandboxes, context.list_error),
            )
        )
    if context.config is None:
        # resolve_proxy_port does not need the config, but an invalid
        # proxy port is a configuration problem, and the config is
        # already known to be broken in this case.
        results.append(
            skip_result("ports.proxy", "Skipped: the configuration is invalid.")
        )
    else:
        try:
            proxy_port = resolve_proxy_port(None)
        except ConfigurationError as e:
            results.append(
                DoctorResult(
                    "ports.proxy",
                    DoctorStatus.SKIP,
                    "Skipped: the proxy port is not configured correctly.",
                    detail=sanitize_error(e),
                )
            )
        else:
            results.append(check_ports_proxy(proxy_port))
    return _order_results(results)


def _order_results(results: list[DoctorResult]) -> tuple[DoctorResult, ...]:
    """Sort results into :data:`CHECK_ORDER` (stable, contract-fixed).

    The sort keeps the documented presentation order even when a group
    emits extra results for split IDs: results sort first by their ID
    prefix (the group's position in :data:`CHECK_ORDER`), then by their
    exact position in :data:`CHECK_ORDER`, with unknown IDs last in
    insertion order.

    :param results: Results in execution order.
    :returns: Results in presentation order.
    """
    exact_rank = {check_id: index for index, check_id in enumerate(CHECK_ORDER)}

    def key(pair: tuple[int, DoctorResult]) -> tuple[int, int, int]:
        index, result = pair
        prefix = result.check_id.split(".")[0]
        prefix_rank = next(
            (
                position
                for position, check_id in enumerate(CHECK_ORDER)
                if check_id.split(".")[0] == prefix
            ),
            len(CHECK_ORDER),
        )
        return prefix_rank, exact_rank.get(result.check_id, len(CHECK_ORDER)), index

    return tuple(result for _, result in sorted(enumerate(results), key=key))


# --- Configuration path checks -----------------------------------------------


def check_config_paths(config: AgentCircusConfig, workspace: Path) -> DoctorResult:
    """Validate the configured host-side paths without changing them.

    Required mount sources (the workspace mount, ``additional_dirs``)
    must exist and be directories; startup would fail without them, so
    a missing one fails. Optional agent harness config directories stay
    a warning, because normal startup already skips them.

    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory.
    :returns: The ``config.paths`` result.
    """
    try:
        mounts = effective_mounts(config, workspace)
    except ConfigurationError as e:
        return DoctorResult(
            "config.paths",
            DoctorStatus.FAIL,
            "The mount configuration is invalid.",
            detail=sanitize_error(e),
            remedy="Fix the mount conflict in .agent-circus/config.toml.",
        )
    failures: list[str] = []
    for host_path, guest in mounts:
        if not os.path.exists(host_path):
            failures.append(
                f"mount source {host_path} (mounted at {guest}) does not exist"
            )
        elif not os.path.isdir(host_path):
            failures.append(
                f"mount source {host_path} (mounted at {guest}) is not a directory"
            )
    warnings: list[str] = []
    home = Path(os.environ.get("HOME", str(Path.home())))
    present = {host for host, _ in resolve_agent_config_mounts(warn_missing=False)}
    for harness, (below_home, _guest) in AGENT_CONFIG_DIR_MOUNTS.items():
        host_dir = home / below_home
        if str(host_dir) in present:
            continue
        warnings.append(
            f"{harness} config directory {host_dir} is missing; "
            "the sandbox starts without it"
        )
    if failures:
        return DoctorResult(
            "config.paths",
            DoctorStatus.FAIL,
            f"{len(failures)} configured host path(s) are missing or invalid.",
            detail="\n".join(failures + warnings) or None,
            remedy="Create the missing directories, or fix the paths in "
            ".agent-circus/config.toml.",
        )
    if warnings:
        return DoctorResult(
            "config.paths",
            DoctorStatus.WARN,
            f"{len(warnings)} optional agent config directory(ies) are missing.",
            detail="\n".join(warnings),
            remedy="Create the directory or log in inside the guest, then "
            "re-create the sandbox to mount it: agent-circus rm -f && "
            "agent-circus up.",
        )
    return DoctorResult(
        "config.paths", DoctorStatus.PASS, "All configured host paths exist."
    )


# --- Workspace checks ---------------------------------------------------------


def check_workspace_worktree(workspace: Path) -> DoctorResult:
    """Detect a linked Git worktree that agent-circus cannot use.

    A linked worktree keeps its Git metadata outside the workspace, so
    Git cannot work inside the sandbox. Startup refuses it, which makes
    the condition a failure.

    :param workspace: Workspace directory.
    :returns: The ``workspace.worktree`` result.
    """
    try:
        ensure_not_linked_worktree(workspace)
    except ConfigurationError as e:
        return DoctorResult(
            "workspace.worktree",
            DoctorStatus.FAIL,
            "The workspace is a linked Git worktree.",
            detail=sanitize_error(e),
            remedy="Run agent-circus from the main checkout.",
        )
    return DoctorResult(
        "workspace.worktree",
        DoctorStatus.PASS,
        "The workspace is not a linked Git worktree.",
    )


def check_workspace_worktrees(workspace: Path) -> DoctorResult:
    """Detect registered Git worktrees that are missing on the host.

    Worktrees created in the sandbox outside every mount exist only in
    the guest; their uncommitted changes are lost when the sandbox is
    removed. The workspace itself still works, so this is a warning.

    :param workspace: Workspace directory.
    :returns: The ``workspace.worktrees`` result.
    """
    missing = find_missing_worktrees(workspace)
    if not missing:
        return DoctorResult(
            "workspace.worktrees",
            DoctorStatus.PASS,
            "All registered Git worktrees exist on the host.",
        )
    return DoctorResult(
        "workspace.worktrees",
        DoctorStatus.WARN,
        f"{len(missing)} registered Git worktree(s) do not exist on the host.",
        detail="\n".join(str(path) for path in missing),
        remedy="Create worktrees below .agent-circus/worktrees/ instead, "
        "and run 'git worktree prune' on the host to drop stale entries.",
    )


def skill_link_inputs(
    config: AgentCircusConfig, workspace: Path
) -> tuple[list[Path], list[tuple[str, str]]]:
    """Return the skill directories and mounts the link check inspects.

    Shared by doctor and the ``up``/``start`` warning so both classify
    skill links against the same mounts. Reads host files only.

    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory.
    :returns: ``(skill directories, sandbox mounts)`` pairs.
    :raises ConfigurationError: If the configured mounts are invalid.
    """
    home = Path(os.environ.get("HOME", str(Path.home())))
    system_mounts = resolve_system_skill_mounts(config, create=False)
    mounts = (
        effective_mounts(config, workspace)
        + resolve_agent_config_mounts(warn_missing=False)
        + resolve_agent_skill_mounts()
        + system_mounts
    )
    skill_dirs = (
        [workspace / d for d in PROJECT_SKILL_DIRS]
        + [Path(host) for host, _ in resolve_agent_skill_mounts()]
        + list(dict.fromkeys(Path(host) for host, _ in system_mounts))
        + [home / d for d in CONFIG_MOUNT_SKILL_DIRS]
    )
    return skill_dirs, mounts


def check_workspace_skill_links(
    config: AgentCircusConfig, workspace: Path
) -> DoctorResult:
    """Detect skill links that do not resolve in the sandbox.

    A broken link means agents in the sandbox cannot load that skill;
    the workspace itself still works, so this is a warning.

    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory.
    :returns: The ``workspace.skill_links`` result.
    """
    try:
        skill_dirs, mounts = skill_link_inputs(config, workspace)
    except ConfigurationError as e:
        return DoctorResult(
            "workspace.skill_links",
            DoctorStatus.SKIP,
            "Skipped: the configured mounts are invalid.",
            detail=sanitize_error(e),
        )
    broken = find_broken_skill_links(skill_dirs, mounts)
    if not broken:
        return DoctorResult(
            "workspace.skill_links", DoctorStatus.PASS, "No broken skill links."
        )
    return DoctorResult(
        "workspace.skill_links",
        DoctorStatus.WARN,
        f"{len(broken)} skill link(s) do not work in the sandbox.",
        detail="\n".join(
            f"{link.path} -> {link.target} ({link.problem})" for link in broken
        ),
        remedy="Use relative links between mounted directories (installers "
        "such as 'npx skills' create them), and reinstall skills whose "
        "target is missing.",
    )


# --- Port checks ---------------------------------------------------------------


def probe_proxy_port(port: int) -> str:
    """Classify what listens on the central proxy port (read-only).

    Opens one TCP connection, sends a single HTTP request with a Host
    that is neither the dashboard nor a daemon route, and reads the
    response head. The agent-circus proxy answers such a request with
    a distinctive ``421 Misdirected Request``; another HTTP server
    answers differently. Never starts or stops anything.

    :param port: Host port to probe.
    :returns: ``"agent-circus"``, ``"other"``, or ``"free"``.
    """
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.0) as sock:
            sock.settimeout(1.0)
            sock.sendall(
                b"GET / HTTP/1.1\r\n"
                b"Host: doctor.probe.invalid\r\n"
                b"Connection: close\r\n\r\n"
            )
            data = sock.recv(1024)
    except OSError:
        return "free"
    if b"Misdirected Request" in data or b"agent-circus" in data:
        return "agent-circus"
    return "other"


def check_ports_proxy(
    port: int, probe: Callable[[int], str] = probe_proxy_port
) -> DoctorResult:
    """Check the host port of the central agent-circus proxy.

    The agent-circus proxy passing the probe passes the check. Another
    process owning the port warns, because the proxy cannot start.
    A free port also warns, because exposed daemon URLs only work with
    a running proxy. Doctor never starts the proxy.

    :param port: Resolved proxy host port.
    :param probe: Port classifier; overridable for tests.
    :returns: The ``ports.proxy`` result.
    """
    state = probe(port)
    if state == "agent-circus":
        return DoctorResult(
            "ports.proxy",
            DoctorStatus.PASS,
            f"The agent-circus proxy is listening on port {port}.",
        )
    if state == "other":
        return DoctorResult(
            "ports.proxy",
            DoctorStatus.WARN,
            f"Port {port} is used by another process; the agent-circus "
            "proxy cannot start.",
            remedy="Stop the other process, or start the proxy on another "
            "port: agent-circus proxy --port <port>.",
        )
    return DoctorResult(
        "ports.proxy",
        DoctorStatus.WARN,
        f"The agent-circus proxy is not running on port {port}.",
        remedy="Start it with: agent-circus proxy",
    )


def check_ports_forwarded(
    config: AgentCircusConfig,
    *,
    owned_ports: frozenset[tuple[str, int, str]] = frozenset(),
) -> DoctorResult:
    """Check that the configured host ports are free to bind.

    Ports held by the workspace's own running sandbox are expected
    bindings and are not reported. Anything else holding a configured
    port only warns: the boot may still work, and ownership cannot be
    established safely.

    :param config: Resolved agent-circus configuration.
    :param owned_ports: ``(host, host_port, protocol)`` triples already
        published by the workspace sandbox.
    :returns: The ``ports.forwarded`` result.
    """
    if not config.port_forwards:
        return DoctorResult(
            "ports.forwarded", DoctorStatus.PASS, "No host ports are configured."
        )
    occupied = [
        forward
        for forward in find_occupied_ports(config.port_forwards)
        if (forward.host, forward.host_port, forward.protocol) not in owned_ports
    ]
    if not occupied:
        return DoctorResult(
            "ports.forwarded",
            DoctorStatus.PASS,
            "All configured host ports are free.",
        )
    detail = "\n".join(
        f"{f.host}:{f.host_port} -> {f.guest_port}/{f.protocol}" for f in occupied
    )
    return DoctorResult(
        "ports.forwarded",
        DoctorStatus.WARN,
        f"{len(occupied)} configured host port(s) are already bound by "
        "another process.",
        detail=detail,
        remedy="Stop the other process (another VM or sandbox?), or change "
        "host_port in the [[port_forwards]] entry.",
    )
