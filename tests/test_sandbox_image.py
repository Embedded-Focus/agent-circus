"""Tests for the image field of ``msb list`` sandbox entries."""

from agent_circus.sandbox import SandboxInfo, sandbox_image


def test_sandbox_image_returns_none_for_missing_or_empty_field():
    assert sandbox_image(SandboxInfo(name="agents-demo")) is None
    assert sandbox_image(SandboxInfo(name="agents-demo", raw={"image": ""})) is None
    assert sandbox_image(SandboxInfo(name="agents-demo", raw={"image": 3})) is None
    assert (
        sandbox_image(
            SandboxInfo(name="agents-demo", raw={"image": "docker.io/library/x:1"})
        )
        == "docker.io/library/x:1"
    )
