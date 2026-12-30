"""State of the pulled base image and image-api version helpers."""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_circus.exceptions import OciError
from agent_circus.images import IMAGE_API_LABEL
from agent_circus.oci.reference import DIGEST_PATTERN

logger = logging.getLogger(__name__)

_STATE_VERSION = 1

_STATE_FIELDS = ("reference", "manifest_digest", "platform", "image_api", "pulled_at")

#: One to three ASCII numbers without leading zeros, then an optional
#: prerelease suffix ``-rc.N`` (N starts at 1) or ``-dev``.
_NUMBER_PART = re.compile(r"0|[1-9][0-9]*")
_PRERELEASE_PART = re.compile(r"rc\.[1-9][0-9]*|dev")


@dataclass(frozen=True)
class ImageApiVersion:
    """A semantic version of the image contract.

    :ivar major: Major version; a change means a reinstall of the
        harness layers.
    :ivar minor: Minor version.
    :ivar patch: Patch version.
    :ivar prerelease: Suffix of a pre-release label, ``rc.1`` or
        ``dev``, or ``None`` for a final version.
    """

    major: int
    minor: int
    patch: int
    prerelease: str | None = None

    def __str__(self) -> str:
        """Return the version as plain text, for example ``1.0.0-rc.1``."""
        text = f"{self.major}.{self.minor}.{self.patch}"
        if self.prerelease:
            text += f"-{self.prerelease}"
        return text


def parse_image_api(text: str) -> ImageApiVersion:
    """Parse an image-api version string.

    Short forms are padded with zeros: ``1`` becomes 1.0.0 and ``1.4``
    becomes 1.4.0. A suffix ``-rc.N`` (N starts at 1) or ``-dev`` marks
    a pre-release and is kept in the prerelease field. Numbers are ASCII
    digits without leading zeros; other characters, such as ``²``, are
    rejected.

    :param text: Version string such as ``1``, ``1.4``, ``1.4.2``, or
        ``1.0.0-rc.1``.
    :returns: The parsed version.
    :raises OciError: When the text is not one to three non-negative
        numbers separated by dots, with an optional ``-rc.N`` or
        ``-dev`` suffix.
    """
    core, _, suffix = text.partition("-")
    parts = core.split(".")
    if not 1 <= len(parts) <= 3 or not all(
        _NUMBER_PART.fullmatch(part) for part in parts
    ):
        raise OciError(
            f"Invalid image-api version {text!r}: "
            "expected one to three numbers separated by dots"
        )
    if suffix and not _PRERELEASE_PART.fullmatch(suffix):
        raise OciError(
            f"Invalid image-api version {text!r}: the suffix must be rc.N or dev"
        )
    numbers = [int(part) for part in parts]
    numbers += [0] * (3 - len(numbers))
    return ImageApiVersion(numbers[0], numbers[1], numbers[2], suffix or None)


def image_api_supported(version: ImageApiVersion, minimum: ImageApiVersion) -> bool:
    """Return whether a version fits a required minimum.

    The major version must be the same, and the minor and patch
    versions must not be lower than the minimum's. The prerelease
    suffix is ignored: ``1.0.0-rc.1`` fits a minimum of ``1.0.0``.

    :param version: Version of the image.
    :param minimum: Lowest version that agent-circus supports.
    :returns: ``True`` when the image fits.
    """
    if version.major != minimum.major:
        return False
    return (version.minor, version.patch) >= (minimum.minor, minimum.patch)


def image_api_of(
    config: Mapping[str, Any],
) -> ImageApiVersion | None:
    """Read the image-api version from the label of an image config.

    :param config: Parsed image config JSON.
    :returns: The parsed version, or ``None`` when the config, its
        ``Labels``, or the label itself is missing.
    :raises OciError: When the label holds a malformed version.
    """
    image_config = config.get("config")
    if not isinstance(image_config, Mapping):
        return None
    labels = image_config.get("Labels")
    if not isinstance(labels, Mapping):
        return None
    text = labels.get(IMAGE_API_LABEL)
    if text is None:
        return None
    if not isinstance(text, str):
        raise OciError(f"Unexpected value for the {IMAGE_API_LABEL} label: {text!r}")
    return parse_image_api(text)


