"""Helpers to write harness definition folders in tests."""

from __future__ import annotations

import contextlib
import logging
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from agent_circus.config import HarnessesConfig
from agent_circus.exceptions import MsbCommandError
from agent_circus.harness import HARNESS_FILE_NAME, SelectedHarnesses, select_harnesses

MINIMAL_HARNESS_TOML = """\
name = "{name}"
description = "Test harness"
image_api = "1"

[install]
file = "install.sh"
"""


@contextlib.contextmanager
def capture_cli_warnings():
    """Capture warning records from the CLI logger.

    Attaches a handler directly to the CLI logger because the command
    setup replaces root handlers.

    :yields: List that collects the emitted warning messages.
    """
    cli_logger = logging.getLogger("agent_circus.cli")
    messages: list[str] = []

    class CaptureHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            messages.append(record.getMessage())

    handler = CaptureHandler(level=logging.WARNING)
    cli_logger.addHandler(handler)
    try:
        yield messages
    finally:
        cli_logger.removeHandler(handler)


def write_definition(
    root: Path,
    name: str,
    toml_text: str | None = None,
    *,
    files: Mapping[str, str] | None = None,
) -> Path:
    """Write one harness definition folder below ``root``.

    The folder gets a ``harness.toml`` (``MINIMAL_HARNESS_TOML`` with the
    name, or ``toml_text``), an ``install.sh``, and every extra file of
    ``files``.

    :param root: Folder that receives the definition folder.
    :param name: Harness name and folder name.
    :param toml_text: Content of ``harness.toml``, or ``None`` for the
        minimal definition.
    :param files: Extra file name -> content pairs.
    :returns: The definition folder.
    """
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    text = (
        toml_text if toml_text is not None else MINIMAL_HARNESS_TOML.format(name=name)
    )
    (folder / HARNESS_FILE_NAME).write_text(text)
    (folder / "install.sh").write_text("#!/bin/sh\n")
    for file_name, content in (files or {}).items():
        (folder / file_name).write_text(content)
    return folder


def builtin_selection(tmp_path: Path) -> SelectedHarnesses:
    """Select the five built-in harnesses with the default config.

    :param tmp_path: Test folder that stands in for the host; the
        project workspace and the user config folder live below it, so
        no project or user definition can shadow a built-in one.
    :returns: The selection of the built-in definitions.
    """
    return select_harnesses(
        HarnessesConfig(),
        tmp_path / "workspace",
        {"XDG_CONFIG_HOME": str(tmp_path / "xdg")},
    )


class FakeInvoker:
    """Invoker double for ``msb`` commands: records argv and replays
    answers from a list.

    :ivar binary: Path the CLI expects on the invoker.
    :ivar responses: One entry per expected ``run`` call: either a
        ``subprocess.CompletedProcess`` to return, or an exception
        instance to raise. A callable receives the args list and returns
        the result.
    """

    def __init__(
        self,
        responses: Sequence[
            subprocess.CompletedProcess[str] | Exception | Callable[[list[str]], Any]
        ],
        *,
        binary: Path | None = None,
    ) -> None:
        self.binary = binary or Path("/fake/msb")
        self.responses = list(responses)
        self.calls: list[list[str]] = []

    def run(
        self,
        args: list[str],
        *,
        check: bool = True,
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        """Record the call and return the next scripted response."""
        self.calls.append(args)
        if not self.responses:
            # "[]" is a valid empty sandbox list, the answer several
            # callers parse from the default response.
            return subprocess.CompletedProcess(args, 0, stdout="[]", stderr="")
        response = self.responses.pop(0)
        if callable(response) and not isinstance(response, Exception):
            response = response(args)
        if isinstance(response, Exception):
            raise response
        result = cast("subprocess.CompletedProcess[str]", response)
        # Like the real invoker: a failing command with check=True raises.
        if check and result.returncode != 0:
            raise MsbCommandError(
                result.stderr or f"msb {' '.join(args[:2])} failed",
                returncode=result.returncode,
                stderr=result.stderr,
            )
        return result
