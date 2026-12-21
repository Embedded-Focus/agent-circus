"""Tests for msb binary resolution, version probing, and the invoker."""

import subprocess
from pathlib import Path

import pytest

import agent_circus.msb as msb_module
from agent_circus.exceptions import (
    MsbCommandError,
    MsbNotFoundError,
    MsbPathConflictError,
)
from agent_circus.msb import (
    MsbInvoker,
    check_version,
    probe_version,
    resolve_msb_binary,
    resolve_msb_binary_details,
)


def test_resolve_msb_binary_prefers_config_path(tmp_path):
    binary = tmp_path / "msb"
    binary.touch()
    assert resolve_msb_binary(str(binary), environ={}) == binary


def test_resolve_msb_binary_rejects_missing_config_path(tmp_path):
    with pytest.raises(MsbNotFoundError, match="does not exist"):
        resolve_msb_binary(str(tmp_path / "absent"), environ={})


def test_resolve_msb_binary_falls_back_to_bundled(monkeypatch):
    bundled = Path("/bundled/msb")
    monkeypatch.setattr(msb_module, "_bundled_msb_path", lambda: bundled)
    monkeypatch.setattr(msb_module.shutil, "which", lambda name: None)
    assert resolve_msb_binary(None, environ={}) == bundled


def test_resolve_msb_binary_falls_back_to_path(monkeypatch):
    monkeypatch.setattr(msb_module, "_bundled_msb_path", lambda: None)
    monkeypatch.setattr(msb_module.shutil, "which", lambda name: "/usr/bin/msb")
    assert resolve_msb_binary(None, environ={}) == Path("/usr/bin/msb")


def test_resolve_msb_binary_raises_when_nothing_found(monkeypatch):
    monkeypatch.setattr(msb_module, "_bundled_msb_path", lambda: None)
    monkeypatch.setattr(msb_module.shutil, "which", lambda name: None)
    with pytest.raises(MsbNotFoundError, match="No msb binary found"):
        resolve_msb_binary(None, environ={})


def test_resolve_msb_binary_honours_msb_path_first(tmp_path, monkeypatch):
    binary = tmp_path / "msb"
    binary.touch()
    monkeypatch.setattr(msb_module, "_bundled_msb_path", lambda: Path("/bundled/msb"))
    monkeypatch.setattr(msb_module.shutil, "which", lambda name: "/usr/bin/msb")
    resolved = resolve_msb_binary_details(None, environ={"MSB_PATH": str(binary)})
    assert resolved.path == binary
    assert resolved.source == "MSB_PATH"


def test_resolve_msb_binary_config_beats_bundled(tmp_path, monkeypatch):
    config_binary = tmp_path / "msb"
    config_binary.touch()
    monkeypatch.setattr(msb_module, "_bundled_msb_path", lambda: Path("/bundled/msb"))
    monkeypatch.setattr(msb_module.shutil, "which", lambda name: "/usr/bin/msb")
    resolved = resolve_msb_binary_details(str(config_binary), environ={})
    assert resolved.path == config_binary
    assert resolved.source == "[msb] binary"


def test_resolve_msb_binary_bundled_beats_path(tmp_path, monkeypatch):
    monkeypatch.setattr(msb_module, "_bundled_msb_path", lambda: Path("/bundled/msb"))
    monkeypatch.setattr(msb_module.shutil, "which", lambda name: "/usr/bin/msb")
    resolved = resolve_msb_binary_details(None, environ={})
    assert resolved.path == Path("/bundled/msb")
    assert resolved.source == "bundled in the microsandbox package"


def test_resolve_msb_binary_rejects_msb_path_that_does_not_exist(tmp_path):
    with pytest.raises(MsbNotFoundError, match="MSB_PATH"):
        resolve_msb_binary(None, environ={"MSB_PATH": str(tmp_path / "absent")})


def test_resolve_msb_binary_rejects_msb_path_conflicting_with_config(tmp_path):
    env_binary = tmp_path / "env-msb"
    env_binary.touch()
    config_binary = tmp_path / "config-msb"
    config_binary.touch()
    with pytest.raises(MsbPathConflictError) as excinfo:
        resolve_msb_binary(str(config_binary), environ={"MSB_PATH": str(env_binary)})
    message = str(excinfo.value)
    assert str(env_binary) in message
    assert str(config_binary) in message
    assert "Unset MSB_PATH" in message


def test_resolve_msb_binary_accepts_msb_path_matching_config_via_symlink(
    tmp_path,
):
    target = tmp_path / "real-msb"
    target.touch()
    env_link = tmp_path / "env-link"
    env_link.symlink_to(target)
    config_link = tmp_path / "config-link"
    config_link.symlink_to(target)
    resolved = resolve_msb_binary_details(
        str(config_link), environ={"MSB_PATH": str(env_link)}
    )
    assert resolved.path == env_link
    assert resolved.source == "MSB_PATH"


def test_probe_version_parses_semver(tmp_path):
    fake = tmp_path / "msb"
    fake.write_text("#!/bin/sh\necho 'msb 0.7.11'\n")
    fake.chmod(0o755)
    assert probe_version(fake) == "0.7.11"


