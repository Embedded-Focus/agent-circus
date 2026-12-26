#!/bin/sh
# Install Maki below $HARNESS_PREFIX. agent-circus runs this script as
# root with sh in a short-lived installer sandbox, in a copy of this
# folder. It passes HARNESS_NAME, HARNESS_PREFIX, HARNESS_ARCH, and
# HARNESS_VERSION_MAKI.
set -eu

releases=https://github.com/tontinton/maki/releases
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

case "$HARNESS_ARCH" in
    amd64) target=x86_64-unknown-linux-musl ;;
    arm64) target=aarch64-unknown-linux-musl ;;
    *) echo "unsupported architecture: $HARNESS_ARCH" >&2; exit 1 ;;
esac

version="$HARNESS_VERSION_MAKI"
if [ "$version" = "latest" ]; then
    # The redirect names the tag. Unlike the GitHub API, it has no low
    # rate limit for anonymous requests.
    url="$(curl -fsSLI -o /dev/null -w '%{url_effective}' "$releases/latest")"
    version="${url##*/tag/v}"
    case "$version" in
        [0-9]*.[0-9]*.[0-9]*) ;;
        *) echo "no release version in $url" >&2; exit 1 ;;
    esac
fi

archive="maki-v$version-$target.tar.gz"

# The file sha256sums.txt covers only the version that we ship. Another
# version is compared with the list of its own release. That finds a
# damaged download, but not a replaced release.
if ! grep -F "  $archive" sha256sums.txt >"$work/expected"; then
    echo "warning: no known checksum for Maki $version; using the list of the release" >&2
    curl -fsSL "$releases/download/v$version/sha256sums.txt" -o "$work/release-sums"
    grep -F "  $archive" "$work/release-sums" >"$work/expected" ||
        { echo "the release v$version has no checksum for $archive" >&2; exit 1; }
fi

curl -fsSL "$releases/download/v$version/$archive" -o "$work/$archive"
(cd "$work" && sha256sum -c expected)

mkdir -p "$HARNESS_PREFIX/bin" "$HARNESS_PREFIX/.harness"
tar -xzf "$work/$archive" -C "$work" maki
install -m 0755 "$work/maki" "$HARNESS_PREFIX/bin/maki"

printf '{"maki": "%s"}\n' "$version" >"$HARNESS_PREFIX/.harness/versions.json"