@dataclass(frozen=True)
class BaseImageState:
    """The base image that agent-circus pulled and stored.

    :ivar reference: Image reference as configured, for example
        ``ghcr.io/embedded-focus/agent-circus-base:1``.
    :ivar manifest_digest: Digest of the platform manifest that the
        pull resolved the reference to.
    :ivar platform: Platform of the manifest, for example ``linux/amd64``.
    :ivar image_api: Value of the image-api label, for example ``1.4.2``.
    :ivar pulled_at: Time of the pull as an RFC 3339 string.
    """

    reference: str
    manifest_digest: str
    platform: str
    image_api: str
    pulled_at: str


def default_state_folder(environ: Mapping[str, str] | None = None) -> Path:
    """Return the default agent-circus state folder.

    ``$XDG_STATE_HOME/agent-circus`` when ``XDG_STATE_HOME`` is absolute
    (the XDG spec says to ignore relative values), else
    ``$HOME/.local/state/agent-circus``.

    :param environ: Environment mapping read for ``XDG_STATE_HOME`` and
        ``HOME``; defaults to :data:`os.environ` so tests can pass a dict.
    :returns: State folder path (not created).
    """
    env = os.environ if environ is None else environ
    state_home = env.get("XDG_STATE_HOME")
    if state_home and Path(state_home).is_absolute():
        base = Path(state_home)
    else:
        base = Path(env.get("HOME", str(Path.home()))) / ".local/state"
    return base / "agent-circus"


def default_state_path(environ: Mapping[str, str] | None = None) -> Path:
    """Return the default path of the base image state file.

    ``$XDG_STATE_HOME/agent-circus/image-state.json`` when
    ``XDG_STATE_HOME`` is absolute (the XDG spec says to ignore relative
    values), else ``$HOME/.local/state/agent-circus/image-state.json``.

    :param environ: Environment mapping read for ``XDG_STATE_HOME`` and
        ``HOME``; defaults to :data:`os.environ` so tests can pass a dict.
    :returns: State file path (not created).
    """
    return default_state_folder(environ) / "image-state.json"


def load_base_state(path: Path) -> BaseImageState | None:
    """Read the base image state file.

    The state is a cache: when it cannot be read, the caller pulls
    again. That is never fatal, so every problem is only logged at
    debug level and answered with ``None``.

    :param path: State file path.
    :returns: The stored state, or ``None`` when the file is missing,
        not valid JSON, or holds wrong fields.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as error:
        logger.debug("No base image state at %s: %s", path, error)
        return None
    try:
        document = json.loads(raw)
    except json.JSONDecodeError as error:
        logger.debug("Base image state %s is not valid JSON: %s", path, error)
        return None
    if not isinstance(document, dict) or document.get("version") != _STATE_VERSION:
        logger.debug("Base image state %s has an unknown format", path)
        return None
    base = document.get("base")
    if not isinstance(base, dict):
        logger.debug("Base image state %s holds no base image", path)
        return None
    values: dict[str, str] = {}
    for field in _STATE_FIELDS:
        value = base.get(field)
        if not isinstance(value, str) or not value:
            logger.debug("Base image state %s misses the field %s", path, field)
            return None
        values[field] = value
    if not DIGEST_PATTERN.fullmatch(values["manifest_digest"]):
        logger.debug("Base image state %s holds a malformed manifest digest", path)
        return None
    return BaseImageState(**values)


def save_base_state(path: Path, state: BaseImageState) -> None:
    """Write the base image state file.

    The file is written to a temporary file in the same folder and then
    renamed, so a reader never sees a half-written file.

    :param path: State file path.
    :param state: State to store.
    :raises OciError: When the file cannot be written; no temporary
        file is left behind in that case.
    """
    document = {
        "version": _STATE_VERSION,
        "base": dataclasses.asdict(state),
    }
    tmp_name: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, prefix=".tmp-", delete=False
        ) as tmp:
            tmp_name = tmp.name
            json.dump(document, tmp, indent=2)
            tmp.write("\n")
        os.replace(tmp_name, path)
    except OSError as error:
        if tmp_name is not None:
            Path(tmp_name).unlink(missing_ok=True)
        raise OciError(f"Cannot write the image state file {path}: {error}") from error
