"""Shared test isolation fixtures."""

from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any

import oci_helpers
import pytest

import agent_circus.cli as cli_module
import agent_circus.doctor as doctor_module
from agent_circus.doctor import DoctorResult, DoctorStatus
from agent_circus.exceptions import MsbCommandError
from agent_circus.images import ImageEntry
from agent_circus.msb_sdk import ExecOutcome
from agent_circus.sandbox import (
    parse_metrics_output,
    parse_sandbox_list_output,
    parse_volume_list_output,
)


class CallsGateway:
    """SDK gateway fake that serves the fake invoker's canned answers.

    Every operation turns into the msb argv the binary backend would
    have run, so the recorded ``invocations`` and the canned stdout of
    the ``fake_msb`` fixture keep working on the sdk path: ``list``
    returns ``calls["stdout"]``, ``inspect`` the per-sandbox inspect
    document, and everything else ``calls["stdout"]`` with exit code 0.
    """

    def __init__(self, run: Any, calls: dict[str, Any] | None = None) -> None:
        self._run = run
        self._calls = calls if calls is not None else {}
        self.boot_calls: list[dict[str, Any]] = []
        self.exec_calls: list[list[str]] = []
        #: Per-exec-call env overrides (``None`` when the call had none),
        #: parallel to ``exec_calls``.
        self.exec_envs: list[dict[str, str] | None] = []
        self.stop_calls: list[tuple[str, dict[str, Any]]] = []
        self.remove_calls: list[tuple[str, dict[str, Any]]] = []
        self.start_calls: list[str] = []
        self.copy_calls: list[tuple[str, str, str]] = []

    def _outcome(self, args: list[str], *, check: bool = True) -> ExecOutcome:
        result = self._run(args, check=check)
        return ExecOutcome(
            exit_code=result.returncode,
            stdout=result.stdout or "",
            stderr=result.stderr or "",
        )

    def _outcome_msb_error(self, args: list[str], operation: str = "run") -> None:
        """Run *args* like a ``check=True`` gateway call.

        Raises ``MsbCommandError`` on failure with the raw msb stderr in
        the message, the shape ``_map_error`` produces for SDK errors,
        so error-text matching in callers behaves the same.
        """
        outcome = self._outcome(args)
        if outcome.exit_code != 0:
            raise MsbCommandError(
                f"msb {operation} failed: {outcome.stderr.strip()}",
                returncode=outcome.exit_code,
                stderr=outcome.stderr,
            )

    async def list_sandboxes(self, *, running_only: bool = False):
        args = ["list"]
        if running_only:
            args.append("--running")
        args.extend(("--format", "json"))
        outcome = self._outcome(args)
        if outcome.exit_code != 0:
            raise MsbCommandError(
                f"msb list failed with exit code {outcome.exit_code}: "
                f"{outcome.stderr.strip()}",
                returncode=outcome.exit_code,
                stderr=outcome.stderr,
            )
        return parse_sandbox_list_output(outcome.stdout)

    async def saved_config(self, name: str) -> str:
        return self._outcome(["inspect", name, "--format", "json"]).stdout

    async def metrics(self, *, timeout: float | None = None):
        outcome = self._outcome(["metrics", "--format", "json"])
        if outcome.exit_code != 0:
            raise MsbCommandError(
                f"msb metrics failed with exit code {outcome.exit_code}: "
                f"{outcome.stderr.strip()}",
                returncode=outcome.exit_code,
                stderr=outcome.stderr,
            )
        return parse_metrics_output(outcome.stdout)

    async def list_volumes(self):
        return parse_volume_list_output(
            self._outcome(["volume", "list", "--format", "json"]).stdout
        )

    async def list_images(self):
        import json as _json

        payload = _json.loads(
            self._outcome(["image", "list", "--format", "json"]).stdout or "[]"
        )
        return [
            ImageEntry(
                reference=entry.get("reference", ""),
                size_bytes=entry.get("size_bytes"),
            )
            for entry in payload
        ]

    async def image_exists(self, reference: str) -> bool:
        return self._outcome(["image", "inspect", reference]).exit_code == 0

    async def start(self, name: str) -> None:
        self.start_calls.append(name)
        self._outcome(["start", name])

    async def boot(self, name: str, **kwargs: Any) -> None:
        self.boot_calls.append({"name": name, **kwargs})
        self._outcome_msb_error(["run", "--name", name, "--detach"])

    async def stop(self, name: str, *, force: bool = False, timeout=None) -> None:
        self.stop_calls.append((name, {"force": force}))
        self._outcome(["stop", "--force", name] if force else ["stop", name])

    async def remove(self, name: str, *, force: bool = False) -> None:
        self.remove_calls.append((name, {"force": force}))
        self._outcome(["remove", "--force", name] if force else ["remove", name])

    async def exec(
        self,
        name,
        command,
        *,
        check=True,
        env=None,
        workdir=None,
        user=None,
        stdin_bytes=None,
        timeout=None,
    ) -> ExecOutcome:
        self.exec_calls.append(list(command))
        self.exec_envs.append(dict(env) if env else None)
        outcome = self._outcome(["exec", name, "--", *command], check=check)
        if check and outcome.exit_code != 0:
            raise MsbCommandError(
                f"msb exec {name} failed with exit code {outcome.exit_code}: "
                f"{outcome.stderr.strip()}",
                returncode=outcome.exit_code,
                stderr=outcome.stderr,
            )
        return outcome

    async def exec_pass_through(self, name, command, **kwargs) -> int:
        self.exec_calls.append(list(command))
        self.exec_envs.append(dict(kwargs["env"]) if kwargs.get("env") else None)
        return self._outcome(["exec", name, "--", *command]).exit_code

    async def exec_piped(self, name, command, **kwargs) -> int:
        self.exec_calls.append(list(command))
        self.exec_envs.append(dict(kwargs["env"]) if kwargs.get("env") else None)
        return self._outcome(["exec", name, "--", *command]).exit_code

    async def attach(self, name, command, **kwargs) -> int:
        self.exec_calls.append(list(command))
        self.exec_envs.append(dict(kwargs["env"]) if kwargs.get("env") else None)
        return self._outcome(["exec", name, "--tty", "--", *command]).exit_code

    async def open_shell(self, name, command, **kwargs) -> Any:
        self.exec_calls.append(list(command))
        return None

    async def acp_stream(self, name, command, **kwargs) -> int:
        self.exec_calls.append(list(command))
        self.exec_envs.append(dict(kwargs["env"]) if kwargs.get("env") else None)
        return self._outcome(
            ["exec", name, "--stream", "--quiet", "--", *command]
        ).exit_code

    async def copy_file(self, name: str, host_path: str, guest_path: str) -> None:
        self.copy_calls.append((name, host_path, guest_path))
        # Like gateway.copy_file: a failing transfer triggers the repair
        # execs (mkdir -p, stale-symlink cleanup) and one retry.
        parent = str(PurePosixPath(guest_path).parent)
        try:
            self._outcome_msb_error(
                ["copy", "-q", host_path, f"{name}:{guest_path}"], operation="copy"
            )
            return
        except MsbCommandError:
            pass
        self._outcome(["exec", name, "--", "mkdir", "-p", parent])
        self._outcome(["exec", name, "--", "sh", "-c", f"rm -f -- {guest_path}"])
        self._outcome_msb_error(
            ["copy", "-q", host_path, f"{name}:{guest_path}"], operation="copy"
        )

    async def read_log(self, name, command, *, timeout: float) -> ExecOutcome:
        return await self.exec(name, command, check=False, timeout=timeout)


@pytest.fixture
def fake_msb(monkeypatch):
    """Patch the CLI to use a fake msb binary returning canned JSON.

    ``list`` calls return ``calls["stdout"]``, ``inspect`` calls return
    ``calls["inspect_stdout"]`` (default: no ports), or a per-sandbox
    entry from ``calls["inspect_outputs"]`` keyed by sandbox name when
    present. Every invocation is recorded in ``calls["invocations"]``.
    The SDK gateway reads the same canned answers through
    :class:`CallsGateway`, so the sdk path (the only backend) needs no
    per-test gateway patch; a test can still patch
    ``cli_module.create_gateway`` with :class:`fake_gateway.FakeGateway`
    to assert on structured gateway calls.
    """
    calls: dict[str, Any] = {"invocations": []}

    class FakeInvoker:
        def __init__(self, binary: Path) -> None:
            self.binary = binary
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

    invoker = FakeInvoker(Path("/fake"))
    calls["binary"] = Path("/fake")
    gateway = CallsGateway(invoker.run, calls)
    calls["gateway"] = gateway
    monkeypatch.setattr(cli_module, "create_gateway", lambda b: gateway)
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