def test_probe_version_returns_none_on_garbage(tmp_path):
    fake = tmp_path / "msb"
    fake.write_text("#!/bin/sh\necho 'nothing useful'\n")
    fake.chmod(0o755)
    assert probe_version(fake) is None


def test_check_version_warns_on_drift(tmp_path, caplog):
    import logging

    fake = tmp_path / "msb"
    fake.write_text("#!/bin/sh\necho 'msb 9.9.9'\n")
    fake.chmod(0o755)
    with caplog.at_level(logging.WARNING):
        version = check_version(fake, expected="0.7.11")
    assert version == "9.9.9"
    assert any("differs" in record.getMessage() for record in caplog.records)


def test_check_version_skips_drift_check_for_bundled_binary(
    tmp_path, monkeypatch, caplog
):
    import logging

    fake_bundled = tmp_path / "bundled-msb"
    fake_bundled.write_text("#!/bin/sh\necho 'msb 9.9.9'\n")
    fake_bundled.chmod(0o755)
    monkeypatch.setattr(msb_module, "_bundled_msb_path", lambda: fake_bundled)
    with caplog.at_level(logging.DEBUG):
        version = check_version(fake_bundled, expected="0.7.11")
    assert version == "9.9.9"
    assert not any("differs" in record.getMessage() for record in caplog.records)
    # The skip is silent: no per-invocation noise for the (correct)
    # bundled-binary path, even at DEBUG level.
    assert not caplog.records


def test_bundled_msb_path_is_the_wheel_binary():
    """The bundled path comes from the wheel layout, not the SDK resolver."""
    pytest.importorskip("microsandbox")
    import microsandbox

    expected = Path(microsandbox.__file__).parent / "_bundled" / "bin" / "msb"
    assert msb_module._bundled_msb_path() == expected
    assert expected.is_file()


def test_bundled_msb_path_ignores_msb_path(tmp_path, monkeypatch):
    """MSB_PATH selects the runtime binary; the wheel binary stays the same."""
    pytest.importorskip("microsandbox")
    import microsandbox

    other = tmp_path / "bin" / "msb"
    other.parent.mkdir()
    # The layout msb accepts: a lib directory with libkrunfw next to bin.
    (tmp_path / "lib").mkdir()
    other.touch()
    monkeypatch.setenv("MSB_PATH", str(other))
    expected = Path(microsandbox.__file__).parent / "_bundled" / "bin" / "msb"
    assert msb_module._bundled_msb_path() == expected


def test_is_bundled_msb_false_for_the_msb_path_binary(tmp_path, monkeypatch):
    """A binary selected through MSB_PATH is not the bundled one."""
    bundled = tmp_path / "wheel" / "msb"
    bundled.parent.mkdir()
    bundled.touch()
    other = tmp_path / "bin" / "msb"
    other.parent.mkdir()
    other.touch()
    monkeypatch.setattr(msb_module, "_bundled_msb_path", lambda: bundled)
    monkeypatch.setenv("MSB_PATH", str(other))
    assert msb_module.is_bundled_msb(other) is False
    assert msb_module.is_bundled_msb(bundled) is True


def test_is_bundled_msb_false_after_the_runtime_was_pinned(tmp_path):
    """A pinned runtime path does not turn that binary into the bundled one."""
    pytest.importorskip("microsandbox")
    from agent_circus.msb_sdk import set_runtime_msb_path

    pinned = tmp_path / "pinned" / "msb"
    pinned.parent.mkdir()
    pinned.touch()
    set_runtime_msb_path(str(pinned))
    try:
        assert msb_module.is_bundled_msb(pinned) is False
    finally:
        restore = msb_module._bundled_msb_path()
        if restore is not None:
            set_runtime_msb_path(str(restore))


def test_check_version_warns_for_the_msb_path_binary(tmp_path, monkeypatch, caplog):
    """The drift check stays on for a binary selected through MSB_PATH."""
    import logging

    bundled = tmp_path / "wheel" / "msb"
    bundled.parent.mkdir()
    other = tmp_path / "bin" / "msb"
    other.parent.mkdir()
    other.write_text("#!/bin/sh\necho 'msb 9.9.9'\n")
    other.chmod(0o755)
    monkeypatch.setattr(msb_module, "_bundled_msb_path", lambda: bundled)
    monkeypatch.setenv("MSB_PATH", str(other))
    with caplog.at_level(logging.WARNING):
        version = check_version(other, expected="0.7.11")
    assert version == "9.9.9"
    assert any("differs" in record.getMessage() for record in caplog.records)


def test_check_version_passes_when_versions_match(tmp_path, caplog):
    import logging

    fake = tmp_path / "msb"
    fake.write_text("#!/bin/sh\necho 'msb 0.7.12'\n")
    fake.chmod(0o755)
    with caplog.at_level(logging.WARNING):
        version = check_version(fake, expected="0.7.12")
    assert version == "0.7.12"
    assert not any("differs" in record.getMessage() for record in caplog.records)


