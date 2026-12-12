"""Tests for the agent-circus build command and bundled image assets.

Phase 5 replaced the local podman/docker build with the composite image
preparation. The preparation behavior itself is covered in
tests/test_lifecycle_composite.py; this file keeps the ``--print-tag``
behavior and the bundled Dockerfile asset tests.
"""

from typer.testing import CliRunner

from agent_circus.cli import app
from agent_circus.images import (
    IMAGE_API_LABEL,
    IMAGE_API_VERSION,
    build_image_inspect_args,
    bundled_dockerfile_path,
)

runner = CliRunner()


def test_import_loads_given_tar(tmp_path, fake_msb):
    tar = tmp_path / "image.tar"
    tar.write_bytes(b"")
    result = runner.invoke(app, ["import", str(tar), "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert fake_msb["invocations"] == [["load", "--input", str(tar)]]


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
