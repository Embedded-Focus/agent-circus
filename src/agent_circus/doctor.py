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
   binary, one sandbox list and one saved config through the SDK
   gateway, and one ``msb inspect`` for the live-config shadow check)
   so every check works from the same snapshot, and never runs a
   state-changing command.

Redaction contract: results carry names, paths, ports, and versions,
but never environment variable values, key material, tokens, or file
contents. Subprocess output is reduced to short fixed summaries at the
probe boundary; :func:`safe_error_detail` is the single place where an
exception becomes report text.
"""

from __future__ import annotations

import asyncio
import logging
import os
import platform as _platform
import shutil
import socket
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from . import __version__
from .base_image import StoredBase
from .composite import CompositeStatus, composite_status, stored_base_for
from .config import (
    INIT_NONE,
    AgentCircusConfig,
    docker_enabled,
    effective_mounts,
    exposed_routes,
    load_config,
    resolve_proxy_port,
    resolve_shadow_masks,
)
from .daemons import build_status_script, parse_status_output
from .drift import (
    data_store_drift_problems,
    disk_drift_problems,
    host_cas_drift,
    missing_agent_config_mounts,
    missing_agent_skill_mounts,
    port_forwards_match,
    shadow_mask_problems,
    worktree_mirror_mount_missing,
)
from .exceptions import (
    AgentCircusError,
    ConfigurationError,
    HarnessError,
    MsbNotFoundError,
    MsbPathConflictError,
    MsbPathNotFoundError,
)
from .exec_ import (
    S6_PID1_COMM,
    host_cas_probe_command,
    ssh_agent_probe_command,
)
from .gitworktree import (
    ensure_not_linked_worktree,
    find_missing_worktrees,
)
from .harness import (
    SelectedHarnesses,
    collect_sandbox_mounts,
    resolve_agent_config_mounts,
    resolve_agent_skill_mounts,
    resolve_harness_settings,
    select_harnesses,
    with_harnesses,
)
from .hostports import find_occupied_ports
from .msb import (
    RUNTIME_INCOMPLETE_NEEDLE,
    RUNTIME_INCOMPLETE_REMEDY,
    KvmProblem,
    MsbCommandError,
    MsbInvoker,
    expected_msb_version,
    is_bundled_msb,
    kvm_access_problem,
    probe_version,
    remediation_hint,
    resolve_msb_binary_details,
)
from .msb_sdk import MsbGateway, MsbSdkGateway
from .oci.state import BaseImageState, default_state_path, load_base_state
from .projects import (
    CANONICAL_GUEST_PROJECT_ROOT,
    ProjectIdentity,
    classify_project_sandbox,
    project_root_mount_sources,
    resolve_project_identity,
    same_host_path,
)
from .sandbox import (
    build_inspect_args,
    parse_inspect_bind_mounts,
    parse_inspect_disk_config,
    parse_inspect_mask_mounts,
    parse_inspect_named_volumes,
    parse_inspect_ports_ordered,
    router_forward,
    sandbox_image,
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


def safe_error_detail(error: BaseException, limit: int = _MAX_DETAIL_CHARS) -> str:
    """Return allowlisted diagnostic detail without command output.

    This is the single boundary where an exception becomes report text.
    Raw stderr, stdout, and unknown exception messages are untrusted:
    they can carry tokens, key material, or file contents, so they never
    enter a report. Each known exception type contributes only
    repository-owned facts:

    - ``MsbCommandError``: the return code, plus a static remediation
      hint when the (untrusted) stderr matches a known failure. The hint
      text itself is repository-owned, never echoed stderr.
    - ``MsbNotFoundError``: the repository's installation guidance.
    - ``ConfigurationError``: a fixed pointer to the configuration
      files; the type does not distinguish structural text from a raw
      configuration value.
    - ``OSError`` and unknown types: the exception class name and a
      fixed description.

    The length limit is defense in depth only; it is not the redaction
    mechanism.

    :param error: The caught exception.
    :param limit: Maximum character count.
    :returns: A single-line, safe detail string.
    """
    if isinstance(error, MsbCommandError):
        parts = [f"msb command failed (exit code {error.returncode})"]
        hint = remediation_hint(error.stderr or "")
        if hint:
            # The hint texts end with a period; the join below adds the
            # sentence separator, so drop the hint's own one first.
            parts.append(hint.removeprefix(" Hint:").strip().rstrip("."))
        text = ". ".join(parts) + "."
    elif isinstance(error, MsbPathNotFoundError):
        text = (
            "MSB_PATH points to a msb binary that does not exist. Run "
            "'agent-circus version' to see the exact path."
        )
    elif isinstance(error, MsbNotFoundError):
        text = (
            "No msb binary was found. Install the 'microsandbox' Python "
            "package (it bundles msb), put msb on PATH, or set [msb] "
            "binary in the config file."
        )
    elif isinstance(error, MsbPathConflictError):
        text = (
            "MSB_PATH and the configured [msb] binary point to "
            "different msb binaries. Run 'agent-circus version' to see "
            "the exact paths."
        )
    elif isinstance(error, ConfigurationError):
        text = (
            "The configuration could not be read or parsed. Doctor hides "
            "the detailed parse error because it can quote configuration "
            "values. Open .agent-circus/config.toml or the user config "
            "~/.config/agent-circus/config.toml to find the problem, or "
            "run another agent-circus command for the exact message."
        )
    elif isinstance(error, OSError):
        text = f"{type(error).__name__}: a host system error occurred."
    else:
        text = f"{type(error).__name__}: an unexpected error occurred."
    return text[:limit]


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


def check_host_kvm(
    problem: Callable[[], KvmProblem | None] = kvm_access_problem,
) -> DoctorResult:
    """Check that the current user can read and write ``/dev/kvm``.

    A sandbox cannot boot without KVM, so this is a failure, not a
    warning. The check only applies on Linux; on other platforms
    :func:`kvm_access_problem` reports no problem.

    :param problem: Returns the KVM problem, or ``None`` when KVM is
        usable. Overridable for tests.
    :returns: The ``host.kvm`` result.
    """
    kvm = problem()
    if kvm is None:
        return DoctorResult(
            "host.kvm", DoctorStatus.PASS, "The current user can use /dev/kvm."
        )
    return DoctorResult("host.kvm", DoctorStatus.FAIL, kvm.summary, remedy=kvm.remedy)


def check_config_parse(
    config: AgentCircusConfig | None,
    config_error: str | None,
) -> DoctorResult:
    """Report whether the merged configuration could be loaded.

    Harness definition errors are reported by ``harness.definitions``
    instead, so each error shows once.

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


def check_harness_definitions(
    config: AgentCircusConfig | None,
    harnesses: SelectedHarnesses | None,
    harness_error: str | None,
) -> DoctorResult:
    """Report whether every selected harness definition loads.

    :param config: The loaded configuration, or ``None`` when invalid;
        without a configuration the harness selection never ran.
    :param harnesses: The selected harnesses, or ``None`` on failure.
    :param harness_error: Sanitized harness selection error, if any.
    :returns: The ``harness.definitions`` result.
    """
    if config is None:
        return skip_result(
            "harness.definitions", "Skipped: the configuration is invalid."
        )
    if harnesses is None or harness_error is not None:
        return DoctorResult(
            "harness.definitions",
            DoctorStatus.FAIL,
            "A harness definition or the harness selection is invalid.",
            detail=harness_error,
            remedy=(
                "Fix the harness definition or the [harnesses] table in the config."
            ),
        )
    listed = ", ".join(
        f"{selected.name} ({selected.definition.source})"
        for selected in harnesses.harnesses
    )
    return DoctorResult(
        "harness.definitions", DoctorStatus.PASS, f"Harnesses: {listed}."
    )


def check_harness_settings(
    config: AgentCircusConfig | None,
    harnesses: SelectedHarnesses | None,
    harness_error: str | None,
    environ: Mapping[str, str] | None = None,
) -> DoctorResult:
    """Report whether the selected harness settings have values.

    The detail lists every setting of every enabled harness as ``set``
    or ``not set``. It never shows a value, also not for a non-secret
    setting, because a URL can contain a password.

    :param config: The loaded configuration, or ``None`` when invalid.
    :param harnesses: The selected harnesses, or ``None`` on failure.
    :param harness_error: Sanitized harness selection error, if any.
    :param environ: Host environment mapping for secret values,
        defaults to :data:`os.environ`.
    :returns: The ``harness.settings`` result.
    """
    if config is None or harnesses is None or harness_error is not None:
        return skip_result(
            "harness.settings", "Skipped: the harness selection is invalid."
        )
    if not any(selected.definition.settings for selected in harnesses.harnesses):
        return DoctorResult(
            "harness.settings",
            DoctorStatus.PASS,
            "No enabled harness has settings.",
        )
    values, missing = resolve_harness_settings(config.harnesses, harnesses, environ)
    lines: list[str] = []
    for selected in harnesses.harnesses:
        resolved = values.get(selected.name, {})
        for setting in selected.definition.settings:
            state = "set" if setting.name in resolved else "not set"
            lines.append(f"{selected.name}.{setting.name}: {state}")
    detail = "\n".join(lines)
    if missing:
        count = sum(len(items) for items in missing.values())
        return DoctorResult(
            "harness.settings",
            DoctorStatus.FAIL,
            f"{count} required harness setting(s) have no value.",
            detail=detail,
            remedy=(
                "Set the values in [harnesses.<name>.settings] or in the host "
                "variables. agent-circus harness list shows the settings."
            ),
        )
    return DoctorResult(
        "harness.settings",
        DoctorStatus.PASS,
        "All required harness settings have a value.",
        detail=detail,
    )


