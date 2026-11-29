"""Utility functions for agent-circus."""

import logging
import os
import sys
from collections.abc import Mapping
from pathlib import Path

# Name of the agent-circus directory inside the XDG cache home.
_CACHE_APP_DIR = "agent-circus"


def setup_logging(
    level: str = "INFO",
    log_file: Path | None = None,
    to_stderr: bool = True,
) -> None:
    """Configure logging for the application.

    :param level: Log level name (DEBUG, INFO, WARNING, ERROR, CRITICAL).
    :param log_file: Optional path to a log file. When set, logs are written
        to the file (and to stderr unless *to_stderr* is False).
    :param to_stderr: Also write logs to stderr. ACP mode must set this to
        False: the ACP backend (acp.el) treats every non-empty stderr
        chunk as an API error and shows an error dialog for it, so in ACP
        mode logs may only go to the log file.
    :returns: None
    :rtype: None
    :raises ValueError: If *to_stderr* is False and *log_file* is None;
        without a file the logs would be lost (or leak through the
        last-resort handler to stderr, exactly what ACP mode forbids).
    """
    handlers: list[logging.Handler] = []
    if to_stderr:
        handlers.append(logging.StreamHandler(sys.stderr))
    if log_file is not None:
        handlers.append(logging.FileHandler(log_file))
    if not handlers:
        raise ValueError(
            "setup_logging: to_stderr=False requires a log_file, "
            "otherwise logs would be lost"
        )

    logging.basicConfig(
        level=logging.getLevelNamesMapping()[level.upper()],
        format="[%(levelname)s] %(message)s",
        handlers=handlers,
        # Replace any handlers configured elsewhere (e.g. by an imported
        # library); otherwise basicConfig is a silent no-op and the CLI
        # options would have no effect.
        force=True,
    )


def image_tar_dir(
    configured: Path | None, environ: Mapping[str, str] | None = None
) -> Path:
    """Resolve the directory for the temporary image archive tar.

    Precedence: the ``--tar-dir`` option, then ``TMPDIR`` (when set and
    not empty), then ``$XDG_CACHE_HOME/agent-circus`` (only when
    ``XDG_CACHE_HOME`` is absolute; the XDG spec says to ignore relative
    values), then ``$HOME/.cache/agent-circus``.

    The default avoids ``/tmp``: on several distributions it is a tmpfs
    sized at half of the RAM, which is too small for the multi-gigabyte
    image archive.

    :param configured: Directory from the ``--tar-dir`` option, or
        ``None`` for the environment-based default.
    :param environ: Environment mapping read for ``TMPDIR``,
        ``XDG_CACHE_HOME``, and ``HOME``; defaults to :data:`os.environ`
        so tests can pass a dict.
    :returns: Resolved directory (not created).
    """
    if configured is not None:
        return configured
    env = os.environ if environ is None else environ
    tmpdir = env.get("TMPDIR")
    if tmpdir:
        return Path(tmpdir)
    cache_home = env.get("XDG_CACHE_HOME")
    # The XDG Base Directory spec says to ignore relative values.
    if cache_home and Path(cache_home).is_absolute():
        base = Path(cache_home)
    else:
        base = Path(env.get("HOME", str(Path.home()))) / ".cache"
    return base / _CACHE_APP_DIR
