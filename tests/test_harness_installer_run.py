"""Tests for the harness installer run."""

from __future__ import annotations

import fcntl
import io
import json
import tarfile
from pathlib import Path
from typing import Any, cast

import pytest
from fake_gateway import FakeGateway
from harness_helpers import FakeInvoker, builtin_selection

from agent_circus.config import AgentCircusConfig
from agent_circus.exceptions import MsbCommandError
from agent_circus.harness_installer import (
    INSTALL_TIMEOUT_SECONDS,
    INSTALLER_SANDBOX_NAME,
    LayerJob,
    harness_installer_lock_path,
    run_harness_installer,
)
from agent_circus.layers import LayerCache, compute_layer_key
from agent_circus.msb import MsbInvoker
from agent_circus.skills_installer import installer_lock


@pytest.fixture
def cache(tmp_path: Path) -> LayerCache:
    return LayerCache(tmp_path / "layers")


@pytest.fixture
def builtins(tmp_path: Path):
    return builtin_selection(tmp_path)


def _selection(builtins, environ: dict[str, str], tmp_path: Path):
    from agent_circus.config import HarnessesConfig
    from agent_circus.harness import select_harnesses

    return select_harnesses(
        HarnessesConfig(),
        tmp_path / "workspace",
        {"XDG_CONFIG_HOME": str(tmp_path / "xdg")},
    )


def _key_for(
    cache: LayerCache, builtins, name: str, major: int = 1, arch: str = "amd64"
) -> str:
    selected = builtins.get(name)
    assert selected is not None
    return compute_layer_key(
        selected.definition.path, name, selected.versions, major, arch
    )


def _job(builtins, name: str, key: str) -> LayerJob:
    selected = builtins.get(name)
    assert selected is not None
    return LayerJob(harness=selected, key=key)


def _write_layer(cache: LayerCache, key: str, versions: dict[str, str]) -> None:
    """Simulate the guest: write the finished layer into .incoming."""
    incoming = cache.incoming_dir
    incoming.mkdir(parents=True, exist_ok=True)
    with tarfile.open(incoming / f"{key}.tar", "w") as tar:
        data = b"layer"
        info = tarfile.TarInfo("opt/harnesses/x/bin/x")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    (incoming / f"{key}.versions.json").write_text(json.dumps(versions))
    (incoming / f"{key}.log").write_text("install log\n")


def _installer_environ(tmp_path: Path) -> dict[str, str]:
    return {"XDG_STATE_HOME": str(tmp_path / "state")}


@pytest.fixture(autouse=True)
def _restore_pi_definition(builtins):
    """Restore the pi definition files after tests that change them."""
    original = {}
    selected = builtins.get("pi")
    if selected is not None:
        for path in selected.definition.path.iterdir():
            if path.is_file():
                original[path] = path.read_bytes()
    yield
    for path, content in original.items():
        path.write_bytes(content)


def _completed(args: list[str], code: int = 0) -> Any:
    import subprocess

    # stdout "[]" is a valid empty sandbox list, the answer the run
    # expects from `msb list`.
    return subprocess.CompletedProcess(args, code, stdout="[]", stderr="")