#: Fix hints for a failed msb binary resolution, keyed by the error
#: kind that :func:`msb_binary_error_kind` reports. The default covers
#: the plain "no binary found" case.
MSB_BINARY_REMEDIES: dict[MsbBinaryErrorKind, str] = {
    "msb-path-conflict": (
        "Unset MSB_PATH, or set [msb] binary in the config file to the same msb binary."
    ),
    "msb-path-missing": (
        "Set MSB_PATH to an existing msb binary, or unset it and set "
        "[msb] binary in the config file instead."
    ),
}

MSB_BINARY_REMEDY_DEFAULT = (
    "Install the 'microsandbox' Python package (it bundles msb), "
    "put msb on PATH, or set [msb] binary in the config file."
)


#: Kind of a failed msb binary resolution, as :func:`msb_binary_error_kind`
#: reports it. The kind selects the fix hint.
MsbBinaryErrorKind = Literal["msb-path-conflict", "msb-path-missing", "not-found"]


def msb_binary_error_kind(error: BaseException) -> MsbBinaryErrorKind:
    """Classify a failed msb binary resolution for the fix hint.

    The classification is type-based, because the report detail is
    sanitized text that cannot carry the cause.

    :param error: The caught resolution error.
    :returns: The error kind; ``"not-found"`` covers the plain "no
        binary found" case.
    """
    if isinstance(error, MsbPathConflictError):
        return "msb-path-conflict"
    if isinstance(error, MsbPathNotFoundError):
        return "msb-path-missing"
    return "not-found"


