"""Tests for agent_circus.utils.image_tar_dir."""

from pathlib import Path

from agent_circus.utils import image_tar_dir


def test_image_tar_dir_prefers_configured_path():
    assert image_tar_dir(Path("/srv/tars")) == Path("/srv/tars")


def test_image_tar_dir_uses_tmpdir():
    environ = {"TMPDIR": "/var/tmp", "XDG_CACHE_HOME": "/xdg/cache", "HOME": "/h"}
    assert image_tar_dir(None, environ) == Path("/var/tmp")


def test_image_tar_dir_uses_absolute_xdg_cache_home():
    environ = {"XDG_CACHE_HOME": "/xdg/cache", "HOME": "/h"}
    assert image_tar_dir(None, environ) == Path("/xdg/cache/agent-circus")


def test_image_tar_dir_ignores_relative_xdg_cache_home():
    environ = {"XDG_CACHE_HOME": "relative/cache", "HOME": "/h"}
    assert image_tar_dir(None, environ) == Path("/h/.cache/agent-circus")


def test_image_tar_dir_defaults_to_home_cache():
    assert image_tar_dir(None, {"HOME": "/h"}) == Path("/h/.cache/agent-circus")
