"""Tests for the agent-circus build and import commands."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest
from typer.testing import CliRunner

import agent_circus.cli as cli_module
from agent_circus.cli import app
from agent_circus.config import LEGACY_IMAGE_TAG
from agent_circus.exceptions import BuildEngineError
from agent_circus.images import (
    IMAGE_API_LABEL,
    IMAGE_API_VERSION,
    build_image_inspect_args,
    bundled_dockerfile_path,
    derive_image_tag,
)

runner = CliRunner()


class FakeInvoker:
    """Records msb invocations; configurable cache probe and load failure."""

    behavior: ClassVar[dict] = {}

    def __init__(self, binary: Path) -> None:
        self.binary = binary

    def run(self, args, **kwargs):
        self.behavior.setdefault("calls", []).append(args)
        if args[:2] == ["image", "inspect"]:
            return SimpleNamespace(
                returncode=self.behavior.get("inspect_rc", 1),
                stdout="",
                stderr="",
            )
        if args[:2] == ["image", "list"]:
            return SimpleNamespace(
                returncode=0,
                stdout=self.behavior.get("image_list", "[]"),
                stderr="",
            )
        if args[:2] == ["image", "remove"]:
            return SimpleNamespace(
                returncode=self.behavior.get("remove_rc", 0),
                stdout="",
                stderr=self.behavior.get("remove_stderr", ""),
            )
        if args[0] == "load":
            if self.behavior.get("load_fail"):
                from agent_circus.exceptions import MsbCommandError

                raise MsbCommandError("msb load failed", returncode=1)
            self.behavior["loaded"] = args
        return SimpleNamespace(returncode=0, stdout="[]", stderr="")


@pytest.fixture
def fake_msb(monkeypatch):
    """Patch the CLI invoker and record host (podman) subprocess calls."""
    FakeInvoker.behavior = {}
    host_calls: list[list[str]] = []

    def fake_host_run(args, **kwargs):
        host_calls.append(list(args))
        if "--output" in args:  # model podman save writing the tar
            Path(args[args.index("--output") + 1]).touch()
            return SimpleNamespace(returncode=FakeInvoker.behavior.get("save_rc", 0))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path("/fake"))
    monkeypatch.setattr(cli_module, "check_version", lambda binary: "0.7.12")
    monkeypatch.setattr(cli_module, "MsbInvoker", FakeInvoker)
    monkeypatch.setattr(cli_module.subprocess, "run", fake_host_run)
    FakeInvoker.behavior["host_calls"] = host_calls
    return FakeInvoker.behavior


def test_build_skips_when_image_is_cached(tmp_path, fake_msb):
    fake_msb["inspect_rc"] = 0
    result = runner.invoke(app, ["build", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "already in the msb cache" in result.output
    expected_tag = derive_image_tag(bundled_dockerfile_path())
    assert fake_msb["calls"] == [["image", "inspect", expected_tag]]
    assert fake_msb["host_calls"] == []


def test_build_uses_bundled_dockerfile_and_workspace_context(tmp_path, fake_msb):
    result = runner.invoke(app, ["build", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    build_call = fake_msb["host_calls"][0]
    assert build_call[0] == "podman"
    assert build_call[1] == "build"
    assert build_call[build_call.index("--file") + 1] == str(bundled_dockerfile_path())
    assert build_call[build_call.index("--target") + 1] == "agents"
    assert build_call[build_call.index("--tag") + 1] == derive_image_tag(
        bundled_dockerfile_path()
    )
    assert build_call[-1] == str(tmp_path)
    # build -> save -> load order
    assert fake_msb["host_calls"][1][0] == "podman"
    assert fake_msb["host_calls"][1][1] == "save"
    # The image-list cleanup call after the import may follow; find load.
    load_calls = [c for c in fake_msb["calls"] if c[:2] == ["load", "--input"]]
    assert len(load_calls) == 1


def test_build_removes_temp_tar_on_success(tmp_path, fake_msb):
    result = runner.invoke(app, ["build", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "archive removed" in result.output
    save_call = fake_msb["host_calls"][1]
    tar_path = Path(save_call[save_call.index("--output") + 1])
    assert not tar_path.exists()


def test_build_keeps_tar_when_load_fails(tmp_path, fake_msb):
    fake_msb["load_fail"] = True
    result = runner.invoke(app, ["build", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "Image archive kept at" in result.output
    save_call = fake_msb["host_calls"][1]
    tar_path = Path(save_call[save_call.index("--output") + 1])
    assert tar_path.exists()


def test_build_writes_temp_tar_to_tar_dir_option(tmp_path, fake_msb):
    tar_dir = tmp_path / "tars"
    result = runner.invoke(
        app,
        ["build", "--workspace", str(tmp_path), "--tar-dir", str(tar_dir)],
    )
    assert result.exit_code == 0
    save_call = fake_msb["host_calls"][1]
    tar_path = Path(save_call[save_call.index("--output") + 1])
    assert tar_path.parent == tar_dir


def test_build_resolves_engine_when_not_given(tmp_path, fake_msb, monkeypatch):
    requested: list[str | None] = []

    def fake_resolve(requested_engine, **kwargs):
        requested.append(requested_engine)
        return "docker", True

    monkeypatch.setattr(cli_module, "resolve_build_engine", fake_resolve)
    result = runner.invoke(app, ["build", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert requested == [None]
    assert fake_msb["host_calls"][0][0] == "docker"


def test_build_passes_explicit_engine_to_resolver(tmp_path, fake_msb, monkeypatch):
    requested: list[str | None] = []

    def fake_resolve(requested_engine, **kwargs):
        requested.append(requested_engine)
        return requested_engine or "podman", requested_engine is None

    monkeypatch.setattr(cli_module, "resolve_build_engine", fake_resolve)
    result = runner.invoke(
        app, ["build", "--workspace", str(tmp_path), "--engine", "docker"]
    )
    assert result.exit_code == 0
    assert requested == ["docker"]


def test_build_does_not_resolve_engine_for_cached_image(
    tmp_path, fake_msb, monkeypatch
):
    fake_msb["inspect_rc"] = 0
    calls: list[str | None] = []
    monkeypatch.setattr(
        cli_module,
        "resolve_build_engine",
        lambda requested, **kwargs: calls.append(requested) or ("podman", True),
    )
    result = runner.invoke(app, ["build", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert calls == []


def test_build_reports_engine_error(tmp_path, fake_msb, monkeypatch):
    def failing_resolve(requested, **kwargs):
        raise BuildEngineError("No container engine found to build the sandbox image.")

    monkeypatch.setattr(cli_module, "resolve_build_engine", failing_resolve)
    result = runner.invoke(app, ["build", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "Error: No container engine found" in result.output


def test_build_writes_temp_tar_to_cache_dir_by_default(tmp_path, fake_msb, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("TMPDIR", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    result = runner.invoke(app, ["build", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    save_call = fake_msb["host_calls"][1]
    tar_path = Path(save_call[save_call.index("--output") + 1])
    assert tar_path.parent == home / ".cache" / "agent-circus"


def test_build_removes_temp_tar_when_save_fails(tmp_path, fake_msb):
    fake_msb["save_rc"] = 125
    result = runner.invoke(app, ["build", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    save_call = fake_msb["host_calls"][1]
    tar_path = Path(save_call[save_call.index("--output") + 1])
    assert not tar_path.exists()


def test_build_keep_tar_writes_to_requested_path(tmp_path, fake_msb):
    tar_path = tmp_path / "out" / "image.tar"
    result = runner.invoke(
        app, ["build", "--workspace", str(tmp_path), "--keep-tar", str(tar_path)]
    )
    assert result.exit_code == 0
    assert f"archive kept at {tar_path}" in result.output
    assert tar_path.exists()
    save_call = fake_msb["host_calls"][1]
    assert save_call[save_call.index("--output") + 1] == str(tar_path)


def test_build_removes_outdated_images_after_import(tmp_path, fake_msb):
    current = derive_image_tag(bundled_dockerfile_path())
    fake_msb["image_list"] = json.dumps(
        [
            {"reference": LEGACY_IMAGE_TAG},
            {"reference": current},
            {"reference": "docker.io/library/node:26"},
        ]
    )
    result = runner.invoke(app, ["build", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    removes = [c for c in fake_msb["calls"] if c[:2] == ["image", "remove"]]
    assert removes == [["image", "remove", LEGACY_IMAGE_TAG]]
    assert f"Removed old image {LEGACY_IMAGE_TAG}." in result.output


def test_build_keeps_image_that_a_sandbox_uses(tmp_path, fake_msb):
    fake_msb["image_list"] = json.dumps([{"reference": LEGACY_IMAGE_TAG}])
    fake_msb["remove_rc"] = 1
    fake_msb["remove_stderr"] = (
        "error: image in use by sandbox(es): sandbox or snapshot dependency"
    )
    result = runner.invoke(app, ["build", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert (
        f"Kept old image {LEGACY_IMAGE_TAG}: a sandbox still uses it." in result.output
    )


def test_build_with_explicit_tag_removes_no_images(tmp_path, fake_msb):
    fake_msb["image_list"] = json.dumps([{"reference": LEGACY_IMAGE_TAG}])
    result = runner.invoke(
        app, ["build", "--workspace", str(tmp_path), "--tag", "custom:1"]
    )
    assert result.exit_code == 0
    assert not [c for c in fake_msb["calls"] if c[:2] == ["image", "remove"]]
    assert not [c for c in fake_msb["calls"] if c[:2] == ["image", "list"]]


def test_build_skipped_for_cached_image_removes_no_images(tmp_path, fake_msb):
    fake_msb["inspect_rc"] = 0
    fake_msb["image_list"] = json.dumps([{"reference": LEGACY_IMAGE_TAG}])
    result = runner.invoke(app, ["build", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert not [c for c in fake_msb["calls"] if c[:2] == ["image", "remove"]]


def test_build_force_skips_cache_probe(tmp_path, fake_msb):
    fake_msb["inspect_rc"] = 0  # would be skippable, but --force ignores it
    result = runner.invoke(app, ["build", "--workspace", str(tmp_path), "--force"])
    assert result.exit_code == 0
    assert fake_msb["calls"] == [
        call for call in fake_msb["calls"] if call[:2] != ["image", "inspect"]
    ]
    load_calls = [c for c in fake_msb["calls"] if c[:2] == ["load", "--input"]]
    assert len(load_calls) == 1


def test_build_engine_option_switches_host_commands(tmp_path, fake_msb):
    result = runner.invoke(
        app, ["build", "--workspace", str(tmp_path), "--engine", "docker"]
    )
    assert result.exit_code == 0
    assert fake_msb["host_calls"][0][0] == "docker"
    assert fake_msb["host_calls"][1][0] == "docker"


def test_build_print_tag_prints_only_the_derived_tag(tmp_path, fake_msb):
    result = runner.invoke(app, ["build", "--workspace", str(tmp_path), "--print-tag"])
    assert result.exit_code == 0
    assert result.output == derive_image_tag(bundled_dockerfile_path()) + "\n"


def test_build_print_tag_respects_tag_and_dockerfile_flags(tmp_path, fake_msb):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_bytes(b"FROM custom\n")
    result = runner.invoke(
        app,
        [
            "build",
            "--workspace",
            str(tmp_path),
            "--print-tag",
            "--tag",
            "custom:1",
            "--dockerfile",
            str(dockerfile),
        ],
    )
    assert result.exit_code == 0
    assert result.output == "custom:1\n"

    result = runner.invoke(
        app,
        [
            "build",
            "--workspace",
            str(tmp_path),
            "--print-tag",
            "--dockerfile",
            str(dockerfile),
        ],
    )
    assert result.exit_code == 0
    assert result.output == derive_image_tag(dockerfile) + "\n"


def test_build_print_tag_runs_no_msb_or_host_command(tmp_path, fake_msb):
    result = runner.invoke(app, ["build", "--workspace", str(tmp_path), "--print-tag"])
    assert result.exit_code == 0
    assert fake_msb.get("calls", []) == []
    assert fake_msb["host_calls"] == []


def test_import_loads_given_tar(tmp_path, fake_msb):
    tar = tmp_path / "image.tar"
    tar.write_bytes(b"")
    result = runner.invoke(app, ["import", str(tar), "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert fake_msb["calls"] == [["load", "--input", str(tar)]]


def test_bundled_dockerfile_template_exists():
    path = bundled_dockerfile_path()
    assert path.is_file()
    content = path.read_text()
    assert "FROM docker.io/library/node:26-slim@" in content
    assert "FROM base AS agents" in content
    assert 'ENTRYPOINT ["/init"]' in content
    assert "CMD []" in content
    assert "docker-entrypoint.sh" not in content


def test_build_image_inspect_args():
    assert build_image_inspect_args("img:1") == ["image", "inspect", "img:1"]


def test_bundled_dockerfile_points_tls_clients_at_system_bundle():
    """Node and Python requests keep their own CA lists; point them at the
    system bundle so CAs that msb adds to the guest are trusted."""
    content = bundled_dockerfile_path().read_text()
    assert "NODE_EXTRA_CA_CERTS=/etc/ssl/certs/ca-certificates.crt" in content
    assert "REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt" in content
    assert "SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt" in content


def test_dockerfile_installs_ssh_bridge_packages():
    """Guard against the image, constants, and entrypoint drifting apart."""
    content = bundled_dockerfile_path().read_text()
    assert "openssh-client" in content
    assert "socat" in content
    assert "CIRCUS_SSH_AGENT_VSOCK_PORT" in content
    assert "VSOCK-CONNECT:2:" in content


def test_dockerfile_installs_search_tools_for_pi():
    """Pi otherwise downloads fd and ripgrep on each sandbox's first start."""
    content = bundled_dockerfile_path().read_text()
    assert "fd-find" in content
    assert "ripgrep" in content
    assert "ln -s /usr/bin/fdfind /usr/local/bin/fd" in content