def check_msb_binary(
    binary: Path | None,
    binary_error: str | None,
    *,
    verbose: bool,
    binary_source: str | None = None,
    binary_error_kind: MsbBinaryErrorKind | None = None,
) -> DoctorResult:
    """Report whether an ``msb`` binary could be resolved.

    The remedy names the cause: a ``MSB_PATH``/``[msb] binary``
    conflict points at the conflict, a missing ``MSB_PATH`` file at
    the environment variable, and everything else at the default
    install options.

    :param binary: The resolved binary path, or ``None`` on failure.
    :param binary_error: Sanitized error text when resolution failed.
    :param verbose: Add the resolved path as detail.
    :param binary_source: Name of the resolution source (for example
        ``"MSB_PATH"`` or ``"[msb] binary"``), or ``None`` when unknown.
    :param binary_error_kind: Kind of the resolution failure, from
        :func:`msb_binary_error_kind`; ``None`` when unknown.
    :returns: The ``msb.binary`` result.
    """
    if binary is None:
        return DoctorResult(
            "msb.binary",
            DoctorStatus.FAIL,
            "The msb binary could not be resolved.",
            detail=binary_error,
            remedy=MSB_BINARY_REMEDIES.get(
                binary_error_kind or "", MSB_BINARY_REMEDY_DEFAULT
            ),
        )
    detail = None
    if verbose:
        detail = f"Resolved msb binary: {binary}"
        if binary_source is not None:
            detail = f"{detail} (from {binary_source})"
    return DoctorResult(
        "msb.binary",
        DoctorStatus.PASS,
        "msb binary found.",
        detail=detail,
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


def check_msb_runtime(
    sandboxes: list[SandboxInfo] | None, list_error: str | None
) -> DoctorResult:
    """Report whether the microsandbox runtime answers the SDK.

    The reachability probe: one sandbox list through the gateway. The
    SDK talks to the same runtime the ``msb`` binary starts, so a
    failure here means no agent-circus command can reach a sandbox. An
    incomplete runtime (the SDK rejects the selected binary because its
    libkrunfw library is missing) is a finding with its own remedy, not
    a crash.

    :param sandboxes: Gateway list entries, or ``None`` when the list
        failed.
    :param list_error: Sanitized list error, if any.
    :returns: The ``msb.runtime`` result.
    """
    if list_error is not None or sandboxes is None:
        remedy = "Check that the msb runtime works: agent-circus msb list"
        if list_error is not None and RUNTIME_INCOMPLETE_NEEDLE in list_error:
            remedy = RUNTIME_INCOMPLETE_REMEDY
        return DoctorResult(
            "msb.runtime",
            DoctorStatus.FAIL,
            "The microsandbox runtime did not answer the sandbox list.",
            detail=list_error,
            remedy=remedy,
        )
    return DoctorResult(
        "msb.runtime",
        DoctorStatus.PASS,
        f"The microsandbox runtime answers ({len(sandboxes)} sandbox(es) known).",
    )


def check_msb_storage(
    sandboxes: list[SandboxInfo] | None,
    list_error: str | None,
) -> DoctorResult:
    """Report whether msb can read its sandbox storage.

    A successful sandbox list through the gateway proves that the
    runtime can read its selected storage. A known ownership or
    permission error fails with the matching remediation hint from
    :mod:`agent_circus.msb`; the gateway maps SDK errors to the same
    hints (spike G12, proven by manual test M24).

    :param sandboxes: Gateway list entries, or ``None`` when the list
        failed.
    :param list_error: Sanitized list error, if any.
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


def check_image_base(
    reference: str | None,
    stored: StoredBase | None,
    state: BaseImageState | None,
) -> DoctorResult:
    """Report whether a base image is stored for the configured reference.

    The check reads only the state file and the blob cache; it never
    uses the network. When the state file names another reference, the
    detail says which base is stored instead.

    :param reference: Configured base image reference, or ``None`` when
        the configuration is invalid.
    :param stored: The usable stored base for *reference*, or ``None``.
    :param state: The raw state file content, or ``None`` when it does
        not hold a usable state.
    :returns: The ``image.base`` result.
    """
    if reference is None:
        return skip_result("image.base", "Skipped: the configuration is invalid.")
    if stored is None:
        detail = None
        if state is not None and state.reference != reference:
            detail = f"The stored base is {state.reference}."
        return DoctorResult(
            "image.base",
            DoctorStatus.WARN,
            f"No base image is stored for {reference}.",
            detail=detail,
            remedy="Run: agent-circus image pull",
        )
    assert state is not None
    hex12 = stored.image.manifest_digest.removeprefix("sha256:")[:12]
    return DoctorResult(
        "image.base",
        DoctorStatus.PASS,
        f"Base image {reference} is stored (image-api {stored.image_api}, "
        f"{hex12}, pulled {state.pulled_at}).",
    )


async def check_image_composite(
    gateway: MsbGateway | None, status: CompositeStatus
) -> DoctorResult:
    """Report whether the current composite image is in the msb cache.

    When the tag is unknown, the warning names the reason: no stored
    base, a harness without a cached layer, or a harness that does not
    support the base image-api. A missing image warns (instead of
    failing), because doctor is read-only and ``agent-circus build``
    fixes the condition.

    :param gateway: The SDK gateway, or ``None`` when msb is
        unavailable.
    :param status: The composite status of the workspace.
    :returns: The ``image.composite`` result.
    """
    tag = status.tag
    if tag is None:
        if status.base is None:
            summary = "The image is not prepared: no base image is stored."
        elif status.unsupported:
            names = ", ".join(status.unsupported)
            verb = (
                "does not support" if len(status.unsupported) == 1 else "do not support"
            )
            api = status.base.image_api
            summary = (
                f"The image is not prepared: {names} {verb} the base image-api {api}."
            )
        else:
            names = ", ".join(status.missing_layers)
            summary = f"The image is not prepared: no layer for {names}."
        return DoctorResult(
            "image.composite",
            DoctorStatus.WARN,
            summary,
            remedy="Run: agent-circus build",
        )
    assert gateway is not None
    try:
        present = await gateway.image_exists(tag)
    except AgentCircusError as e:
        return DoctorResult(
            "image.composite",
            DoctorStatus.SKIP,
            "Skipped: msb image inspect failed.",
            detail=safe_error_detail(e),
        )
    if present:
        return DoctorResult(
            "image.composite",
            DoctorStatus.PASS,
            f"Image {tag} is in the msb cache.",
        )
    return DoctorResult(
        "image.composite",
        DoctorStatus.WARN,
        f"Image {tag} is not in the msb cache.",
        remedy="Run: agent-circus build",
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
    :ivar binary_source: Name of the source that selected the binary,
        or ``None`` when the resolution failed.
    :ivar binary_error: Sanitized binary resolution error, if any.
    :ivar binary_error_kind: Kind of the resolution failure (see
        :func:`msb_binary_error_kind`), or ``None`` when the
        resolution succeeded.
    :ivar gateway: SDK gateway pinned to *binary*, or ``None`` when the
        binary resolution failed. Set by :func:`collect_results`.
    :ivar sandboxes: All sandboxes from the gateway list, or ``None``
        when the list failed or msb is unavailable.
    :ivar list_error: Sanitized sandbox list error, if any.
    :ivar sandbox: This workspace's sandbox entry, or ``None``.
    :ivar saved_config: The sandbox's saved config as an inspect-shaped
        JSON document (from the gateway), or ``None`` when the sandbox
        does not exist or the read failed.
    :ivar active_config: Raw ``msb inspect`` output of the workspace
        sandbox, or ``None``. Fetched only for a running sandbox with
        configured shadow masks: the live ``active_config`` mounts have
        no SDK view (gap G1), so that one read stays on the binary.
    :ivar inspect_error: Sanitized saved-config or inspect error, if any.
    :ivar published_ports: The workspace sandbox's published port
        mappings as ``(host, host_port, guest_port, protocol)`` tuples,
        or ``None`` when unknown.
    :ivar identity: Public and internal project name of this workspace,
        or ``None`` when no canonical project name can be resolved.
    :ivar project_invalid_reason: Why the existing sandbox is not a
        valid agent-circus project (missing or ambiguous project-root
        mount), or ``None``.
    :ivar recorded_workspace: Host workspace recorded in the sandbox's
        project-root mount, or ``None`` when unknown.
    :ivar image_tag: The current composite tag, or ``None`` when the
        harness selection failed or the image is not prepared.
    :ivar composite: The composite status of the workspace, or ``None``
        when the configuration or the harness selection failed.
    :ivar stored_base: The usable stored base of the configured
        reference, or ``None``.
    :ivar base_state: The raw base image state file content, or
        ``None`` when it does not hold a usable state.
    :ivar harnesses: The selected harnesses, or ``None`` when the
        selection failed.
    :ivar harness_error: Sanitized harness selection error, if any.
    """

    workspace: Path
    verbose: bool = False
    config: AgentCircusConfig | None = None
    config_error: str | None = None
    harnesses: SelectedHarnesses | None = None
    harness_error: str | None = None
    binary: Path | None = None
    binary_source: str | None = None
    binary_error: str | None = None
    binary_error_kind: MsbBinaryErrorKind | None = None
    gateway: MsbGateway | None = None
    sandboxes: list[SandboxInfo] | None = None
    list_error: str | None = None
    sandbox: SandboxInfo | None = None
    saved_config: str | None = None
    active_config: str | None = None
    inspect_error: str | None = None
    published_ports: tuple[tuple[str, int, int, str], ...] | None = None
    identity: ProjectIdentity | None = None
    project_invalid_reason: str | None = None
    recorded_workspace: Path | None = None
    image_tag: str | None = None
    composite: CompositeStatus | None = None
    stored_base: StoredBase | None = None
    base_state: BaseImageState | None = None


def build_context(workspace: Path, *, verbose: bool = False) -> DoctorContext:
    """Gather the host-side inputs for a doctor run (read-only).

    Runs the same load/resolution steps as the other workspace
    commands, converts every expected failure into a context field,
    and never raises for environmental problems. Binary resolution
    still runs without a config. The runtime reads (sandbox list,
    saved config) happen in :func:`collect_results`, inside the
    command's one event loop.

    :param workspace: Workspace directory.
    :param verbose: Whether safe diagnostic detail should be included.
    :returns: The populated context.
    """
    context = DoctorContext(workspace=workspace.absolute(), verbose=verbose)
    try:
        context.config = load_config(context.workspace)
    except AgentCircusError as e:
        context.config_error = safe_error_detail(e)
    if context.config is not None:
        try:
            harnesses = select_harnesses(context.config.harnesses, context.workspace)
            context.config = with_harnesses(context.config, harnesses)
            context.harnesses = harnesses
        except HarnessError as e:
            context.harness_error = safe_error_detail(e)
        context.stored_base = stored_base_for(context.config)
        try:
            context.identity = resolve_project_identity(
                context.config, context.workspace
            )
        except AgentCircusError as e:
            logger.debug(
                "No project identity for workspace %s: %s", context.workspace, e
            )
    context.base_state = load_base_state(default_state_path())
    if context.config is not None and context.harnesses is not None:
        context.composite = composite_status(context.config, context.harnesses)
        context.image_tag = context.composite.tag
    try:
        details = resolve_msb_binary_details(
            context.config.binary if context.config else None
        )
    except AgentCircusError as e:
        context.binary_error = safe_error_detail(e)
        context.binary_error_kind = msb_binary_error_kind(e)
    else:
        context.binary = details.path
        context.binary_source = details.source
    return context


async def _fetch_runtime_facts(context: DoctorContext) -> None:
    """Read the sandbox list and the workspace sandbox's config.

    The one place doctor talks to the runtime: the SDK gateway list
    feeds the storage and runtime checks and the sandbox discovery,
    the gateway saved config feeds the static drift checks, and one
    binary inspect feeds the live ``active_config`` mounts of the
    shadow check (gap G1: the SDK has no live-config view). A failing
    step becomes a context field; the later steps that need it skip.

    :param context: Context to fill; must have run through
        :func:`build_context`.
    """
    if context.binary is None:
        return
    try:
        context.gateway = MsbSdkGateway(context.binary)
    except Exception as e:  # ruff: ignore[catch-exception-or-base-exception] - a broken runtime is a finding
        context.list_error = safe_error_detail(e)
        return
    try:
        context.sandboxes = await context.gateway.list_sandboxes()
    except AgentCircusError as e:
        context.list_error = safe_error_detail(e)
        return
    except Exception as e:  # ruff: ignore[catch-exception-or-base-exception] - a broken runtime is a finding
        context.list_error = safe_error_detail(e)
        return
    if context.identity is None:
        return
    context.sandbox = next(
        (s for s in context.sandboxes if s.name == context.identity.sandbox_name),
        None,
    )
    if context.sandbox is None or context.gateway is None:
        return
    try:
        context.saved_config = await context.gateway.saved_config(context.sandbox.name)
        context.published_ports = tuple(
            parse_inspect_ports_ordered(context.saved_config)
        )
    except AgentCircusError as e:
        context.inspect_error = safe_error_detail(e)
        return
    except Exception as e:  # ruff: ignore[catch-exception-or-base-exception] - a broken runtime is a finding
        context.inspect_error = safe_error_detail(e)
        return
    # Classify the sandbox with the shared ownership rule so doctor
    # never treats a foreign or malformed VM as this workspace's
    # project.
    try:
        binds = parse_inspect_bind_mounts(context.saved_config)
    except ConfigurationError as e:
        context.project_invalid_reason = safe_error_detail(e)
        return
    sources = project_root_mount_sources(binds)
    if classify_project_sandbox(context.sandbox.name, binds) is None:
        context.project_invalid_reason = (
            f"the sandbox has no unique bind mount at {CANONICAL_GUEST_PROJECT_ROOT}"
            if len(sources) != 1
            else "the sandbox name is not a valid agent-circus project name"
        )
    else:
        context.recorded_workspace = Path(sources[0])
    assert context.config is not None
    if not (
        _sandbox_is_running(context.sandbox)
        and context.config.shadow
        and context.project_invalid_reason is None
    ):
        return
    # The shadow check judges a running sandbox by its live mounts,
    # which only the binary inspect document carries (G1). This is the
    # doctor run's single binary inspect read.
    try:
        context.active_config = await _fetch_active_config(
            context.binary, context.sandbox.name
        )
    except AgentCircusError as e:
        context.inspect_error = safe_error_detail(e)
    except Exception as e:  # ruff: ignore[catch-exception-or-base-exception] - a broken binary is a finding
        context.inspect_error = safe_error_detail(e)


async def _fetch_active_config(binary: Path, name: str) -> str:
    """Read the sandbox's live config through one binary inspect.

    The remaining direct ``msb inspect`` call in doctor: the shadow
    check needs ``active_config`` for a running sandbox, which the SDK
    does not expose (gap G1).

    :param binary: Resolved msb binary.
    :param name: Sandbox name to inspect.
    :returns: Raw ``msb inspect --format json`` output.
    :raises MsbCommandError: If the inspect fails.
    """
    invoker = MsbInvoker(binary)
    result = await asyncio.to_thread(invoker.run, build_inspect_args(name))
    return result.stdout


#: The checks in their fixed, stable order. The order is part of the
#: feature contract and is covered by tests.
CHECK_ORDER: tuple[str, ...] = (
    "host.platform",
    "host.git",
    "host.kvm",
    "config.parse",
    "harness.definitions",
    "harness.settings",
    "config.paths",
    "workspace.worktree",
    "workspace.worktrees",
    "workspace.skill_links",
    "msb.binary",
    "msb.version",
    "msb.runtime",
    "msb.storage",
    "image.base",
    "image.composite",
    "ports.forwarded",
    "ports.proxy",
    "sandbox.exists",
    "sandbox.state",
    "sandbox.image",
    "sandbox.ports",
    "sandbox.disks",
    "sandbox.mounts",
    "sandbox.shadow",
    "sandbox.host_cas",
    "sandbox.exec",
    "sandbox.init",
    "sandbox.docker",
    "sandbox.ssh_agent",
    "sandbox.daemons",
    "sandbox.router",
)


async def collect_results(context: DoctorContext) -> tuple[DoctorResult, ...]:
    """Run all checks in fixed order and collect their results.

    The runtime reads (sandbox list, saved config, the one live-config
    inspect) run first, inside the command's one event loop. Every
    check is independent: an expected environmental failure becomes
    one result and later checks still run. Checks whose prerequisite
    failed return ``SKIP`` results instead.

    :param context: Shared inputs for this run (from
        :func:`build_context`).
    :returns: All results in :data:`CHECK_ORDER` order.
    """
    await _fetch_runtime_facts(context)
    results = [
        check_host_platform(),
        check_host_git(),
        check_host_kvm(),
        check_config_parse(context.config, context.config_error),
        check_harness_definitions(
            context.config, context.harnesses, context.harness_error
        ),
        check_harness_settings(
            context.config, context.harnesses, context.harness_error
        ),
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
                check_config_paths(
                    context.config, context.workspace, context.harnesses
                ),
                check_workspace_skill_links(context.config, context.workspace),
            )
        )
        owned = frozenset()
        if (
            context.sandbox is not None
            and _sandbox_is_running(context.sandbox)
            and context.published_ports is not None
        ):
            # Only a running sandbox owns a listening host socket. An
            # inspect document is configuration data, not proof that a
            # process currently holds the port.
            owned = frozenset(
                (host, host_port, protocol)
                for host, host_port, _guest, protocol in context.published_ports
            )
        results.append(check_ports_forwarded(context.config, owned_ports=owned))
    results.extend(
        (
            check_workspace_worktree(context.workspace),
            check_workspace_worktrees(context.workspace),
            check_msb_binary(
                context.binary,
                context.binary_error,
                verbose=context.verbose,
                binary_source=context.binary_source,
                binary_error_kind=context.binary_error_kind,
            ),
        )
    )
    if context.binary is None:
        results.extend(
            (
                skip_result("msb.version", "Skipped: no msb binary was found."),
                skip_result("msb.runtime", "Skipped: no msb binary was found."),
                skip_result("msb.storage", "Skipped: no msb binary was found."),
                skip_result("image.composite", "Skipped: no msb binary was found."),
            )
        )
    else:
        results.extend(
            (
                check_msb_version(context.binary),
                check_msb_runtime(context.sandboxes, context.list_error),
                check_msb_storage(context.sandboxes, context.list_error),
            )
        )
    results.append(
        check_image_base(
            context.config.image.base if context.config else None,
            context.stored_base,
            context.base_state,
        )
    )
    # Without msb the composite check already skipped above; the status
    # needs a valid configuration and a working harness selection.
    if context.binary is not None:
        if context.config is None:
            results.append(
                skip_result("image.composite", "Skipped: the configuration is invalid.")
            )
        elif context.harnesses is None:
            results.append(
                DoctorResult(
                    "image.composite",
                    DoctorStatus.SKIP,
                    "Skipped: the harness selection failed.",
                    detail=context.harness_error,
                )
            )
        else:
            if context.gateway is None:
                results.append(
                    skip_result(
                        "image.composite", "Skipped: the runtime is unavailable."
                    )
                )
            else:
                assert context.composite is not None
                results.append(
                    await check_image_composite(context.gateway, context.composite)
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
                    detail=safe_error_detail(e),
                )
            )
        else:
            needed = bool(exposed_routes(context.config.daemons))
            results.append(check_ports_proxy(proxy_port, needed=needed))
    results.extend(await _collect_sandbox_results(context))
    return _order_results(results)


