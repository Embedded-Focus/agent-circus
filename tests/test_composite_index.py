"""Tests for the composite index file."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from agent_circus.composite_index import (
    CompositeEntry,
    default_composite_index_path,
    forget_composites,
    load_composite_index,
    record_composite,
)

DIGEST = "sha256:" + "a" * 64
KEY = "k" * 64


def _entry(
    tag: str = "localhost/agent-circus:aaaaaaaaaaaa",
    base: str = DIGEST,
    layers: dict[str, str] | None = None,
    recorded_at: str = "2026-12-12T00:00:00Z",
) -> CompositeEntry:
    """Return one valid composite entry for the tests."""
    return CompositeEntry(
        tag=tag,
        base_manifest_digest=base,
        layers=layers if layers is not None else {"pi": KEY},
        recorded_at=recorded_at,
    )


def test_record_and_load_composite_round_trip(tmp_path: Path) -> None:
    path = default_composite_index_path({"XDG_STATE_HOME": str(tmp_path)})
    entry = _entry()
    record_composite(path, entry)
    assert load_composite_index(path) == {entry.tag: entry}


def test_record_composite_replaces_entry_with_same_tag(tmp_path: Path) -> None:
    path = default_composite_index_path({"XDG_STATE_HOME": str(tmp_path)})
    record_composite(path, _entry(recorded_at="2026-12-12T00:00:00Z"))
    replacement = _entry(base="sha256:" + "b" * 64, recorded_at="2026-12-12T01:00:00Z")
    record_composite(path, replacement)
    index = load_composite_index(path)
    assert index == {replacement.tag: replacement}
    assert index[replacement.tag].base_manifest_digest == "sha256:" + "b" * 64


@pytest.mark.parametrize(
    "content",
    [
        "absent",
        "not json",
        json.dumps({"version": 2, "composites": {}}),
        json.dumps([1, 2]),
    ],
)
def test_load_composite_index_returns_empty_for_broken_file(
    tmp_path: Path, content: str
) -> None:
    path = default_composite_index_path({"XDG_STATE_HOME": str(tmp_path)})
    if content != "absent":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    assert load_composite_index(path) == {}


def test_load_composite_index_skips_broken_entry_and_keeps_others(
    tmp_path: Path,
) -> None:
    path = default_composite_index_path({"XDG_STATE_HOME": str(tmp_path)})
    good = _entry()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "composites": {
                    good.tag: {
                        "base": good.base_manifest_digest,
                        "layers": good.layers,
                        "recorded_at": good.recorded_at,
                    },
                    "localhost/agent-circus:bbbbbbbbbbbb": {
                        "base": 42,
                        "layers": {},
                        "recorded_at": "2026-12-12T00:00:00Z",
                    },
                },
            }
        )
    )
    index = load_composite_index(path)
    assert list(index) == [good.tag]
    assert index[good.tag] == good


def test_record_composite_logs_warning_when_folder_is_not_writable(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = default_composite_index_path({"XDG_STATE_HOME": str(tmp_path)})
    # A folder at the file path makes os.replace fail with an OSError,
    # even for root.
    path.mkdir(parents=True)
    with caplog.at_level(logging.WARNING, logger="agent_circus.composite_index"):
        record_composite(path, _entry())
    assert any("composite index" in record.message for record in caplog.records)


def test_forget_composites_removes_only_named_tags(tmp_path: Path) -> None:
    path = default_composite_index_path({"XDG_STATE_HOME": str(tmp_path)})
    first = _entry(tag="localhost/agent-circus:aaaaaaaaaaaa")
    second = _entry(tag="localhost/agent-circus:bbbbbbbbbbbb")
    record_composite(path, first)
    record_composite(path, second)
    forget_composites(path, [first.tag, "localhost/agent-circus:cccccccccccc"])
    assert load_composite_index(path) == {second.tag: second}


def test_forget_composites_writes_nothing_without_a_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agent_circus.composite_index as index_module

    path = default_composite_index_path({"XDG_STATE_HOME": str(tmp_path)})
    record_composite(path, _entry())
    before = path.read_text()
    writes: list[Path] = []
    monkeypatch.setattr(index_module, "_write_index", writes.append)
    forget_composites(path, ["localhost/agent-circus:cccccccccccc"])
    assert writes == []
    assert path.read_text() == before


def test_default_composite_index_path_ignores_relative_xdg_state_home() -> None:
    environ = {"XDG_STATE_HOME": "relative/state", "HOME": "/home/u"}
    assert default_composite_index_path(environ) == Path(
        "/home/u/.local/state/agent-circus/composites.json"
    )


def test_default_composite_index_path_uses_absolute_xdg_state_home() -> None:
    environ = {"XDG_STATE_HOME": "/xdg/state", "HOME": "/home/u"}
    assert default_composite_index_path(environ) == Path(
        "/xdg/state/agent-circus/composites.json"
    )