def test_dockerfile_labels_base_stage_with_image_api():
    """The base stage carries the contract label, so every stage inherits it."""
    content = bundled_dockerfile_path().read_text()
    label_line = f'LABEL {IMAGE_API_LABEL}="{IMAGE_API_VERSION}"'
    assert label_line in content
    assert content.index(label_line) < content.index("FROM base AS agents")


def test_dockerfile_defines_s6_services():
    """The three services are wired into the s6 user bundle correctly."""
    content = bundled_dockerfile_path().read_text()
    for service in ("circus-ca-import", "circus-ssh-agent-bridge", "circus-dockerd"):
        assert service in content
    assert "user-bundles.d/user/contents.d" in content
    assert "circus-dockerd/dependencies.d/circus-ca-import" in content
    assert (
        'exec dockerd --shutdown-timeout "${CIRCUS_DOCKERD_SHUTDOWN_TIMEOUT:-20}"'
        in content
    )
    assert "/tmp/dockerd.log" in content
    assert "/tmp/ssh-agent-bridge.log" in content


def test_dockerfile_pins_s6_overlay():
    """The s6-overlay tarballs are pinned by version and sha256."""
    content = bundled_dockerfile_path().read_text()
    assert "v3.2.3.2" in content
    assert "5379750ed30a84bbd2e2dd74847ba6b5bd29cd0b2e3ea2ec58049b57eb2eda12" in content
    assert "e6befcc96a437a3831386ecfc51808c5d3e939dc5fe3c02ae9284599e8aa2408" in content
    assert "b17f17a82e7a515c682a91edaf2ffdabb73f891981b6c1fd712115693a2f8b4c" in content


def test_dockerfile_dockerd_default_matches_config():
    """The dockerd service default equals DEFAULT_DOCKER_STOP_TIMEOUT."""
    from agent_circus.config import (
        DEFAULT_DOCKER_STOP_TIMEOUT,
        DOCKERD_SHUTDOWN_TIMEOUT_ENV_VAR,
    )

    content = bundled_dockerfile_path().read_text()
    assert (
        f"${{{DOCKERD_SHUTDOWN_TIMEOUT_ENV_VAR}:-{DEFAULT_DOCKER_STOP_TIMEOUT}}}"
        in content
    )


def test_dockerfile_service_scripts_have_no_single_quotes():
    """Script lines are single-quoted printf arguments; an inner single
    quote would break the RUN command, so none may appear."""
    content = bundled_dockerfile_path().read_text()
    for line in (
        "'exec >>/tmp/dockerd.log 2>&1'",
        "'exec >>/tmp/ssh-agent-bridge.log 2>&1'",
        "'    exec sleep infinity'",
    ):
        assert content.count(line) >= 1