async def _collect_sandbox_results(context: DoctorContext) -> list[DoctorResult]:
    """Run the sandbox group for one doctor run.

    The group needs a valid configuration (for the sandbox name and the
    drift comparisons) and a readable sandbox list (for discovery).
    With an absent sandbox only ``sandbox.exists`` reports; everything
    else skips. Runtime probes run only in a running sandbox. Static
    drift (ports, disks, mounts) is checked from the already-fetched
    saved config whenever it is readable.

    :param context: Shared inputs for this run.
    :returns: The sandbox group results in execution order.
    """
    if context.config is None or context.sandboxes is None:
        reason = (
            "Skipped: the configuration is invalid."
            if context.config is None
            else "Skipped: the sandbox list is unavailable."
        )
        return [skip_result(check_id, reason) for check_id in _SANDBOX_CHECK_IDS]
    assert context.config is not None
    if context.gateway is None:
        return [
            skip_result(check_id, "Skipped: the runtime is unavailable.")
            for check_id in _SANDBOX_CHECK_IDS
        ]
    if context.identity is None:
        return [
            skip_result(check_id, "Skipped: the project name is invalid.")
            for check_id in _SANDBOX_CHECK_IDS
        ]
    name = context.identity.sandbox_name
    sandbox = context.sandbox
    if sandbox is None:
        return [
            check_sandbox_exists(name, None, discoverable=True),
            *(
                skip_result(check_id, "Skipped: the sandbox does not exist yet.")
                for check_id in _SANDBOX_CHECK_IDS[1:]
            ),
        ]
    assert sandbox is not None and context.gateway is not None
    if context.project_invalid_reason is not None:
        # Fail closed: the sandbox carries the project's name but is not
        # a valid agent-circus project, so none of its settings are
        # meaningful for this workspace.
        return [
            DoctorResult(
                "sandbox.exists",
                DoctorStatus.FAIL,
                f"Sandbox {name} is not a valid agent-circus project.",
                detail=context.project_invalid_reason,
                remedy="Re-create it with agent-circus: agent-circus rm -f "
                "&& agent-circus up",
            ),
            *(
                skip_result(
                    check_id,
                    "Skipped: the sandbox is not a valid agent-circus project.",
                )
                for check_id in _SANDBOX_CHECK_IDS[1:]
            ),
        ]
    if not same_host_path(context.workspace, context.recorded_workspace):
        recorded = (
            str(context.recorded_workspace)
            if context.recorded_workspace is not None
            else "unknown"
        )
        return [
            DoctorResult(
                "sandbox.exists",
                DoctorStatus.FAIL,
                f"Project {context.identity.project_name!r} belongs to "
                f"workspace {recorded}, not {context.workspace}.",
                remedy="Run doctor from the recorded workspace, or give "
                "this workspace its own project: [project] name = "
                '"personal-learning" in .agent-circus/config.toml.',
            ),
            *(
                skip_result(
                    check_id,
                    "Skipped: the sandbox belongs to another workspace.",
                )
                for check_id in _SANDBOX_CHECK_IDS[1:]
            ),
        ]
    running = _sandbox_is_running(sandbox)
    gateway = context.gateway
    assert gateway is not None
    # The shadow check judges a running sandbox by its live mounts
    # (the one binary inspect read) and a stopped one by its saved
    # config; see :func:`_mask_document`.
    mask_doc, mask_active = _mask_document(context, running)
    return [
        check_sandbox_exists(name, sandbox, discoverable=True),
        check_sandbox_state(name, sandbox),
        check_sandbox_image(name, sandbox, context.image_tag),
        check_sandbox_ports(context.config, context.published_ports),
        check_sandbox_disks(
            context.config,
            name,
            context.saved_config,
            data_stores_complete=context.harnesses is not None,
        ),
        check_sandbox_mounts(
            context.config,
            context.workspace,
            context.saved_config,
            context.harnesses,
        ),
        check_sandbox_shadow(
            context.config,
            context.workspace,
            mask_doc,
            context.harnesses,
            active=mask_active,
        ),
        await check_sandbox_host_cas(gateway, context.config, name, running=running),
        await check_sandbox_exec(gateway, name, running=running),
        await check_sandbox_init(gateway, context.config, name, running=running),
        await check_sandbox_docker(gateway, context.config, name, running=running),
        await check_sandbox_ssh_agent(gateway, context.config, name, running=running),
        await check_sandbox_daemons(gateway, context.config, name, running=running),
        await check_sandbox_router(
            gateway,
            context.config,
            name,
            running=running,
            published_ports=context.published_ports,
        ),
    ]


