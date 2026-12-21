"""Locating and invoking the ``msb`` binary.

Resolution order (first match wins):

1. ``MSB_PATH`` from the environment. The SDK's Rust resolver gives it
   the highest precedence, so the direct binary calls honour it first
   too and both paths run the same binary.
2. Explicit ``[msb] binary`` from configuration.
3. The binary bundled in the ``microsandbox`` wheel
   (``_bundled/bin/msb`` inside the package).
4. ``msb`` on ``PATH``.

``MSB_PATH`` and ``[msb] binary`` together must name the same file; a
mismatch is a configuration error, because the SDK would run a
different binary than the direct calls.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _dist_version
from pathlib import Path

from .exceptions import (
    MsbCommandError,
    MsbNotFoundError,
    MsbPathConflictError,
    MsbPathNotFoundError,
)

logger = logging.getLogger(__name__)

#: Environment variable that overrides the msb binary. The SDK's Rust
#: resolver honours it with the highest precedence, so agent-circus
#: reads it first as well.
MSB_PATH_ENV_VAR = "MSB_PATH"

#: The KVM device a sandbox needs on the host.
KVM_DEVICE = Path("/dev/kvm")

#: Remedy for a host whose KVM device does not exist.
KVM_ENABLE_REMEDY = (
    "Enable virtualization in the firmware settings of the host, then "
    "load the kvm kernel module."
)

#: Remedy for a user who cannot read and write the KVM device. systemd-logind
#: grants access only on local console sessions, so SSH sessions need the group.
KVM_GROUP_REMEDY = (
    "Add your account to the kvm group with: sudo usermod -aG kvm $USER. "
    "Then log out and log in again."
)


@dataclass(frozen=True)
class KvmProblem:
    """A KVM problem on the host, with its user-facing remedy.

    Summary and remedy are separate fields so that the CLI can print
    them together while the doctor report shows the remedy only once,
    in its own column.
    """

    #: One short sentence that names the problem.
    summary: str
    #: The command or action that fixes the problem.
    remedy: str


def kvm_access_problem(
    device: Path = KVM_DEVICE, *, platform: str | None = None
) -> KvmProblem | None:
    """Check that the current user can read and write the KVM device.

    Without this access a sandbox boot stops with SIGABRT, and neither
    msb nor its log name the cause, so agent-circus checks the device
    before it boots.

    :param device: Path of the KVM device to check.
    :param platform: Platform identifier to gate the check; defaults to
        :data:`sys.platform`. The check only applies on Linux and always
        passes elsewhere.
    :returns: The problem and its remedy, or ``None`` when the device
        is usable (or the check does not apply).
    """
    if platform is None:
        platform = sys.platform
    if not platform.startswith("linux"):
        return None
    if not device.exists():
        return KvmProblem(
            summary=f"KVM is not available: {device} does not exist.",
            remedy=KVM_ENABLE_REMEDY,
        )
    if not os.access(device, os.R_OK | os.W_OK):
        return KvmProblem(
            summary=(
                f"You cannot use KVM: you have no read and write access to {device}."
            ),
            remedy=KVM_GROUP_REMEDY,
        )
    return None


_VERSION_PATTERN = re.compile(r"\d+\.\d+\.\d+(?:[+-][\w.]+)?")

#: Substring that identifies an incomplete msb runtime in an SDK error:
#: the selected msb binary has no matching libkrunfw library next to it
#: (the SDK resolves libkrunfw relative to the binary, in ``../lib``).
RUNTIME_INCOMPLETE_NEEDLE = "libkrunfw"

#: Remedy for a runtime whose selected binary lacks its libkrunfw library.
RUNTIME_INCOMPLETE_REMEDY = (
    "Put the matching libkrunfw library in the lib directory next to "
    "the msb binary (<binary dir>/../lib), or unset MSB_PATH and the "
    "[msb] binary setting so the wheel's bundled runtime is used."
)

#: Known msb failures and actionable host-side remedies, matched against
#: stderr substrings. Order matters: first match wins.
REMEDIATION_HINTS: tuple[tuple[str, str], ...] = (
    (RUNTIME_INCOMPLETE_NEEDLE, RUNTIME_INCOMPLETE_REMEDY),
    (
        "permits path substitution",
        (
            "An ancestor of the msb storage root is group- or world-writable. "
            "Fix the directory named in the error with: "
            "chmod g-w,o-w <directory> (check for a permissive umask, "
            "e.g. 0002, in your shell)."
        ),
    ),
    (
        "is not owned by this account",
        (
            "The msb storage root is owned by another account. Run as its "
            "owner, chown it, or point MSB_HOME at a separate storage root."
        ),
    ),
    (
        "is not private to the user",
        (
            "A msb storage directory is readable by other accounts. Fix "
            "with: chmod go-rwx <directory>."
        ),
    ),
    (
        " is running",
        (
            "The sandbox appears to be running. Re-run with --force to stop "
            "it before removal."
        ),
    ),
)


def expected_msb_version() -> str | None:
    """Return the msb version to expect for drift warnings.

    Uses the installed ``microsandbox`` distribution version, because the
    bundled ``msb`` binary always matches it.

    :returns: Expected version string (e.g. ``"X.Y.Z"``), or ``None`` if
        the distribution metadata is unavailable.
    """
    try:
        return _dist_version("microsandbox")
    except PackageNotFoundError:
        return None


def _bundled_msb_path() -> Path | None:
    """Return the msb binary bundled in the microsandbox wheel, if any.

    The wheel layout is ``microsandbox/_bundled/bin/msb`` plus the
    matching ``_bundled/lib/libkrunfw.*``. The SDK's
    ``resolved_cli_msb_path()`` is not used here: it returns the binary
    the SDK will run, which follows ``MSB_PATH`` and the path pinned
    with ``set_runtime_msb_path()``, so it names the bundled binary
    only when no other binary was selected.

    :returns: Path to the bundled binary, or ``None`` if unavailable.
    """
    try:
        import microsandbox
    except ImportError:
        return None
    if microsandbox.__file__ is None:
        return None
    path = Path(microsandbox.__file__).parent / "_bundled" / "bin" / "msb"
    return path if path.is_file() else None


@dataclass(frozen=True)
class MsbBinary:
    """A resolved ``msb`` binary and the source that selected it.

    :ivar path: Path of the binary.
    :ivar source: Human-readable name of the resolution source, one of
        ``"MSB_PATH"``, ``"[msb] binary"``, ``"bundled in the
        microsandbox package"``, or ``"PATH"``.
    """

    path: Path
    source: str


def _same_msb_file(a: Path, b: Path) -> bool:
    """Check whether two paths name the same file.

    Symbolic links and non-normalized paths that reach the same file
    count as the same binary.

    :param a: First path.
    :param b: Second path.
    :returns: True if both paths resolve to the same file.
    """
    return os.path.realpath(a) == os.path.realpath(b)


def resolve_msb_binary_details(
    config_binary: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> MsbBinary:
    """Locate a usable ``msb`` binary and name the source that chose it.

    See the module docstring for the resolution order. ``MSB_PATH`` and
    *config_binary* together must name the same file.

    :param config_binary: Explicit binary path from configuration.
    :param environ: Mapping to read ``MSB_PATH`` from; defaults to
        :data:`os.environ`.
    :returns: The resolved binary with its source.
    :raises MsbPathConflictError: If ``MSB_PATH`` and *config_binary*
        are both set and name different files.
    :raises MsbNotFoundError: If no usable binary can be found.
    """
    source = os.environ if environ is None else environ
    msb_path_value = source.get(MSB_PATH_ENV_VAR) or None

    if msb_path_value and config_binary:
        env_path = Path(msb_path_value)
        config_path = Path(config_binary)
        if not _same_msb_file(env_path, config_path):
            raise MsbPathConflictError(
                f"MSB_PATH ({env_path}) and the configured [msb] binary "
                f"({config_path}) point to different msb binaries. "
                "agent-circus must run one binary for its SDK calls and "
                "its direct msb calls. Unset MSB_PATH, or set [msb] "
                f"binary to {env_path}."
            )

    if msb_path_value:
        path = Path(msb_path_value)
        if not path.is_file():
            raise MsbPathNotFoundError(
                f"MSB_PATH points to {msb_path_value!r}, which does not "
                "exist or is not a file"
            )
        return MsbBinary(path, "MSB_PATH")

    if config_binary:
        path = Path(config_binary)
        if not path.is_file():
            raise MsbNotFoundError(
                f"Configured msb binary {config_binary!r} does not exist"
            )
        return MsbBinary(path, "[msb] binary")

    bundled = _bundled_msb_path()
    if bundled is not None:
        return MsbBinary(bundled, "bundled in the microsandbox package")

    on_path = shutil.which("msb")
    if on_path:
        return MsbBinary(Path(on_path), "PATH")

    raise MsbNotFoundError(
        "No msb binary found: install the 'microsandbox' Python package "
        "(which bundles msb), put 'msb' on PATH, or set [msb] binary in "
        "the config file"
    )


def resolve_msb_binary(
    config_binary: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Locate a usable ``msb`` binary.

    :param config_binary: Explicit binary path from configuration.
    :param environ: Mapping to read ``MSB_PATH`` from; defaults to
        :data:`os.environ`.
    :returns: Path to the resolved binary.
    :raises MsbPathConflictError: If ``MSB_PATH`` and *config_binary*
        are both set and name different files.
    :raises MsbNotFoundError: If no usable binary can be found.
    """
    return resolve_msb_binary_details(config_binary, environ=environ).path


