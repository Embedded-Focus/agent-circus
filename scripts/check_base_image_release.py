"""Release check for the agent-circus base image.

Used by the publish workflow (``publish-base-image.yml``) and by
maintainers before a ``base-v<version>`` tag push. Standard library only,
so the workflow needs no dependency install; run it with ``python3``:

- ``tags VERSION`` prints the image tags for the release, one per line.
- ``version VERSION`` prints the normalized version without the ``base-v``
  prefix (``base-v1.0.0`` becomes ``1.0.0``).
- ``check VERSION --facts NODE_MAJOR DEBIAN_CODENAME [--existing ...]``
  fails when the release must not move the existing ``<major>`` image tag
  (plan decision 7): the version must be newer, and Node.js major and the
  Debian code name must not change without a new major version.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from typing import Never

VERSION_PATTERN = re.compile(
    r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-rc\.([1-9]\d*))?"
)


@dataclass(frozen=True, order=False)
class BaseVersion:
    """A base image semantic version.

    :param major: Major version; a change breaks harness layers.
    :param minor: Minor version; additions that break nothing.
    :param patch: Patch version; security and package updates.
    :param rc: Release candidate number, or ``None`` for a final release.
    """

    major: int
    minor: int
    patch: int
    rc: int | None

    def sort_key(self) -> tuple[int, int, int, int]:
        """Order versions as semver does: a final release sorts after its
        release candidates.

        :returns: Sort key with ``rc`` replaced by ``sys.maxsize`` for a
            final release.
        """
        return (
            self.major,
            self.minor,
            self.patch,
            self.rc if self.rc is not None else sys.maxsize,
        )

    def __str__(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        return f"{base}-rc.{self.rc}" if self.rc is not None else base


@dataclass(frozen=True)
class ImageFacts:
    """The properties of a base image that need a major bump on change.

    :param node_major: Node.js major version, for example ``"26"``.
    :param debian_codename: Debian release code name, for example
        ``"trixie"``.
    """

    node_major: str
    debian_codename: str


def parse_version(text: str) -> BaseVersion:
    """Parse a base image version.

    :param text: Version text, either ``X.Y.Z``/``X.Y.Z-rc.N`` or a
        release tag ``base-v...``.
    :returns: The parsed version.
    :raises ValueError: If *text* is not a valid base version.
    """
    match = VERSION_PATTERN.fullmatch(text.removeprefix("base-v"))
    if match is None:
        raise ValueError(f"Invalid base version: {text}. Use X.Y.Z or X.Y.Z-rc.N.")
    major, minor, patch, rc = match.groups()
    return BaseVersion(
        major=int(major),
        minor=int(minor),
        patch=int(patch),
        rc=int(rc) if rc is not None else None,
    )


def image_tags(version: BaseVersion) -> list[str]:
    """Return the image tags that a release gets on ghcr.io.

    A final release moves the ``<major>`` and ``<major>.<minor>`` tags;
    a pre-release only gets its full version, so it never moves a shared
    tag.

    :param version: The release to tag.
    :returns: Tag names, shortest first.
    """
    if version.rc is not None:
        return [str(version)]
    return [
        str(version.major),
        f"{version.major}.{version.minor}",
        str(version),
    ]


def check_release(
    version: BaseVersion,
    facts: ImageFacts,
    existing: tuple[BaseVersion, ImageFacts] | None,
) -> list[str]:
    """Check a release against the last published image of the same major.

    :param version: The version to release.
    :param facts: Node.js major and Debian code name of the new build.
    :param existing: Version and facts of the published ``<major>`` image,
        or ``None`` when that tag does not exist yet (first release of a
        major).
    :returns: Error messages; an empty list means the release may proceed.
    """
    if existing is None:
        return []
    old_version, old_facts = existing
    errors: list[str] = []
    if version.sort_key() <= old_version.sort_key():
        errors.append(
            f"Version {version} is not newer than the published {old_version}."
        )
    next_major = f"{old_version.major + 1}.0.0"
    if facts.node_major != old_facts.node_major:
        errors.append(
            f"Node.js major changed from {old_facts.node_major} to "
            f"{facts.node_major}. This needs a new major version ({next_major})."
        )
    if facts.debian_codename != old_facts.debian_codename:
        errors.append(
            f"Debian changed from {old_facts.debian_codename} to "
            f"{facts.debian_codename}. This needs a new major version ({next_major})."
        )
    return errors


class _Parser(argparse.ArgumentParser):
    """Argument parser that raises instead of exiting, so ``main`` can
    return a one-line usage error with exit code 2."""

    def error(self, message: str) -> Never:
        raise ValueError(message)


def _build_parser() -> _Parser:
    parser = _Parser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)

    tags = commands.add_parser("tags", help="print the image tags for a release")
    tags.add_argument("version", help="base version, for example 1.0.0")

    version_cmd = commands.add_parser(
        "version", help="print the version without the base-v prefix"
    )
    version_cmd.add_argument("version", help="base version, for example base-v1.0.0")

    check = commands.add_parser("check", help="check a release against the last one")
    check.add_argument("version", help="base version, for example 1.0.0")
    check.add_argument(
        "--facts", nargs=2, metavar=("NODE_MAJOR", "DEBIAN_CODENAME"), required=True
    )
    check.add_argument(
        "--existing",
        nargs=3,
        metavar=("VERSION", "NODE_MAJOR", "DEBIAN_CODENAME"),
        default=None,
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the command line interface.

    :param argv: Command line arguments, or ``None`` for ``sys.argv[1:]``.
    :returns: Exit code: 0 on success, 1 on a failed release check, 2 on
        invalid input.
    """
    try:
        args = _build_parser().parse_args(argv)
        version = parse_version(args.version)
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2

    if args.command == "version":
        print(version)
        return 0

    if args.command == "tags":
        for tag in image_tags(version):
            print(tag)
        return 0

    facts = ImageFacts(node_major=args.facts[0], debian_codename=args.facts[1])
    existing = None
    if args.existing is not None:
        try:
            existing = (
                parse_version(args.existing[0]),
                ImageFacts(
                    node_major=args.existing[1],
                    debian_codename=args.existing[2],
                ),
            )
        except ValueError as e:
            print(f"Error: {e}", file=sys.stderr)
            return 2
    errors = check_release(version, facts, existing)
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
