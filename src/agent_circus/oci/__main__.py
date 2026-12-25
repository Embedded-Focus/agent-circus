"""Developer command for image pulls and composition.

Run it as ``uv run python -m agent_circus.oci ...`` on a host with
network access. It is a debugging aid for the OCI library and the human
host test; the agent-circus CLI does not use it.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from agent_circus.exceptions import OciError
from agent_circus.oci.blobs import BlobCache, default_blob_cache_dir
from agent_circus.oci.compose import write_composite_archive
from agent_circus.oci.reference import parse_reference
from agent_circus.oci.registry import PulledImage, RegistryClient
from agent_circus.oci.state import image_api_of


def _cache_dir(args: argparse.Namespace) -> BlobCache:
    return BlobCache(Path(args.cache or default_blob_cache_dir()))


def _pull(args: argparse.Namespace) -> PulledImage:
    """Pull the reference of the command into the cache and report it.

    :param args: Parsed command-line arguments.
    :returns: The pulled image.
    :raises OciError: When the pull fails.
    """
    reference = parse_reference(args.ref)
    client = RegistryClient(reference, scheme=args.scheme)
    pulled = client.pull(_cache_dir(args), platform=args.platform)
    version = image_api_of(pulled.config)
    print(f"Reference: {reference}")
    print(f"Manifest: {pulled.manifest_digest}")
    print(f"Platform: {pulled.platform}")
    print(f"Image API: {version if version is not None else 'none'}")
    print(f"Layers: {len(pulled.layer_digests)}")
    return pulled


def _cmd_pull(args: argparse.Namespace) -> None:
    _pull(args)


def _cmd_compose(args: argparse.Namespace) -> None:
    pulled = _pull(args)
    labels: dict[str, str] = {}
    for item in args.label:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise OciError(f"Invalid label {item!r}: expected KEY=VALUE")
        labels[key] = value
    extra_layers = [Path(path) for path in args.layers]
    created = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    write_composite_archive(
        Path(args.output),
        pulled,
        _cache_dir(args),
        extra_layers,
        tag=args.tag,
        labels=labels,
        created=created,
        history_comments=[f"Add layer {path.name}" for path in extra_layers],
    )
    out = Path(args.output)
    print(f"Wrote {out} ({out.stat().st_size} bytes)")


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser of the developer command.

    :returns: Parser with the ``pull`` and ``compose`` subcommands.
    """
    parser = argparse.ArgumentParser(
        prog="python -m agent_circus.oci",
        description="Pull public images and compose layers for msb load.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    pull = sub.add_parser("pull", help="pull an image into the blob cache")
    pull.add_argument("ref", help="image reference, e.g. ghcr.io/o/r:1")
    pull.add_argument("--platform", help="platform, default: the host platform")
    pull.add_argument("--cache", help="blob cache directory")
    pull.add_argument(
        "--scheme", default="https", help="registry URL scheme, https or http"
    )
    pull.set_defaults(func=_cmd_pull)

    compose = sub.add_parser(
        "compose", help="pull an image and write a composite docker-archive"
    )
    compose.add_argument("ref", help="image reference of the base image")
    compose.add_argument("layers", nargs="+", help="extra layer tar files")
    compose.add_argument("-o", "--output", required=True, help="output archive path")
    compose.add_argument("--tag", required=True, help="repository tag of the image")
    compose.add_argument(
        "--label",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="image label; repeatable",
    )
    compose.add_argument("--platform", help="platform, default: the host platform")
    compose.add_argument("--cache", help="blob cache directory")
    compose.add_argument(
        "--scheme", default="https", help="registry URL scheme, https or http"
    )
    compose.set_defaults(func=_cmd_compose)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the developer command.

    :param argv: Command-line arguments; defaults to :data:`sys.argv`.
    :returns: Exit code, ``0`` on success and ``1`` on an OciError.
    """
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except OciError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
