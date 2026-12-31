#!/bin/sh
# Installs agent-circus for your user account: https://agent-circus.dev
#
#   curl -fsSL https://agent-circus.dev/install.sh | sh
#
# To install the development version, the latest state of the develop branch:
#
#   curl -fsSL https://agent-circus.dev/install.sh | sh -s -- --develop
#
# What it does:
#   1. Installs uv with the official installer, if you do not have uv yet.
#      That installer also adds uv to the PATH in your shell profile.
#   2. Installs or updates agent-circus with "uv tool install", from PyPI or,
#      with --develop, from GitHub. uv downloads Python only if it finds no
#      Python 3.11 or later.
#   3. Checks if your account can use KVM, and tells you what to do if not.
#
# It does not use sudo, install system packages, or start anything.
# Run it again to update. Without --develop, it goes back to the latest stable
# version. To remove agent-circus:
#   uv tool uninstall agent-circus

set -eu

# An archive and not a git+https URL, because uv needs Git for the latter.
DEVELOP_URL=https://github.com/Embedded-Focus/agent-circus/archive/refs/heads/develop.tar.gz

say() { printf '%s\n' "$*"; }
fail() { printf 'Error: %s\n' "$*" >&2; exit 1; }

# Prints the path of uv. A new uv is not on the PATH of this shell yet, so
# this also looks in the directories that the uv installer uses.
find_uv() {
    command -v uv && return
    for dir in "${UV_INSTALL_DIR:-}" "${XDG_BIN_HOME:-}" \
        "${XDG_DATA_HOME:+$XDG_DATA_HOME/../bin}" "$HOME/.local/bin"; do
        if [ -n "$dir" ] && [ -x "$dir/uv" ]; then
            say "$dir/uv"
            return
        fi
    done
    return 1
}

install_uv() {
    url=https://astral.sh/uv/install.sh
    tmp=$(mktemp)
    trap 'rm -f "$tmp"' EXIT
    say "Installing uv from $url"
    # Save the installer first: in a pipe, a failed download goes unnoticed.
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL "$url" -o "$tmp" || fail "Could not download uv."
    elif command -v wget >/dev/null 2>&1; then
        wget -qO "$tmp" "$url" || fail "Could not download uv."
    else
        fail "Install curl or wget first."
    fi
    sh "$tmp" </dev/null || fail "Could not install uv."
}

check_kvm() {
    if [ ! -e /dev/kvm ]; then
        say ""
        say "Before you start: KVM is not available, /dev/kvm does not exist."
        say "Turn on virtualization in the BIOS or UEFI, or load the kvm kernel module."
    elif [ ! -r /dev/kvm ] || [ ! -w /dev/kvm ]; then
        say ""
        say "Before you start: your account cannot use /dev/kvm. Run this command,"
        say "then log out and log in again:"
        # shellcheck disable=SC2016 # The user's shell expands $USER.
        say '  sudo usermod -aG kvm $USER'
    fi
}

main() {
    package=agent-circus
    source=PyPI
    for arg in "$@"; do
        case $arg in
            --develop)
                package="agent-circus @ $DEVELOP_URL"
                source="the develop branch on GitHub"
                ;;
            *) fail "Unknown option: $arg. The only option is --develop." ;;
        esac
    done

    [ "$(uname -s)" = Linux ] || fail "agent-circus needs Linux. macOS support is planned."
    case $(uname -m) in
        x86_64 | amd64 | aarch64 | arm64) ;;
        *) fail "agent-circus needs an x86_64 or ARM64 computer, not $(uname -m)." ;;
    esac

    if uv=$(find_uv); then
        say "Using uv: $uv"
    else
        install_uv
        uv=$(find_uv) || fail "uv is installed, but this script cannot find it. Open a new terminal and run: uv tool install '$package'"
    fi

    say "Installing agent-circus from $source"
    # --upgrade alone keeps an installed development version: it does not go
    # back to PyPI, and new commits can have the same version number.
    "$uv" tool install --upgrade --reinstall-package agent-circus "$package" </dev/null || fail "Could not install agent-circus."

    say ""
    say "agent-circus is installed."
    case ":$PATH:" in
        *":$("$uv" tool dir --bin):"*) ;;
        *)
            say "Open a new terminal, so that your shell finds the command. If it does not, run:"
            say "  $uv tool update-shell"
            ;;
    esac
    check_kvm
    say ""
    say "To start, go to your project and run:"
    say "  agent-circus up"
}

# The last line starts everything, so an incomplete download does nothing.
main "$@"