def test_expected_msb_version_follows_installed_distribution():
    """The expected version tracks the installed microsandbox wheel."""
    pytest.importorskip("microsandbox")
    from importlib.metadata import version as dist_version

    assert msb_module.expected_msb_version() == dist_version("microsandbox")


def test_expected_msb_version_returns_none_without_distribution(monkeypatch):
    """A missing microsandbox distribution yields no expected version."""
    from importlib.metadata import PackageNotFoundError

    def _raise(name: str) -> str:
        raise PackageNotFoundError(name)

    monkeypatch.setattr(msb_module, "_dist_version", _raise)
    assert msb_module.expected_msb_version() is None


def test_check_version_skips_drift_check_without_expected_version(
    tmp_path, monkeypatch, caplog
):
    import logging

    fake = tmp_path / "msb"
    fake.write_text("#!/bin/sh\necho 'msb 9.9.9'\n")
    fake.chmod(0o755)
    monkeypatch.setattr(msb_module, "_bundled_msb_path", lambda: None)
    monkeypatch.setattr(msb_module, "expected_msb_version", lambda: None)
    with caplog.at_level(logging.DEBUG):
        version = check_version(fake)
    assert version == "9.9.9"
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)
    assert any(
        "Skipping msb version drift check" in r.getMessage() for r in caplog.records
    )


def test_invoker_raises_command_error_with_stderr(tmp_path):
    fake = tmp_path / "msb"
    fake.write_text("#!/bin/sh\necho boom >&2\nexit 3\n")
    fake.chmod(0o755)
    invoker = MsbInvoker(fake)
    with pytest.raises(MsbCommandError) as exc_info:
        invoker.run(["frobnicate"])
    assert exc_info.value.returncode == 3
    assert "boom" in exc_info.value.stderr


def test_invoker_returns_completed_process_on_success(tmp_path):
    fake = tmp_path / "msb"
    fake.write_text("#!/bin/sh\necho ok\n")
    fake.chmod(0o755)
    result = MsbInvoker(fake).run(["list"])
    assert result.returncode == 0
    assert result.stdout.strip() == "ok"


def test_invoker_appends_remediation_hint_for_storage_perm_error(tmp_path):
    fake = tmp_path / "msb"
    fake.write_text(
        "#!/bin/sh\n"
        "echo 'error: io error: catalog ancestor /home/x/.microsandbox "
        "permits path substitution; use a storage root protected from "
        "other accounts' >&2\nexit 1\n"
    )
    fake.chmod(0o755)
    with pytest.raises(MsbCommandError) as exc_info:
        MsbInvoker(fake).run(["list"])
    assert "permits path substitution" in str(exc_info.value)
    assert "chmod g-w,o-w" in str(exc_info.value)


def test_remediation_hint_empty_for_unknown_errors():
    from agent_circus.msb import remediation_hint

    assert remediation_hint("some unrelated failure") == ""


def test_remediation_hint_names_the_libkrunfw_fix():
    from agent_circus.msb import remediation_hint

    stderr = (
        "RuntimeIncompleteError: /tmp/fake/bin/msb has no matching "
        "libkrunfw; run setup::install_runtime or set MSB_PATH and "
        "MSB_LIBKRUNFW_PATH"
    )
    hint = remediation_hint(stderr)
    assert "libkrunfw library in the lib directory" in hint
    assert "unset MSB_PATH" in hint


def test_invoker_reports_missing_binary(tmp_path):
    invoker = MsbInvoker(tmp_path / "absent")
    with pytest.raises(MsbCommandError, match="Failed to execute"):
        invoker.run(["list"])


def test_invoker_times_out(tmp_path):
    fake = tmp_path / "msb"
    fake.write_text("#!/bin/sh\nsleep 5\n")
    fake.chmod(0o755)
    with pytest.raises(MsbCommandError, match="timed out"):
        MsbInvoker(fake).run(["list"], timeout=0.2)


def test_invoker_run_never_reads_host_stdin(tmp_path, monkeypatch):
    """Helper invocations must not consume the host's stdin descriptor.

    Piped ``msb exec`` reads host stdin unconditionally (forwarding it to the
    guest). When agent-circus probes the sandbox or writes the pi trust file,
    an inherited stdin would steal bytes from a concurrent ACP stream — for
    example the editor's initialize request.
    """
    recorded: dict = {}
    real_run = msb_module.subprocess.run

    def fake_run(argv, **kwargs):
        recorded["stdin"] = kwargs.get("stdin")
        return real_run(argv, **kwargs)

    monkeypatch.setattr(msb_module.subprocess, "run", fake_run)
    fake = tmp_path / "msb"
    fake.write_text("#!/bin/sh\necho ok\n")
    fake.chmod(0o755)
    MsbInvoker(fake).run(["list"])
    assert recorded["stdin"] is subprocess.DEVNULL


def test_version_probe_uses_real_bundled_binary_when_available():
    """Smoke check: the bundled msb reports the installed wheel version."""
    pytest.importorskip("microsandbox")
    from importlib.metadata import version as dist_version

    binary = resolve_msb_binary(None)
    result = subprocess.run(
        [str(binary), "--version"], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0
    assert dist_version("microsandbox") in result.stdout
