"""Tests for the Hermes Agent startup hook."""

from __future__ import annotations

import os
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from agent_circus.harness import BUILTIN_HARNESS_DIR

HERMES_DIR = BUILTIN_HARNESS_DIR / "hermes"
STARTUP_SCRIPT = HERMES_DIR / "startup.sh"
BASE_URL = "http://host:8000/v1"
PUBLIC_URL = "https://box.example.ts.net:8443"


def _settings(
    *,
    model: str = "model-a",
    public_url: str | None = f"{PUBLIC_URL}/",
    password: str = "webapp-password",
    api_key: str | None = None,
) -> dict[str, str]:
    """Build the harness setting environment for one hook run.

    :param model: Value of ``HARNESS_SETTING_MODEL``.
    :param public_url: Optional value of ``HARNESS_SETTING_PUBLIC_URL``.
    :param password: Value of ``HARNESS_SETTING_WEBAPP_PASSWORD``.
    :param api_key: Optional ``HARNESS_SETTING_MODEL_API_KEY``.
    :returns: Environment variable mapping for the hook.
    """
    settings = {
        "HARNESS_SETTING_MODEL_BASE_URL": BASE_URL,
        "HARNESS_SETTING_MODEL": model,
        "HARNESS_SETTING_WEBAPP_PASSWORD": password,
    }
    if public_url is not None:
        settings["HARNESS_SETTING_PUBLIC_URL"] = public_url
    if api_key is not None:
        settings["HARNESS_SETTING_MODEL_API_KEY"] = api_key
    return settings


def _write_stub(path: Path, label: str, log: Path, *, body: str = "") -> None:
    """Write a stub command that logs its arguments and stdin.

    :param path: Executable path of the stub.
    :param label: Name that starts each log record.
    :param log: File that receives the calls.
    :param body: Extra shell lines after the logging block.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    script = f"""#!/bin/sh
{{
    printf 'BEGIN {label}\\n'
    printf 'ARGS'
    for arg in "$@"; do
        printf '\\t%s' "$arg"
    done
    printf '\\nSTDIN\\n'
    cat
    printf '\\nEND\\n'
}} >> {shlex.quote(str(log))}
{body}
"""
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)


@dataclass(frozen=True)
class StubCall:
    """One recorded call to a stub command."""

    command: str
    args: tuple[str, ...]
    stdin: str


class HermesHook:
    """Temporary Hermes prefix with stub commands for startup.sh tests."""

    def __init__(self, tmp_path: Path) -> None:
        self.prefix = tmp_path / "prefix"
        self.home = tmp_path / "home"
        self.log = tmp_path / "stub.log"
        self.bin_dir = tmp_path / "bin"
        hermes = self.prefix / "libexec" / "hermes"
        python = self.prefix / ".venv" / "bin" / "python"
        _write_stub(
            hermes,
            "hermes",
            self.log,
            body=(
                'if [ "$1" = "config" ] && [ "$2" = "set" ] '
                '&& [ -n "${STUB_FAIL_CONFIG_SET:-}" ]; then\n'
                '    echo "stub hermes config set failed" >&2\n'
                "    exit 1\n"
                "fi\n"
            ),
        )
        _write_stub(
            python,
            "python",
            self.log,
            body=(
                'if [ -n "${HARNESS_SETTING_MODEL_API_KEY:-}" ]; then\n'
                "    printf '%s=%s\\n' HERMES_CUSTOM_AGENT_CIRCUS_API_KEY "
                '"$HARNESS_SETTING_MODEL_API_KEY" >> "$HERMES_HOME/.env"\n'
                "fi\n"
            ),
        )
        self.site_packages = (
            self.prefix / ".venv" / "lib" / "python3.14" / "site-packages"
        )
        self.site_packages.mkdir(parents=True)
        (self.site_packages / "package-a").write_text("", encoding="utf-8")
        self.bin_dir.mkdir()
        (self.bin_dir / "hermes").symlink_to(hermes)

    def run(
        self,
        settings: dict[str, str],
        *,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run the startup hook with the stub commands on ``PATH``.

        :param settings: Harness setting environment variables.
        :param extra_env: Extra environment variables for the hook.
        :returns: The completed hook process.
        """
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("HARNESS_", "HERMES_"))
        }
        env["PATH"] = f"{self.bin_dir}{os.pathsep}{env.get('PATH', '')}"
        env["HERMES_HOME"] = str(self.home)
        env.update(settings)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["sh", str(STARTUP_SCRIPT)],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )

    def clear_log(self) -> None:
        """Empty the stub log before the next hook run."""
        self.log.write_text("", encoding="utf-8")

    def calls(self) -> list[StubCall]:
        """Parse the stub log into recorded calls.

        :returns: The recorded calls in log order.
        """
        if not self.log.exists():
            return []
        text = self.log.read_text(encoding="utf-8")
        calls: list[StubCall] = []
        for raw in text.split("BEGIN ")[1:]:
            command, rest = raw.split("\n", 1)
            header, rest = rest.split("\nSTDIN\n", 1)
            assert header.startswith("ARGS")
            args = tuple(header.split("\t")[1:]) if header != "ARGS" else ()
            stdin, _marker, _tail = rest.partition("\nEND\n")
            calls.append(StubCall(command=command, args=args, stdin=stdin))
        return calls

    def hermes_calls(self) -> list[StubCall]:
        """Return the recorded calls to the ``hermes`` stub."""
        return [call for call in self.calls() if call.command == "hermes"]

    def python_calls(self) -> list[StubCall]:
        """Return the recorded calls to the Python stub."""
        return [call for call in self.calls() if call.command == "python"]

    def config_sets(self) -> list[tuple[str, str]]:
        """Return ``(key, value)`` pairs of ``hermes config set`` calls."""
        return [
            (call.args[2], call.args[3])
            for call in self.hermes_calls()
            if call.args[:2] == ("config", "set")
        ]

    def password_calls(self) -> list[StubCall]:
        """Return the recorded ``hermes webapp password`` calls."""
        return [
            call
            for call in self.hermes_calls()
            if call.args[:2] == ("webapp", "password")
        ]


