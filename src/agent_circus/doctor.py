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
import platform as _platform
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from . import __version__
from .config import AgentCircusConfig, load_config, sandbox_name_for_workspace
from .exceptions import AgentCircusError
from .msb import (
    MsbInvoker,
    expected_msb_version,
    is_bundled_msb,
    probe_version,
    resolve_msb_binary,
)
from .sandbox import build_list_args, parse_sandbox_list_output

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
    return context


#: The checks in their fixed, stable order. The order is part of the
#: feature contract and is covered by tests.
CHECK_ORDER: tuple[str, ...] = (
    "host.platform",
    "host.git",
    "config.parse",
    "msb.binary",
    "msb.version",
    "msb.storage",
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
        check_msb_binary(context.binary, context.binary_error, verbose=context.verbose),
    ]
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