def probe_version(binary: Path) -> str | None:
    """Return the msb version string reported by the binary.

    :param binary: Path to the ``msb`` binary.
    :returns: Version string (e.g. ``"X.Y.Z"``), or ``None`` if it could
        not be determined.
    """
    try:
        result = subprocess.run(
            [str(binary), "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as e:
        logger.debug("msb --version failed for %s: %s", binary, e)
        return None
    match = _VERSION_PATTERN.search(result.stdout)
    return match.group(0) if match else None


def is_bundled_msb(binary: Path) -> bool:
    """Check whether *binary* is the one bundled in the microsandbox wheel.

    :param binary: Resolved msb binary path.
    :returns: True if the binary is the bundled one.
    """
    bundled = _bundled_msb_path()
    return bundled is not None and binary == bundled


def check_version(binary: Path, expected: str | None = None) -> str | None:
    """Probe the msb version and warn on drift from the expected version.

    The bundled wheel binary always matches its distribution version, so
    the drift check is skipped silently for it; it remains active for
    binaries resolved from ``PATH`` or configuration. Never raises; a
    missing version is only logged.

    :param binary: Path to the ``msb`` binary.
    :param expected: Version to compare against; defaults to
        :func:`expected_msb_version`. The drift check is skipped when no
        expected version is available.
    :returns: The probed version string, or ``None``.
    """
    version = probe_version(binary)
    if version is None:
        logger.warning("Could not determine the msb version of %s", binary)
        return None
    if is_bundled_msb(binary):
        # The bundled binary matches its wheel by construction; there is
        # nothing worth logging on every invocation.
        return version
    if expected is None:
        expected = expected_msb_version()
    if expected is None:
        logger.debug(
            "Skipping msb version drift check for %s: installed microsandbox "
            "version is unknown",
            binary,
        )
        return version
    if version != expected:
        logger.warning(
            "msb version %s differs from the version agent-circus is tested "
            "against (%s); CLI flags may have changed",
            version,
            expected,
        )
    else:
        logger.debug("msb version %s matches the expected version", version)
    return version


def remediation_hint(stderr: str) -> str:
    """Return an actionable hint for a known msb failure, if any.

    :param stderr: Captured stderr of the failed msb invocation.
    :returns: A hint string, or an empty string when the failure is not
        recognized.
    """
    for needle, hint in REMEDIATION_HINTS:
        if needle in stderr:
            return f" Hint: {hint}"
    return ""


class MsbInvoker:
    """Thin subprocess wrapper around the ``msb`` CLI.

    Keeps argv construction (pure builder functions) separate from
    execution so builders stay unit-testable without msb installed.
    """

    def __init__(self, binary: Path) -> None:
        """Store the binary to invoke.

        :param binary: Path to the ``msb`` binary.
        """
        self.binary = binary

    def run(
        self,
        args: list[str],
        *,
        capture_output: bool = True,
        timeout: float | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        """Run an ``msb`` subcommand.

        The child's stdin is connected to :data:`os.devnull`. Piped ``msb
        exec`` invocations read host stdin unconditionally (forwarding it to
        the guest), so an inherited stdin would steal bytes from a concurrent
        ACP stream on the same descriptor — e.g. the editor's initialize
        request would be consumed by a dockerd probe instead of reaching the
        agent. Interactive sessions do not go through this method.

        :param args: Full argv including the subcommand (e.g. ``["run", ...]``).
        :param capture_output: Whether to capture stdout/stderr instead of
            letting them through to the terminal.
        :param timeout: Optional timeout in seconds.
        :param check: Whether to raise on a non-zero exit status. Set to
            ``False`` for probes (e.g. ``image inspect``) where the exit
            status is meaningful data.
        :returns: The completed process.
        :raises MsbCommandError: If *check* is true and the process exits
            non-zero.
        """
        argv = [str(self.binary), *args]
        logger.debug("Running: %s", " ".join(argv))
        try:
            result = subprocess.run(
                argv,
                capture_output=capture_output,
                stdin=subprocess.DEVNULL,
                text=True,
                check=False,
                timeout=timeout,
            )
        except OSError as e:
            raise MsbCommandError(
                f"Failed to execute {self.binary}: {e}", returncode=-1
            ) from e
        except subprocess.TimeoutExpired as e:
            raise MsbCommandError(
                f"msb {args[0] if args else ''} timed out", returncode=-1
            ) from e
        if check and result.returncode != 0:
            stderr = result.stderr or ""
            raise MsbCommandError(
                f"msb {' '.join(args[:2])} failed with exit code "
                f"{result.returncode}: {stderr.strip()}"
                f"{remediation_hint(stderr)}",
                returncode=result.returncode,
                stderr=stderr,
            )
        return result