def _write_installs_copy(hook: HermesHook) -> Path:
    """Write a file in the installed environment copy below the home.

    :param hook: Temporary Hermes prefix and home.
    :returns: Path of the marker file inside ``installs/``.
    """
    marker = hook.home / "installs" / "copy" / "marker"
    marker.parent.mkdir(parents=True)
    marker.write_text("old copy\n", encoding="utf-8")
    return marker


@pytest.fixture
def hook(tmp_path: Path) -> HermesHook:
    return HermesHook(tmp_path)


def test_startup_first_run_writes_model_and_webapp_settings(
    hook: HermesHook,
) -> None:
    password = "first-password"

    result = hook.run(_settings(password=password))

    assert result.returncode == 0, result.stderr
    config = hook.config_sets()
    assert ("model.provider", "custom") in config
    assert ("model.base_url", BASE_URL) in config
    assert ("model.default", "model-a") in config
    assert ("webapp.public_url", PUBLIC_URL) in config
    assert not any(key == "model.key_env" for key, _ in config)
    password_calls = hook.password_calls()
    assert len(password_calls) == 1
    assert password_calls[0].args == (
        "webapp",
        "password",
        "--username",
        "admin",
        "--password-stdin",
    )
    assert password_calls[0].stdin == password + "\n"


def test_startup_second_run_rewrites_only_webapp_settings(hook: HermesHook) -> None:
    settings = _settings()
    first = hook.run(settings)
    assert first.returncode == 0, first.stderr

    hook.clear_log()
    second = hook.run(settings)

    assert second.returncode == 0, second.stderr
    config = hook.config_sets()
    assert not any(key.startswith("model.") for key, _ in config)
    assert ("webapp.public_url", PUBLIC_URL) in config
    assert len(hook.password_calls()) == 1


def test_startup_changed_model_writes_model_settings_again(hook: HermesHook) -> None:
    first = hook.run(_settings(model="model-a"))
    assert first.returncode == 0, first.stderr

    hook.clear_log()
    second = hook.run(_settings(model="model-b"))

    assert second.returncode == 0, second.stderr
    config = hook.config_sets()
    assert ("model.provider", "custom") in config
    assert ("model.base_url", BASE_URL) in config
    assert ("model.default", "model-b") in config


def test_startup_public_url_wins_over_daemon_url(hook: HermesHook) -> None:
    result = hook.run(
        _settings(),
        extra_env={"HARNESS_DAEMON_URL_HERMES": "http://daemon.example:9120/"},
    )

    assert result.returncode == 0, result.stderr
    config = hook.config_sets()
    assert ("webapp.public_url", PUBLIC_URL) in config
    assert ("webapp.public_url", "http://daemon.example:9120") not in config


def test_startup_daemon_url_used_without_public_url_setting(
    hook: HermesHook,
) -> None:
    result = hook.run(
        _settings(public_url=None),
        extra_env={"HARNESS_DAEMON_URL_HERMES": "http://daemon.example:9120/"},
    )

    assert result.returncode == 0, result.stderr
    config = hook.config_sets()
    assert ("webapp.public_url", "http://daemon.example:9120") in config


