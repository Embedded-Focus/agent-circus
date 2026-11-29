"""Tests for the /dev/kvm access check."""

import os

from agent_circus.msb import kvm_access_problem


def test_kvm_access_problem_passes_when_device_is_accessible(tmp_path):
    device = tmp_path / "kvm"
    device.touch()
    os.chmod(device, 0o600)
    assert kvm_access_problem(device, platform="linux") is None


def test_kvm_access_problem_reports_missing_device(tmp_path):
    text = kvm_access_problem(tmp_path / "kvm", platform="linux")
    assert text is not None
    assert "does not exist" in text
    assert "kvm kernel module" in text


def test_kvm_access_problem_reports_missing_permission(tmp_path, monkeypatch):
    device = tmp_path / "kvm"
    device.touch()
    monkeypatch.setattr("agent_circus.msb.os.access", lambda *args, **kwargs: False)
    text = kvm_access_problem(device, platform="linux")
    assert text is not None
    assert "no read and write access" in text
    assert "usermod -aG kvm" in text


def test_kvm_access_problem_skips_non_linux_hosts(tmp_path):
    assert kvm_access_problem(tmp_path / "missing", platform="darwin") is None