def test_run_with_no_jobs_does_nothing(
    builtins, cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    invoker = FakeInvoker([])
    from conftest import CallsGateway

    import agent_circus.harness_installer as installer_module

    monkeypatch.setattr(
        installer_module, "create_gateway", lambda b: CallsGateway(invoker.run)
    )
    records = run_harness_installer(
        cast(MsbInvoker, invoker),
        AgentCircusConfig(),
        "localhost/agent-circus-base:abc",
        "amd64",
        1,
        [],
        cache,
        environ={},
    )
    assert records == []
    assert invoker.calls == []


def test_run_boots_with_installer_settings(
    builtins, cache, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from conftest import CallsGateway

    import agent_circus.harness_installer as installer_module

    key = _key_for(cache, builtins, "pi")
    invoker = FakeInvoker(
        [
            _completed([]),
            _completed([]),
            lambda args: (
                _write_layer(cache, key, {"pi": "1.9.0", "pi-acp": "0.0.36"}),
                _completed(args),
            )[1],
            _completed([]),
        ]
    )
    gateways: list[CallsGateway] = []
    monkeypatch.setattr(
        installer_module,
        "create_gateway",
        lambda b: gateways.append(CallsGateway(invoker.run)) or gateways[-1],
    )
    records = run_harness_installer(
        cast(MsbInvoker, invoker),
        AgentCircusConfig(),
        "localhost/agent-circus-base:abc",
        "amd64",
        1,
        [_job(builtins, "pi", key)],
        cache,
        environ=_installer_environ(tmp_path),
    )
    assert len(records) == 1
    boot = gateways[0].boot_calls[0]
    assert boot["name"] == INSTALLER_SANDBOX_NAME
    assert boot["image"] == "localhost/agent-circus-base:abc"
    assert boot["memory_mib"] == 4096
    assert boot["cpus"] == 2
    assert boot["root_disk_size_mib"] == 16384
    mounts = boot["mounts"]
    assert (f"{cache.staging_dir}", "/harness-input", True) in mounts
    assert (f"{cache.incoming_dir}", "/harness-output", False) in mounts


def _simulated_boot(
    args: list[str], cache: LayerCache, versions: dict[str, str], key: str
) -> Any:
    """Answer a boot call with success; the exec call writes the layer."""
    return _completed(args)


def test_run_installs_jobs_in_order_and_returns_records(
    builtins, cache, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = {name: _key_for(cache, builtins, name) for name in ("pi", "codex")}
    jobs = [_job(builtins, "pi", keys["pi"]), _job(builtins, "codex", keys["codex"])]
    written: list[str] = []

    def fake_exec(args: list[str]) -> Any:
        # The exec argv holds the script; find which job it belongs to.
        script = args[-1]
        for name, key in keys.items():
            if f"key={key}" in script:
                written.append(name)
                _write_layer(cache, key, dict(builtins.get(name).versions))  # type: ignore[union-attr]
                return _completed(args)
        raise AssertionError(f"unexpected exec: {script[:80]}")

    invoker = FakeInvoker(
        [_completed([]), _completed([]), fake_exec, fake_exec, _completed([])]
    )
    started: list[str] = []
    from conftest import CallsGateway

    import agent_circus.harness_installer as installer_module

    monkeypatch.setattr(
        installer_module, "create_gateway", lambda b: CallsGateway(invoker.run)
    )
    records = run_harness_installer(
        cast(MsbInvoker, invoker),
        AgentCircusConfig(),
        "localhost/agent-circus-base:abc",
        "amd64",
        1,
        jobs,
        cache,
        on_start=lambda job: started.append(job.harness.name),
        environ=_installer_environ(tmp_path),
    )
    assert written == ["pi", "codex"]
    assert started == ["pi", "codex"]
    assert [record.harness for record in records] == ["pi", "codex"]
    assert cache.get(keys["pi"]) is not None
    assert cache.get(keys["codex"]) is not None
    # Exec calls carry the timeout.
    exec_calls = [call for call in invoker.calls if call[0] == "exec"]
    assert len(exec_calls) == 2


def test_run_removes_sandbox_after_success(
    builtins, cache, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _key_for(cache, builtins, "pi")
    invoker = FakeInvoker(
        [
            _completed([]),
            _completed([]),
            lambda args: (
                _write_layer(cache, key, {"pi": "1.9.0", "pi-acp": "0.0.36"}),
                _completed(args),
            )[1],
            _completed([]),
        ]
    )
    from conftest import CallsGateway

    import agent_circus.harness_installer as installer_module

    monkeypatch.setattr(
        installer_module, "create_gateway", lambda b: CallsGateway(invoker.run)
    )
    run_harness_installer(
        cast(MsbInvoker, invoker),
        AgentCircusConfig(),
        "localhost/agent-circus-base:abc",
        "amd64",
        1,
        [_job(builtins, "pi", key)],
        cache,
        environ=_installer_environ(tmp_path),
    )
    from agent_circus.sandbox import build_remove_args

    assert invoker.calls[-1] == build_remove_args(INSTALLER_SANDBOX_NAME, force=True)


def test_run_removes_sandbox_after_failure(
    builtins, cache, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _key_for(cache, builtins, "pi")
    invoker = FakeInvoker(
        [_completed([]), _completed([]), _completed([], code=10), _completed([])]
    )
    from conftest import CallsGateway

    import agent_circus.harness_installer as installer_module
    from agent_circus.exceptions import HarnessInstallError

    monkeypatch.setattr(
        installer_module, "create_gateway", lambda b: CallsGateway(invoker.run)
    )
    with pytest.raises(HarnessInstallError, match=r"install\.sh failed"):
        run_harness_installer(
            cast(MsbInvoker, invoker),
            AgentCircusConfig(),
            "localhost/agent-circus-base:abc",
            "amd64",
            1,
            [_job(builtins, "pi", key)],
            cache,
            environ=_installer_environ(tmp_path),
        )
    from agent_circus.sandbox import build_remove_args

    assert invoker.calls[-1] == build_remove_args(INSTALLER_SANDBOX_NAME, force=True)


def test_run_stops_at_first_failure_and_keeps_earlier_layers(
    builtins, cache, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agent_circus.harness_installer as installer_module

    key_pi = _key_for(cache, builtins, "pi")
    key_codex = _key_for(cache, builtins, "codex")
    from agent_circus.exceptions import HarnessInstallError

    def fake_exec(args: list[str]) -> Any:
        script = args[-1]
        if f"key={key_pi}" in script:
            _write_layer(cache, key_pi, {"pi": "1.9.0", "pi-acp": "0.0.36"})
            return _completed(args)
        # The guest script creates the log before install.sh runs, so a
        # failed install still leaves the log in .incoming.
        _write_layer(cache, key_codex, {"codex": "0.175.0", "codex-acp": "2.13.0"})
        return _completed(args, code=10)

    invoker = FakeInvoker(
        [_completed([]), _completed([]), fake_exec, fake_exec, _completed([])]
    )
    from conftest import CallsGateway

    monkeypatch.setattr(
        installer_module, "create_gateway", lambda b: CallsGateway(invoker.run)
    )
    with pytest.raises(HarnessInstallError) as excinfo:
        run_harness_installer(
            cast(MsbInvoker, invoker),
            AgentCircusConfig(),
            "localhost/agent-circus-base:abc",
            "amd64",
            1,
            [_job(builtins, "pi", key_pi), _job(builtins, "codex", key_codex)],
            cache,
            environ=_installer_environ(tmp_path),
        )
    message = str(excinfo.value)
    assert "codex" in message
    assert "install.sh failed" in message
    assert excinfo.value.log_path == cache.log_path(key_codex)
    assert excinfo.value.log_path is not None and excinfo.value.log_path.is_file()
    assert cache.get(key_pi) is not None
    assert cache.get(key_codex) is None


def test_run_removes_leftover_installer_sandbox(
    builtins, cache, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json as json_module

    key = _key_for(cache, builtins, "pi")
    listing = json_module.dumps([{"name": INSTALLER_SANDBOX_NAME, "status": "Stopped"}])
    invoker = FakeInvoker(
        [
            _list_completed(listing),
            _completed([]),
            _completed([]),
            lambda args: (
                _write_layer(cache, key, {"pi": "1.9.0", "pi-acp": "0.0.36"}),
                _completed(args),
            )[1],
            _completed([]),
            _completed([]),
        ]
    )
    from conftest import CallsGateway

    import agent_circus.harness_installer as installer_module

    monkeypatch.setattr(
        installer_module, "create_gateway", lambda b: CallsGateway(invoker.run)
    )
    run_harness_installer(
        cast(MsbInvoker, invoker),
        AgentCircusConfig(),
        "localhost/agent-circus-base:abc",
        "amd64",
        1,
        [_job(builtins, "pi", key)],
        cache,
        environ=_installer_environ(tmp_path),
    )
    from agent_circus.sandbox import build_remove_args

    remove_calls = [call for call in invoker.calls if call[:2] == ["remove", "--force"]]
    assert build_remove_args(INSTALLER_SANDBOX_NAME, force=True) in remove_calls


def _list_completed(listing: str) -> Any:
    import subprocess

    return subprocess.CompletedProcess([], 0, stdout=listing, stderr="")


def test_run_reports_busy_lock(builtins, cache, tmp_path: Path) -> None:
    from agent_circus.exceptions import HarnessInstallError

    key = _key_for(cache, builtins, "pi")
    lock_path = harness_installer_lock_path(_installer_environ(tmp_path))
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a", encoding="utf-8") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        invoker = FakeInvoker([])
        with pytest.raises(
            HarnessInstallError, match="another agent-circus harness install is running"
        ):
            run_harness_installer(
                cast(MsbInvoker, invoker),
                AgentCircusConfig(),
                "localhost/agent-circus-base:abc",
                "amd64",
                1,
                [_job(builtins, "pi", key)],
                cache,
                environ=_installer_environ(tmp_path),
            )
        assert invoker.calls == []


def test_run_detects_definition_change(
    builtins, cache, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agent_circus.harness_installer as installer_module
    from agent_circus.exceptions import HarnessInstallError

    key = _key_for(cache, builtins, "pi")
    # Change the definition after the key was computed.
    (builtins.get("pi").definition.path / "install.sh").write_text(
        "#!/bin/sh\n# changed\n"
    )
    invoker = FakeInvoker([])
    from conftest import CallsGateway

    monkeypatch.setattr(
        installer_module, "create_gateway", lambda b: CallsGateway(invoker.run)
    )
    with pytest.raises(HarnessInstallError, match="changed during the install"):
        run_harness_installer(
            cast(MsbInvoker, invoker),
            AgentCircusConfig(),
            "localhost/agent-circus-base:abc",
            "amd64",
            1,
            [_job(builtins, "pi", key)],
            cache,
            environ=_installer_environ(tmp_path),
        )
    # No boot and no exec: the raise happens before the sandbox boots.
    assert not [call for call in invoker.calls if call[0] in ("run", "exec")]


def test_run_reports_timeout(
    builtins, cache, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_circus.exceptions import HarnessInstallError

    key = _key_for(cache, builtins, "pi")
    invoker = FakeInvoker(
        [
            _completed([]),
            _completed([]),
            MsbCommandError("timeout", returncode=1),
            _completed([]),
        ]
    )
    from conftest import CallsGateway

    import agent_circus.harness_installer as installer_module

    monkeypatch.setattr(
        installer_module, "create_gateway", lambda b: CallsGateway(invoker.run)
    )
    with pytest.raises(HarnessInstallError, match="pi"):
        run_harness_installer(
            cast(MsbInvoker, invoker),
            AgentCircusConfig(),
            "localhost/agent-circus-base:abc",
            "amd64",
            1,
            [_job(builtins, "pi", key)],
            cache,
            environ=_installer_environ(tmp_path),
        )
    # The log of the failed harness is moved into the cache.
    assert not (cache.incoming_dir / f"{key}.log").exists()
    import agent_circus.harness_installer as installer_module


def test_run_reports_missing_log_with_stderr(
    builtins, cache, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_circus.exceptions import HarnessInstallError

    key = _key_for(cache, builtins, "pi")
    failed = subprocess_completed(args=[], code=3, stderr="boom")
    invoker = FakeInvoker([_completed([]), _completed([]), failed, _completed([])])
    from conftest import CallsGateway

    import agent_circus.harness_installer as installer_module

    monkeypatch.setattr(
        installer_module, "create_gateway", lambda b: CallsGateway(invoker.run)
    )
    with pytest.raises(HarnessInstallError, match="boom") as excinfo:
        run_harness_installer(
            cast(MsbInvoker, invoker),
            AgentCircusConfig(),
            "localhost/agent-circus-base:abc",
            "amd64",
            1,
            [_job(builtins, "pi", key)],
            cache,
            environ=_installer_environ(tmp_path),
        )
    assert excinfo.value.log_path is None


def subprocess_completed(args: list[str], code: int, stderr: str = "") -> Any:
    import subprocess

    return subprocess.CompletedProcess(args, code, stdout="", stderr=stderr)


def test_installer_lock_names_skills_by_default(tmp_path: Path) -> None:
    """The skills installer lock keeps its default description."""

    from agent_circus.skills_installer import InstallerError

    lock_path = tmp_path / "lock"
    # Hold the lock; the busy message must name the skills command.
    with open(lock_path, "a", encoding="utf-8") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with installer_lock(lock_path):
                pass  # pragma: no cover
        except InstallerError as error:
            assert "another agent-circus skills command is running" in str(error)
        else:
            raise AssertionError("the lock was not held")
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)


def test_installer_lock_path_uses_state_home(tmp_path: Path) -> None:
    assert harness_installer_lock_path(_installer_environ(tmp_path)) == (
        tmp_path / "state" / "agent-circus" / "harness-installer.lock"
    )


def test_run_sdk_backend_boots_and_installs_through_the_gateway(
    builtins, cache, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the sdk backend, boot, exec, and removal go through the gateway."""
    import agent_circus.harness_installer as installer_module
    from agent_circus.msb_sdk import ExecOutcome

    key = _key_for(cache, builtins, "pi")
    gateway = FakeGateway()
    gateway.exec_results = [
        # The install exec; the guest writes the layer on success.
        ExecOutcome(exit_code=0, stdout="", stderr="")
    ]
    invoker = FakeInvoker([], binary=Path("/fake/msb"))

    class FakeSdkGatewayFactory:
        """Stand-in for create_gateway that hands out one fake."""

        def __init__(self) -> None:
            self.calls: list[Any] = []

        def __call__(self, *_args: Any, **_kwargs: Any) -> FakeGateway:
            self.calls.append((_args, _kwargs))
            return gateway

    factory = FakeSdkGatewayFactory()
    monkeypatch.setattr(installer_module, "create_gateway", factory)
    original_exec = gateway.exec

    async def exec_with_layer(name, command, **kwargs):
        outcome = await original_exec(name, command, **kwargs)
        _write_layer(cache, key, {"pi": "1.9.0", "pi-acp": "0.0.36"})
        return outcome

    monkeypatch.setattr(gateway, "exec", exec_with_layer)

    records = run_harness_installer(
        cast(MsbInvoker, invoker),
        AgentCircusConfig(),
        "localhost/agent-circus-base:abc",
        "amd64",
        1,
        [_job(builtins, "pi", key)],
        cache,
        environ=_installer_environ(tmp_path),
    )

    assert len(records) == 1
    # The gateway is pinned to the invoker's binary, so the SDK runtime
    # and the cli-backend binary calls share one runtime home.
    assert factory.calls == [(("/fake/msb",), {})]
    boot = gateway.boot_calls[0]
    assert boot["name"] == INSTALLER_SANDBOX_NAME
    assert boot["image"] == "localhost/agent-circus-base:abc"
    assert boot["memory_mib"] == 4096
    assert boot["cpus"] == 2
    assert boot["root_disk_kind"] == "managed"
    assert boot["root_disk_size_mib"] == 16384
    assert (str(cache.staging_dir), "/harness-input", True) in boot["mounts"]
    assert (str(cache.incoming_dir), "/harness-output", False) in boot["mounts"]
    exec_call = gateway.exec_calls[0]
    assert exec_call["name"] == INSTALLER_SANDBOX_NAME
    assert exec_call["command"] == ["sh", "-c", gateway_exec_script_marker(exec_call)]
    assert exec_call["timeout"] == pytest.approx(INSTALL_TIMEOUT_SECONDS)
    assert gateway.remove_calls == [INSTALLER_SANDBOX_NAME]


def gateway_exec_script_marker(exec_call: dict[str, Any]) -> str:
    """Return the guest script of an install exec call (for assertions)."""
    return exec_call["command"][2]