def _mask_document(context: DoctorContext, running: bool) -> tuple[str | None, bool]:
    """Return the inspect document the shadow check reads, and its state.

    A running sandbox with configured masks is judged by its live
    ``active_config`` mounts, which only the binary inspect document
    carries (gap G1). If that read failed, the document is ``None``: the
    saved config could show a mask that the running sandbox lacks. In
    all other cases the saved config from the gateway is enough.

    :param context: Shared inputs for this run.
    :param running: Whether the workspace sandbox is running.
    :returns: The document and whether it carries the live mounts.
    """
    assert context.config is not None
    if running and context.config.shadow:
        return context.active_config, True
    return context.saved_config, False


def _order_results(results: list[DoctorResult]) -> tuple[DoctorResult, ...]:
    """Sort results into :data:`CHECK_ORDER` (stable, contract-fixed).

    Known check IDs sort by their position in :data:`CHECK_ORDER`. The
    documented presentation order holds even when a group emits extra
    results for split IDs: an unknown ID sorts after the known IDs of
    its ID prefix (the group's position in :data:`CHECK_ORDER`), with
    unknown IDs last in insertion order.

    :param results: Results in execution order.
    :returns: Results in presentation order.
    """
    exact_rank = {check_id: index for index, check_id in enumerate(CHECK_ORDER)}

    def key(pair: tuple[int, DoctorResult]) -> tuple[int, int, int]:
        index, result = pair
        if result.check_id in exact_rank:
            return exact_rank[result.check_id], 0, index
        prefix = result.check_id.split(".")[0]
        prefix_rank = next(
            (
                position
                for position, check_id in enumerate(CHECK_ORDER)
                if check_id.split(".")[0] == prefix
            ),
            len(CHECK_ORDER),
        )
        return prefix_rank, 1, index

    return tuple(result for _, result in sorted(enumerate(results), key=key))


# --- Configuration path checks -----------------------------------------------


