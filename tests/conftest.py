"""Shared test isolation fixtures."""

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import oci_helpers
import pytest

import agent_circus.cli as cli_module
import agent_circus.doctor as doctor_module
from agent_circus.doctor import DoctorResult, DoctorStatus


@pytest.fixture
def fake_msb(monkeypatch):
    """Patch the CLI to use a fake msb binary returning canned JSON.

    ``list`` calls return ``calls["stdout"]``, ``inspect`` calls return
    ``calls["inspect_stdout"]`` (default: no ports), or a per-sandbox
    entry from ``calls["inspect_outputs"]`` keyed by sandbox name when
    present. Every invocation is recorded in ``calls["invocations"]``.
    """
    calls: dict[str, Any] = {"invocations": []}

    class FakeInvoker:
        def __init__(self, binary: Path) -> None:
            calls["binary"] = binary

        def run(self, args, **kwargs):
            calls["args"] = args
            calls["invocations"].append(args)
            if args and args[0] == "inspect":
                outputs = calls.get("inspect_outputs")
                if outputs is not None:
                    stdout = outputs.get(args[1], "")
                else:
                    stdout = calls["inspect_stdout"]
            else:
                stdout = calls["stdout"]
            return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    def setup(stdout: str) -> None:
        calls["stdout"] = stdout
        calls.setdefault("inspect_stdout", '{"config": {}}')
        monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path("/fake"))
        monkeypatch.setattr(cli_module, "check_version", lambda binary: "0.7.12")
        monkeypatch.setattr(cli_module, "MsbInvoker", FakeInvoker)

    setup("[]")
    return calls


@pytest.fixture(autouse=True)
def prepared_composite_image(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer the composite image preparation without work.

    The lifecycle tests run without msb and without the network; the
    preparation would pull the base and boot the installer. Tests that
    exercise the preparation (test_lifecycle_composite.py,
    test_composite.py) patch ``agent_circus.cli.prepare_composite_image``
    again inside the test.

    :param monkeypatch: Pytest environment patch helper.
    :returns: None.
    """
    from agent_circus.composite import PreparedImage

    monkeypatch.setattr(
        cli_module,
        "prepare_composite_image",
        lambda *args, **kwargs: PreparedImage(
            tag="localhost/agent-circus:aaaaaaaaaaaa",
            base_tag=None,
            loaded=False,
            installed=(),
        ),
    )


@pytest.fixture(autouse=True)
def usable_kvm(monkeypatch: pytest.MonkeyPatch) -> None:
    """Assume a usable /dev/kvm in CLI tests.

    Test hosts (and containers) often have no KVM device; the boot path
    checks it before msb runs, which would fail every up/exec/start
    test, and doctor would always exit non-zero. Tests that need the
    failure patch ``agent_circus.cli.kvm_access_problem`` again inside
    the test.

    :param monkeypatch: Pytest environment patch helper.
    :returns: None.
    """
    monkeypatch.setattr(cli_module, "kvm_access_problem", lambda *a, **k: None)
    monkeypatch.setattr(
        doctor_module,
        "check_host_kvm",
        lambda *a, **k: DoctorResult(
            "host.kvm", DoctorStatus.PASS, "The current user can use /dev/kvm."
        ),
    )


@pytest.fixture(autouse=True)
def isolate_user_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests independent of the invoking user's Agent Circus state.

    Config isolation also covers ``XDG_CONFIG_HOME``: on hosts with a real
    ``~/.config/agent-circus/config.toml``, unsupported-key warnings from
    that file would otherwise leak into CLI output captured by
    ``CliRunner`` and break exact-output assertions.

    :param tmp_path: Per-test temporary directory.
    :param monkeypatch: Pytest environment patch helper.
    :returns: None.
    """
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))


@pytest.fixture()
def oci_registry() -> Iterator[oci_helpers.FakeRegistry]:
    """Serve one fake Registry v2 server on 127.0.0.1 for the test.

    :yields: The fake registry; ``host`` is ``127.0.0.1:<port>``.
    """
    with oci_helpers.serve_fake_registry() as fake:
        yield fake