def test_startup_without_public_url_writes_no_webapp_public_url(
    hook: HermesHook,
) -> None:
    result = hook.run(_settings(public_url=None))

    assert result.returncode == 0, result.stderr
    config = hook.config_sets()
    assert not any(key == "webapp.public_url" for key, _ in config)


def test_startup_api_key_sets_key_env_and_survives_missing_host_variable(
    hook: HermesHook,
) -> None:
    api_key = "secret-api-key"
    first = hook.run(_settings(api_key=api_key))

    assert first.returncode == 0, first.stderr
    python_calls = hook.python_calls()
    assert len(python_calls) == 1
    assert python_calls[0].args[0] == "-c"
    assert python_calls[0].args[-1] == "HERMES_CUSTOM_AGENT_CIRCUS_API_KEY"
    assert (hook.home / ".env").read_text(encoding="utf-8") == (
        f"HERMES_CUSTOM_AGENT_CIRCUS_API_KEY={api_key}\n"
    )
    assert ("model.key_env", "HERMES_CUSTOM_AGENT_CIRCUS_API_KEY") in (
        hook.config_sets()
    )

    hook.clear_log()
    second = hook.run(_settings())

    assert second.returncode == 0, second.stderr
    assert hook.python_calls() == []
    assert not any(key.startswith("model.") for key, _ in hook.config_sets())


def test_startup_failed_config_set_stops_and_next_run_rewrites_model(
    hook: HermesHook,
) -> None:
    settings = _settings()

    failed = hook.run(settings, extra_env={"STUB_FAIL_CONFIG_SET": "1"})

    assert failed.returncode != 0
    assert "stub hermes config set failed" in failed.stderr
    assert not hook.password_calls()

    hook.clear_log()
    retry = hook.run(settings)

    assert retry.returncode == 0, retry.stderr
    config = hook.config_sets()
    assert ("model.provider", "custom") in config
    assert ("model.base_url", BASE_URL) in config
    assert ("model.default", "model-a") in config


def test_startup_keeps_secrets_out_of_arguments_and_output(hook: HermesHook) -> None:
    password = "$HOME 'single' \"double\" space"
    api_key = "key-$HOME 'single' \"double\" space"

    result = hook.run(_settings(password=password, api_key=api_key))

    assert result.returncode == 0, result.stderr
    output = result.stdout + result.stderr
    assert password not in output
    assert api_key not in output
    calls = hook.hermes_calls() + hook.python_calls()
    assert all(password not in arg for call in calls for arg in call.args)
    assert all(api_key not in arg for call in calls for arg in call.args)
    password_call = hook.password_calls()[0]
    assert password_call.stdin == password + "\n"
    assert f"HERMES_CUSTOM_AGENT_CIRCUS_API_KEY={api_key}" in (
        hook.home / ".env"
    ).read_text(encoding="utf-8")


def test_hermes_scripts_have_install_script_mode() -> None:
    expected = (BUILTIN_HARNESS_DIR / "pi" / "install.sh").stat().st_mode
    assert (HERMES_DIR / "install.sh").stat().st_mode == expected
    assert STARTUP_SCRIPT.stat().st_mode == expected


def test_startup_first_run_removes_old_installs_copy(hook: HermesHook) -> None:
    marker = _write_installs_copy(hook)

    result = hook.run(_settings())

    assert result.returncode == 0, result.stderr
    assert not marker.exists()
    assert not (hook.home / "installs").exists()


def test_startup_same_packages_keeps_installs_copy(hook: HermesHook) -> None:
    first = hook.run(_settings())
    assert first.returncode == 0, first.stderr
    marker = _write_installs_copy(hook)

    hook.clear_log()
    second = hook.run(_settings())

    assert second.returncode == 0, second.stderr
    assert marker.exists()


def test_startup_new_package_removes_installs_copy(hook: HermesHook) -> None:
    first = hook.run(_settings())
    assert first.returncode == 0, first.stderr
    marker = _write_installs_copy(hook)
    (hook.site_packages / "package-b").write_text("", encoding="utf-8")

    hook.clear_log()
    second = hook.run(_settings())

    assert second.returncode == 0, second.stderr
    assert not marker.exists()


def test_startup_installs_cleanup_keeps_other_home_files(hook: HermesHook) -> None:
    hook.home.mkdir(parents=True)
    config = hook.home / "config.yaml"
    env_file = hook.home / ".env"
    config.write_text("model: old\n", encoding="utf-8")
    env_file.write_text("KEY=value\n", encoding="utf-8")
    marker = _write_installs_copy(hook)

    result = hook.run(_settings())

    assert result.returncode == 0, result.stderr
    assert not marker.exists()
    assert config.read_text(encoding="utf-8") == "model: old\n"
    assert env_file.read_text(encoding="utf-8") == "KEY=value\n"