def check_config_paths(
    config: AgentCircusConfig, workspace: Path, harnesses: SelectedHarnesses | None
) -> DoctorResult:
    """Validate the configured host-side paths without changing them.

    Required mount sources (the workspace mount, ``additional_dirs``)
    must exist and be directories; startup would fail without them, so
    a missing one fails. Optional agent harness config directories are
    listed as detail of a passing check, because most users work with
    one harness only and normal startup already skips them.

    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory.
    :param harnesses: The selected harnesses, or ``None`` to skip the
        harness config-dir warnings.
    :returns: The ``config.paths`` result.
    """
    try:
        mounts = effective_mounts(config, workspace)
    except ConfigurationError as e:
        return DoctorResult(
            "config.paths",
            DoctorStatus.FAIL,
            "The mount configuration is invalid.",
            detail=safe_error_detail(e),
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
    if harnesses is not None:
        for harness, mapping in harnesses.config_mounts():
            host_dir = mapping.host_path(home)
            if host_dir.is_dir():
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
            DoctorStatus.PASS,
            "All required host paths exist.",
            detail="\n".join(warnings),
        )
    return DoctorResult(
        "config.paths", DoctorStatus.PASS, "All required host paths exist."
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
            detail=safe_error_detail(e),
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
    :raises ConfigurationError: If the configured mounts are invalid or a
        harness definition is broken.
    """
    home = Path(os.environ.get("HOME", str(Path.home())))
    harnesses = select_harnesses(config.harnesses, workspace)
    system_mounts = resolve_system_skill_mounts(config, create=False)
    mounts = (
        effective_mounts(config, workspace)
        + resolve_agent_config_mounts(harnesses, warn_missing=False)
        + resolve_agent_skill_mounts(harnesses)
        + system_mounts
    )
    skill_dirs = (
        [workspace / d for d in PROJECT_SKILL_DIRS]
        + [Path(host) for host, _ in resolve_agent_skill_mounts(harnesses)]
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
            detail=safe_error_detail(e),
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
    port: int,
    probe: Callable[[int], str] = probe_proxy_port,
    *,
    needed: bool = True,
) -> DoctorResult:
    """Check the host port of the central agent-circus proxy.

    The agent-circus proxy passing the probe passes the check. Another
    process owning the port warns, because the proxy cannot start.
    A free port also warns, because exposed daemon URLs only work with
    a running proxy. If *needed* is false, no daemon in the project
    exposes a port, and the check is skipped. Doctor never starts the
    proxy.

    :param port: Resolved proxy host port.
    :param probe: Port classifier; overridable for tests.
    :param needed: Whether any daemon in the project needs the proxy.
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
    if not needed:
        return DoctorResult(
            "ports.proxy",
            DoctorStatus.SKIP,
            "Skipped: no daemon in this project needs the proxy.",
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


# --- Sandbox checks -----------------------------------------------------------
#
# Discovery comes from the already-fetched ``msb list`` and the one
# ``msb inspect`` of the workspace sandbox (see DoctorContext). Every
# guest probe is a fixed, read-only script; none repairs anything.

_SANDBOX_CHECK_IDS: tuple[str, ...] = (
    "sandbox.exists",
    "sandbox.state",
    "sandbox.image",
    "sandbox.ports",
    "sandbox.disks",
    "sandbox.mounts",
    "sandbox.shadow",
    "sandbox.host_cas",
    "sandbox.exec",
    "sandbox.init",
    "sandbox.docker",
    "sandbox.ssh_agent",
    "sandbox.daemons",
    "sandbox.router",
)

#: Seconds budget for the fixed no-op exec probe.
_EXEC_PROBE_TIMEOUT_S = 15

#: Seconds budget for the dockerd readiness probe (single attempt).
_DOCKERD_PROBE_TIMEOUT_S = 20

#: Severity ranking used to aggregate per-daemon findings.
_STATUS_SEVERITY: dict[DoctorStatus, int] = {
    DoctorStatus.PASS: 0,
    DoctorStatus.SKIP: 1,
    DoctorStatus.WARN: 2,
    DoctorStatus.FAIL: 3,
}

#: Fixed read-only probe that reports whether the router service is up.
_ROUTER_SERVICE_PROBE_SCRIPT = (
    "if [ -d /run/service/circus-router ] && "
    '[ "$(/command/s6-svstat -o up /run/service/circus-router 2>/dev/null)" '
    "= true ]; then echo up; else echo down; fi"
)


def _sandbox_is_running(sandbox: SandboxInfo) -> bool:
    """Return whether the sandbox entry reports the running state.

    :param sandbox: Sandbox entry from ``msb list``.
    :returns: ``True`` for the running state.
    """
    return (sandbox.status or "").lower() == "running"


def check_sandbox_exists(
    name: str, sandbox: SandboxInfo | None, discoverable: bool
) -> DoctorResult:
    """Report whether the workspace sandbox exists.

    :param name: Expected sandbox name.
    :param sandbox: The sandbox entry, or ``None`` when absent.
    :param discoverable: Whether the sandbox list was readable at all.
    :returns: The ``sandbox.exists`` result.
    """
    if not discoverable:
        return skip_result(
            "sandbox.exists", "Skipped: the sandbox list is unavailable."
        )
    if sandbox is None:
        return DoctorResult(
            "sandbox.exists",
            DoctorStatus.WARN,
            f"Sandbox {name} does not exist yet.",
            remedy="Run: agent-circus up",
        )
    return DoctorResult(
        "sandbox.exists",
        DoctorStatus.PASS,
        f"Sandbox {name} exists.",
    )


def check_sandbox_state(name: str, sandbox: SandboxInfo) -> DoctorResult:
    """Report the lifecycle state of the workspace sandbox.

    A stopped or failed sandbox warns; doctor never starts it.

    :param name: Sandbox name.
    :param sandbox: The sandbox entry.
    :returns: The ``sandbox.state`` result.
    """
    status = (sandbox.status or "unknown").lower()
    if status == "running":
        return DoctorResult(
            "sandbox.state", DoctorStatus.PASS, f"Sandbox {name} is running."
        )
    remedy = (
        "Remove and re-create it: agent-circus rm -f && agent-circus up"
        if status == "failed"
        else "Start it with: agent-circus start"
    )
    return DoctorResult(
        "sandbox.state",
        DoctorStatus.WARN,
        f"Sandbox {name} is {status}.",
        remedy=remedy,
    )


def check_sandbox_image(
    name: str, sandbox: SandboxInfo, expected_tag: str | None
) -> DoctorResult:
    """Compare the sandbox's image with the current image tag.

    This is a static check: it reads the ``msb list`` entry and runs for
    a stopped sandbox too. A missing image field means "unknown" and
    skips, because msb releases before the image field report none.

    :param name: Sandbox name.
    :param sandbox: The sandbox entry.
    :param expected_tag: Image tag the configuration resolves to, or
        ``None`` when it cannot be computed.
    :returns: The ``sandbox.image`` result.
    """
    if expected_tag is None:
        return skip_result(
            "sandbox.image", "Skipped: the image tag cannot be computed."
        )
    actual = sandbox_image(sandbox)
    if actual is None:
        return skip_result(
            "sandbox.image",
            "Skipped: msb does not report the image of the sandbox.",
        )
    if actual == expected_tag:
        return DoctorResult(
            "sandbox.image",
            DoctorStatus.PASS,
            f"Sandbox {name} uses the current image.",
        )
    return DoctorResult(
        "sandbox.image",
        DoctorStatus.WARN,
        f"Sandbox {name} uses image {actual}, not the current image {expected_tag}.",
        remedy="To use the new image, re-create the sandbox: agent-circus "
        "rm -f && agent-circus up. This deletes the files inside "
        "the sandbox.",
    )


def check_sandbox_ports(
    config: AgentCircusConfig,
    published_ports: tuple[tuple[str, int, int, str], ...] | None,
) -> DoctorResult:
    """Compare the sandbox's published ports with the configuration.

    Uses the same comparison as the ``up``/``start`` drift warning
    (:func:`port_forwards_match`). Drift warns, because msb fixes ports
    at sandbox creation.

    :param config: Resolved agent-circus configuration.
    :param published_ports: Ports parsed from ``msb inspect``, or
        ``None`` when the inspect failed.
    :returns: The ``sandbox.ports`` result.
    """
    if published_ports is None:
        return skip_result(
            "sandbox.ports", "Skipped: the sandbox configuration is unreadable."
        )
    if port_forwards_match(config, frozenset(published_ports)):
        return DoctorResult(
            "sandbox.ports",
            DoctorStatus.PASS,
            "Port forwards match the configuration.",
        )
    return DoctorResult(
        "sandbox.ports",
        DoctorStatus.WARN,
        "Port forwards of the sandbox differ from the configuration.",
        detail="msb fixes ports at sandbox creation; a configuration "
        "change only applies to a new sandbox.",
        remedy="Remove and re-create it to apply: agent-circus rm -f && "
        "agent-circus up",
    )


def check_sandbox_disks(
    config: AgentCircusConfig,
    name: str,
    inspect_output: str | None,
    *,
    data_stores_complete: bool = True,
) -> DoctorResult:
    """Compare the sandbox's disks with the configured disk settings.

    Uses the same comparisons as the ``up``/``start`` drift warning
    (:func:`disk_drift_problems` and :func:`data_store_drift_problems`).
    Drift warns, because disks are fixed at sandbox creation.

    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name (for the expected volume names).
    :param inspect_output: Raw ``msb inspect`` output, or ``None`` when
        the inspect failed.
    :param data_stores_complete: Whether *config* includes every selected
        harness data store. When the harness selection failed the
        configuration is incomplete, so data store drift is skipped.
    :returns: The ``sandbox.disks`` result.
    """
    if inspect_output is None:
        return skip_result(
            "sandbox.disks", "Skipped: the sandbox configuration is unreadable."
        )
    try:
        guest = parse_inspect_disk_config(inspect_output)
        mounted = parse_inspect_named_volumes(inspect_output)
    except (MsbCommandError, ConfigurationError) as e:
        return DoctorResult(
            "sandbox.disks",
            DoctorStatus.SKIP,
            "Skipped: the sandbox disk configuration is unreadable.",
            detail=safe_error_detail(e),
        )
    problems = disk_drift_problems(config, name, guest)
    if data_stores_complete:
        problems.extend(data_store_drift_problems(config, name, mounted))
    if not problems:
        return DoctorResult(
            "sandbox.disks", DoctorStatus.PASS, "Disk settings match the configuration."
        )
    return DoctorResult(
        "sandbox.disks",
        DoctorStatus.WARN,
        "Disk settings of the sandbox differ from the configuration.",
        detail="\n".join(problems)
        + "\nDisks are fixed at sandbox creation; removing the sandbox "
        "deletes a private docker data disk. A persistent docker volume and "
        "data stores are kept.",
        remedy="Remove and re-create it to apply: agent-circus rm -f && "
        "agent-circus up",
    )


def check_sandbox_mounts(
    config: AgentCircusConfig,
    workspace: Path,
    inspect_output: str | None,
    harnesses: SelectedHarnesses | None,
) -> DoctorResult:
    """Compare the sandbox's mounts with the configured mounts.

    Covers the git worktree mirror, the agent config directory mounts,
    and the user and system skill mounts, with the same comparisons as
    the ``up``/``start`` drift warnings. Drift warns, because mounts
    are fixed at sandbox creation.

    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory.
    :param inspect_output: Raw ``msb inspect`` output, or ``None`` when
        the inspect failed.
    :param harnesses: The selected harnesses, or ``None`` to skip the
        harness mount comparisons.
    :returns: The ``sandbox.mounts`` result.
    """
    if inspect_output is None:
        return skip_result(
            "sandbox.mounts", "Skipped: the sandbox configuration is unreadable."
        )
    try:
        binds = parse_inspect_bind_mounts(inspect_output)
    except (MsbCommandError, ConfigurationError) as e:
        return DoctorResult(
            "sandbox.mounts",
            DoctorStatus.SKIP,
            "Skipped: the sandbox mounts are unreadable.",
            detail=safe_error_detail(e),
        )
    missing: list[str] = []
    if worktree_mirror_mount_missing(config, workspace, binds):
        missing.append(f"{workspace} (git worktree mirror)")
    if harnesses is not None:
        missing.extend(missing_agent_config_mounts(binds, harnesses))
        missing.extend(missing_agent_skill_mounts(config, binds, harnesses))
    if not missing:
        return DoctorResult(
            "sandbox.mounts",
            DoctorStatus.PASS,
            "The sandbox mounts match the configuration.",
        )
    return DoctorResult(
        "sandbox.mounts",
        DoctorStatus.WARN,
        f"{len(missing)} expected mount(s) are missing from the sandbox.",
        detail="\n".join(missing)
        + "\nMounts are fixed at sandbox creation, so the sandbox starts "
        "without them until it is re-created.",
        remedy="Remove and re-create it to apply: agent-circus rm -f && "
        "agent-circus up",
    )


def check_sandbox_shadow(
    config: AgentCircusConfig,
    workspace: Path,
    inspect_output: str | None,
    harnesses: SelectedHarnesses | None,
    *,
    active: bool,
) -> DoctorResult:
    """Compare the sandbox's shadow masks with the shadow configuration.

    Uses the same comparison as the launch path (see
    :func:`agent_circus.drift.shadow_mask_problems`), against the live
    ``active_config`` mounts when the sandbox is running and the saved
    ``config`` mounts when it is stopped. Doctor only warns: the
    ``up``/``exec``/``start`` commands stop when a requested mask is
    missing, so doctor mainly explains an existing sandbox's state and
    names the repair.

    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory.
    :param inspect_output: Raw ``msb inspect`` output, or ``None`` when
        the inspect failed.
    :param harnesses: The selected harnesses, whose mounts join the
        share list the masks are validated against; ``None`` skips the
        harness mount comparisons.
    :param active: Whether *inspect_output* carries the live
        ``active_config`` mounts; ``False`` reads the saved ``config``.
    :returns: The ``sandbox.shadow`` result.
    """
    if inspect_output is None:
        return skip_result(
            "sandbox.shadow", "Skipped: the sandbox configuration is unreadable."
        )
    try:
        # create=False: doctor must not create the system skill store or
        # any other state; it only compares an existing sandbox with the
        # configuration. The fresh-sandbox path keeps create=True, so its
        # validation list matches what it boots.
        masks = resolve_shadow_masks(
            config,
            workspace,
            shares=collect_sandbox_mounts(config, workspace, harnesses, create=False),
        )
    except ConfigurationError as e:
        return DoctorResult(
            "sandbox.shadow",
            DoctorStatus.FAIL,
            "The shadow configuration cannot be applied.",
            detail=str(e),
        )
    try:
        mounts = parse_inspect_mask_mounts(inspect_output, active=active)
    except (MsbCommandError, ConfigurationError) as e:
        # An unreadable or state-mismatched inspect document is a
        # verification gap, not a finding: the launch path applies the
        # same policy (it only stops when masking is requested).
        return DoctorResult(
            "sandbox.shadow",
            DoctorStatus.SKIP,
            "Skipped: the sandbox mounts are unreadable.",
            detail=safe_error_detail(e),
        )
    try:
        missing, stale = shadow_mask_problems(config, workspace, masks, mounts)
    except ConfigurationError as e:
        # Only the source-exposure conflict raises here; that is a real
        # finding, so it fails the check.
        return DoctorResult(
            "sandbox.shadow",
            DoctorStatus.FAIL,
            "The sandbox shadow masks cannot be verified.",
            detail=safe_error_detail(e),
            remedy=(
                "Remove that mount from the configuration and re-create the "
                "sandbox: agent-circus rm -f && agent-circus up"
            ),
        )
    if not missing and not stale:
        if not config.shadow:
            return DoctorResult(
                "sandbox.shadow",
                DoctorStatus.PASS,
                "No shadow entries are configured.",
            )
        return DoctorResult(
            "sandbox.shadow",
            DoctorStatus.PASS,
            "The sandbox shadows the configured files.",
        )
    problems: list[str] = []
    if missing:
        problems.append(
            "Missing masks (the file is readable in the sandbox): " + ", ".join(missing)
        )
    if stale:
        problems.append(
            "Stale masks (the configuration no longer lists them): " + ", ".join(stale)
        )
    return DoctorResult(
        "sandbox.shadow",
        DoctorStatus.WARN,
        "The sandbox shadow masks do not match the configuration.",
        detail="\n".join(problems)
        + "\nMounts are fixed at sandbox creation, so changed shadow "
        "entries apply only to a re-created sandbox.",
        remedy="Remove and re-create it to apply: agent-circus rm -f && "
        "agent-circus up",
    )


async def check_sandbox_host_cas(
    gateway: MsbGateway, config: AgentCircusConfig, name: str, *, running: bool
) -> DoctorResult:
    """Compare ``trust_host_cas`` with the guest CA bundle probe.

    Reuses the fixed host CA probe. Drift warns, because msb applies
    the flag at sandbox creation only.

    :param gateway: The SDK gateway.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    :param running: Whether the sandbox is running (the probe needs exec).
    :returns: The ``sandbox.host_cas`` result.
    """
    if not running:
        return skip_result("sandbox.host_cas", "Skipped: the sandbox is not running.")
    try:
        outcome = await gateway.exec(
            name, host_cas_probe_command(), check=False, timeout=_EXEC_PROBE_TIMEOUT_S
        )
    except MsbCommandError as e:
        return DoctorResult(
            "sandbox.host_cas",
            DoctorStatus.SKIP,
            "Skipped: the host CA probe failed.",
            detail=safe_error_detail(e),
        )
    answer = outcome.stdout.strip()
    if answer not in ("present", "absent"):
        return DoctorResult(
            "sandbox.host_cas",
            DoctorStatus.SKIP,
            "Skipped: the sandbox gave no host CA answer.",
        )
    if not host_cas_drift(config, answer):
        return DoctorResult(
            "sandbox.host_cas",
            DoctorStatus.PASS,
            "The host CA setting matches the configuration.",
        )
    return DoctorResult(
        "sandbox.host_cas",
        DoctorStatus.WARN,
        "The sandbox was created with the opposite msb.network.trust_host_cas setting.",
        detail="msb applies trust_host_cas at sandbox creation only.",
        remedy="Remove and re-create it to apply: agent-circus rm -f && "
        "agent-circus up",
    )


async def check_sandbox_exec(
    gateway: MsbGateway, name: str, *, running: bool
) -> DoctorResult:
    """Prove the control path by running a fixed no-op command.

    Executes ``true`` in the guest with a short timeout. This is the
    only probe that proves commands can run at all; everything else
    could fail for transport reasons.

    :param gateway: The SDK gateway.
    :param name: Sandbox name.
    :param running: Whether the sandbox is running.
    :returns: The ``sandbox.exec`` result.
    """
    if not running:
        return skip_result("sandbox.exec", "Skipped: the sandbox is not running.")
    try:
        outcome = await gateway.exec(
            name, ["true"], check=False, timeout=_EXEC_PROBE_TIMEOUT_S
        )
    except MsbCommandError as e:
        return DoctorResult(
            "sandbox.exec",
            DoctorStatus.FAIL,
            "Could not run a command in the sandbox.",
            detail=safe_error_detail(e),
            remedy="Check 'agent-circus ps', or re-create the sandbox: "
            "agent-circus rm -f && agent-circus up",
        )
    if outcome.exit_code == 0:
        return DoctorResult(
            "sandbox.exec",
            DoctorStatus.PASS,
            "Commands can run in the sandbox.",
        )
    return DoctorResult(
        "sandbox.exec",
        DoctorStatus.FAIL,
        "Could not run a command in the sandbox.",
        detail=f"The probe exited with code {outcome.exit_code}.",
        remedy="Check 'agent-circus ps', or re-create the sandbox: "
        "agent-circus rm -f && agent-circus up",
    )


async def check_sandbox_init(
    gateway: MsbGateway, config: AgentCircusConfig, name: str, *, running: bool
) -> DoctorResult:
    """Probe the guest's PID 1 service supervisor.

    Reuses the fixed PID 1 probe. Daemons and the router need s6-overlay
    as PID 1; doctor never repairs the init or any service.

    :param gateway: The SDK gateway.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    :param running: Whether the sandbox is running.
    :returns: The ``sandbox.init`` result.
    """
    if not running:
        return skip_result("sandbox.init", "Skipped: the sandbox is not running.")
    if config.sandbox.init == INIT_NONE:
        return DoctorResult(
            "sandbox.init",
            DoctorStatus.SKIP,
            'The sandbox runs without a service supervisor (init = "none").',
        )
    try:
        outcome = await gateway.exec(
            name,
            ["cat", "/proc/1/comm"],
            check=False,
            timeout=_EXEC_PROBE_TIMEOUT_S,
        )
    except MsbCommandError as e:
        return DoctorResult(
            "sandbox.init",
            DoctorStatus.FAIL,
            "Could not read PID 1 in the sandbox.",
            detail=safe_error_detail(e),
            remedy="Re-create the sandbox: agent-circus rm -f && agent-circus up",
        )
    if outcome.stdout.strip() == S6_PID1_COMM:
        return DoctorResult(
            "sandbox.init", DoctorStatus.PASS, "s6-overlay is PID 1 in the sandbox."
        )
    return DoctorResult(
        "sandbox.init",
        DoctorStatus.FAIL,
        "PID 1 is not s6-overlay; daemons and the router cannot run.",
        remedy="Re-create the sandbox with an image that has s6-overlay as "
        "init: agent-circus rm -f && agent-circus up",
    )


async def check_sandbox_docker(
    gateway: MsbGateway, config: AgentCircusConfig, name: str, *, running: bool
) -> DoctorResult:
    """Probe dockerd readiness inside the guest (single attempt).

    Skips when Docker is not enabled for the sandbox: the image's s6
    services then never start dockerd. Doctor does not run any host
    Docker command.

    :param gateway: The SDK gateway.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    :param running: Whether the sandbox is running.
    :returns: The ``sandbox.docker`` result.
    """
    if not running:
        return skip_result("sandbox.docker", "Skipped: the sandbox is not running.")
    if not docker_enabled(config):
        return DoctorResult(
            "sandbox.docker",
            DoctorStatus.SKIP,
            "Docker is not enabled for this sandbox.",
        )
    try:
        outcome = await gateway.exec(
            name,
            ["docker", "info"],
            check=False,
            timeout=_DOCKERD_PROBE_TIMEOUT_S,
        )
    except MsbCommandError as e:
        return DoctorResult(
            "sandbox.docker",
            DoctorStatus.FAIL,
            "dockerd did not answer 'docker info' in the sandbox.",
            detail=safe_error_detail(e),
            remedy=f"Check the dockerd log in the guest: msb exec {name} -- "
            "cat /tmp/dockerd.log",
        )
    if outcome.exit_code == 0:
        return DoctorResult(
            "sandbox.docker", DoctorStatus.PASS, "dockerd answers in the sandbox."
        )
    return DoctorResult(
        "sandbox.docker",
        DoctorStatus.FAIL,
        "dockerd did not answer 'docker info' in the sandbox.",
        remedy=f"Check the dockerd log in the guest: msb exec {name} -- "
        "cat /tmp/dockerd.log",
    )


async def check_sandbox_ssh_agent(
    gateway: MsbGateway, config: AgentCircusConfig, name: str, *, running: bool
) -> DoctorResult:
    """Probe the forwarded SSH agent inside the guest.

    Reuses the fixed ``ssh-add -l`` probe, once, without the retry loop
    the start path uses. Never prints key data: the report only carries
    the exit-code classification.

    :param gateway: The SDK gateway.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    :param running: Whether the sandbox is running.
    :returns: The ``sandbox.ssh_agent`` result.
    """
    if config.ssh is None:
        return DoctorResult(
            "sandbox.ssh_agent",
            DoctorStatus.SKIP,
            "SSH agent forwarding is not configured.",
        )
    if not running:
        return skip_result("sandbox.ssh_agent", "Skipped: the sandbox is not running.")
    try:
        outcome = await gateway.exec(
            name,
            ssh_agent_probe_command(),
            check=False,
            timeout=_EXEC_PROBE_TIMEOUT_S,
        )
    except MsbCommandError as e:
        return DoctorResult(
            "sandbox.ssh_agent",
            DoctorStatus.FAIL,
            "The SSH agent probe failed to run.",
            detail=safe_error_detail(e),
            remedy="Re-create the sandbox: agent-circus rm -f && agent-circus up",
        )
    if outcome.exit_code == 0:
        return DoctorResult(
            "sandbox.ssh_agent",
            DoctorStatus.PASS,
            "The forwarded SSH agent is reachable.",
        )
    if outcome.exit_code == 1:
        return DoctorResult(
            "sandbox.ssh_agent",
            DoctorStatus.PASS,
            "The forwarded SSH agent is reachable.",
            detail="The agent has no keys; add one on the host with: ssh-add",
        )
    if outcome.exit_code == 2:
        return DoctorResult(
            "sandbox.ssh_agent",
            DoctorStatus.FAIL,
            "The forwarded SSH agent is not reachable in the sandbox.",
            remedy="If [ssh] was added after the sandbox was created, "
            "re-create it: agent-circus rm -f && agent-circus up. Otherwise "
            "check the host agent (ssh-add -l) and the guest bridge log "
            "/tmp/ssh-agent-bridge.log.",
        )
    return DoctorResult(
        "sandbox.ssh_agent",
        DoctorStatus.FAIL,
        f"The SSH agent probe exited with code {outcome.exit_code}.",
        remedy="If the image predates openssh-client, rebuild the image "
        "with: agent-circus build",
    )


def _daemon_port_open_command(port: int) -> list[str]:
    """Build the command of a single guest TCP port probe.

    The probe uses ``socat`` with a one-second connect timeout, like
    the daemon port wait script. It never runs daemon code.

    :param port: Guest TCP port to probe on 127.0.0.1.
    :returns: Command list for :meth:`MsbGateway.exec`.
    """
    script = (
        f"socat -u OPEN:/dev/null TCP:127.0.0.1:{port},connect-timeout=1 "
        ">/dev/null 2>&1"
    )
    return ["sh", "-c", script]


async def check_sandbox_daemons(
    gateway: MsbGateway, config: AgentCircusConfig, name: str, *, running: bool
) -> DoctorResult:
    """Report the s6 state of every configured daemon.

    Reads the daemon status script output. A deliberately stopped daemon
    warns, a daemon in the crash-limit state fails, and a running daemon
    with a declared closed port warns. Doctor does not repair daemons.

    :param gateway: The SDK gateway.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    :param running: Whether the sandbox is running.
    :returns: The ``sandbox.daemons`` result.
    """
    if not config.daemons:
        return DoctorResult(
            "sandbox.daemons", DoctorStatus.SKIP, "No daemons are configured."
        )
    if not running:
        return skip_result("sandbox.daemons", "Skipped: the sandbox is not running.")
    try:
        outcome = await gateway.exec(
            name,
            ["sh", "-c", build_status_script()],
            check=False,
            timeout=_EXEC_PROBE_TIMEOUT_S,
        )
    except MsbCommandError as e:
        return DoctorResult(
            "sandbox.daemons",
            DoctorStatus.SKIP,
            "Skipped: the daemon status could not be read.",
            detail=safe_error_detail(e),
        )
    if outcome.exit_code != 0:
        return DoctorResult(
            "sandbox.daemons",
            DoctorStatus.SKIP,
            "Skipped: the daemon status could not be read.",
            detail=f"The status script exited with code {outcome.exit_code}.",
        )
    statuses = parse_status_output(outcome.stdout or "")
    lines: list[str] = []
    severity = 0
    remedy: str | None = None
    for daemon in config.daemons:
        status = statuses.get(daemon.name)
        if status is None:
            lines.append(f"{daemon.name}: not registered in the sandbox")
            severity = max(severity, _STATUS_SEVERITY[DoctorStatus.WARN])
            remedy = remedy or "Run: agent-circus up"
            continue
        if status.state == "failed":
            lines.append(f"{daemon.name}: crashed too often; s6 stopped restarting it")
            severity = _STATUS_SEVERITY[DoctorStatus.FAIL]
            remedy = (
                f"Check 'agent-circus daemon logs {daemon.name}', fix the "
                f"daemon, then restart it: agent-circus daemon restart "
                f"{daemon.name}"
            )
            continue
        if status.state in ("stopped", "starting", "stopping", "unknown"):
            lines.append(f"{daemon.name}: {status.state}")
            severity = max(severity, _STATUS_SEVERITY[DoctorStatus.WARN])
            remedy = remedy or (
                f"Start it with: agent-circus daemon start {daemon.name}"
            )
            continue
        if daemon.port is not None:
            try:
                probe = await gateway.exec(
                    name,
                    _daemon_port_open_command(daemon.port),
                    check=False,
                    timeout=_EXEC_PROBE_TIMEOUT_S,
                )
                open_ = probe.exit_code == 0
            except MsbCommandError:
                open_ = False
            if open_:
                lines.append(f"{daemon.name}: running, port {daemon.port} answers")
            else:
                lines.append(
                    f"{daemon.name}: running, but port {daemon.port} is closed"
                )
                severity = max(severity, _STATUS_SEVERITY[DoctorStatus.WARN])
                remedy = remedy or (
                    f"Check the daemon log: agent-circus daemon logs {daemon.name}"
                )
        else:
            lines.append(f"{daemon.name}: running")
    if severity == _STATUS_SEVERITY[DoctorStatus.PASS]:
        return DoctorResult(
            "sandbox.daemons",
            DoctorStatus.PASS,
            "All configured daemons are running.",
            detail="\n".join(lines),
        )
    worst = (
        DoctorStatus.FAIL
        if severity == _STATUS_SEVERITY[DoctorStatus.FAIL]
        else DoctorStatus.WARN
    )
    return DoctorResult(
        "sandbox.daemons",
        worst,
        "Not all configured daemons are healthy."
        if worst is DoctorStatus.FAIL
        else "Not all configured daemons are running normally.",
        detail="\n".join(lines),
        remedy=remedy,
    )


async def check_sandbox_router(
    gateway: MsbGateway,
    config: AgentCircusConfig,
    name: str,
    *,
    running: bool,
    published_ports: tuple[tuple[str, int, int, str], ...] | None,
) -> DoctorResult:
    """Probe the circus-router service when the configuration has routes.

    Skips without exposed routes and in a stopped sandbox. A sandbox
    created without the router port, or without a running router,
    fails, because exposed daemon URLs cannot work.

    :param gateway: The SDK gateway.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    :param running: Whether the sandbox is running.
    :param published_ports: Ports parsed from the saved config, or
        ``None`` when unknown.
    :returns: The ``sandbox.router`` result.
    """
    if not exposed_routes(config.daemons):
        return DoctorResult(
            "sandbox.router",
            DoctorStatus.SKIP,
            "No daemon routes are exposed.",
        )
    if not running:
        return skip_result("sandbox.router", "Skipped: the sandbox is not running.")
    if published_ports is not None and router_forward(published_ports) is None:
        return DoctorResult(
            "sandbox.router",
            DoctorStatus.FAIL,
            f"Sandbox {name} was created without the router port.",
            remedy="Re-create it: agent-circus rm -f && agent-circus up",
        )
    try:
        outcome = await gateway.exec(
            name,
            ["sh", "-c", _ROUTER_SERVICE_PROBE_SCRIPT],
            check=False,
            timeout=_EXEC_PROBE_TIMEOUT_S,
        )
    except MsbCommandError as e:
        return DoctorResult(
            "sandbox.router",
            DoctorStatus.FAIL,
            "The router status could not be read.",
            detail=safe_error_detail(e),
            remedy="Run: agent-circus up",
        )
    if (outcome.stdout or "").strip() == "up":
        return DoctorResult(
            "sandbox.router", DoctorStatus.PASS, "The router is running."
        )
    return DoctorResult(
        "sandbox.router",
        DoctorStatus.FAIL,
        "The router is not running in the sandbox.",
        remedy="Run: agent-circus up (it installs and starts the router)",
    )
