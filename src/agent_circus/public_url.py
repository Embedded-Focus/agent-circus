"""Public URL of the agent-circus proxy behind a reverse proxy.

``agent-circus proxy --public-url https://circus.example.ts.net`` names
the address under which a reverse proxy on the same host serves the
proxy. The reverse proxy terminates TLS and authenticates every
request. agent-circus does neither and keeps listening on the loopback
only.

The public URL widens the DNS rebinding guard by exactly one name: the
dashboard also answers to the public host name, and daemons also answer
to ``<daemon>.<sandbox>.<public host name>``. Every other name is still
rejected.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from .config import ConfigurationError

#: Port that a browser omits from the origin, per scheme.
_DEFAULT_PORTS = {"http": 80, "https": 443}

#: One DNS label: letters, digits and inner hyphens, 1..63 characters.
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
#: A DNS host name of one or more labels (lowercase, no trailing dot).
_HOSTNAME = re.compile(_LABEL + r"(?:\." + _LABEL + r")*")


@dataclass(frozen=True)
class PublicUrl:
    """Validated public URL of the proxy (origin only, no path).

    :ivar scheme: ``"http"`` or ``"https"``.
    :ivar hostname: Lowercase DNS host name without port.
    :ivar port: Explicit port, or ``None`` for the default port of the
        scheme.
    :ivar daemons: Whether the reverse proxy also serves the daemon
        names ``<daemon>.<sandbox>.<hostname>`` (``--public-daemons``).
        Only a reverse proxy with wildcard names and certificates can.
    """

    scheme: str
    hostname: str
    port: int | None = None
    daemons: bool = False

    @property
    def netloc(self) -> str:
        """Return the host name plus ``:port`` when a port is set."""
        if self.port is None:
            return self.hostname
        return f"{self.hostname}:{self.port}"

    @property
    def origin(self) -> str:
        """Return the browser origin, e.g. ``https://circus.example``.

        Browsers send exactly this string in the ``Origin`` header of a
        request from the dashboard page served under the public URL.
        """
        return f"{self.scheme}://{self.netloc}"

    @property
    def websocket_origin(self) -> str:
        """Return the WebSocket origin for CSP ``connect-src``.

        ``wss://`` for ``https``, ``ws://`` for ``http``.
        """
        ws_scheme = "wss" if self.scheme == "https" else "ws"
        return f"{ws_scheme}://{self.netloc}"


def parse_public_url(raw: str, *, daemons: bool = False) -> PublicUrl:
    """Parse and validate the value of ``--public-url``.

    :param raw: URL such as ``https://circus.example.ts.net``.
    :param daemons: Whether the reverse proxy also serves the daemon
        names below the host name (``--public-daemons``).
    :returns: The validated public URL. A default port (443 for
        ``https``, 80 for ``http``) is dropped, so
        :attr:`PublicUrl.origin` matches the ``Origin`` header that
        browsers send.
    :raises ConfigurationError: If the URL has another scheme, a user
        name or password, a path, a query or a fragment, an invalid
        port, or a host name that is not a DNS name or is a
        ``localhost`` name.
    """
    value = raw.strip()
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError as e:
        raise ConfigurationError(f"--public-url is not a valid URL: {raw!r}") from e
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        raise ConfigurationError(
            f"--public-url must start with https:// or http://: {raw!r}"
        )
    if parts.username is not None or parts.password is not None:
        raise ConfigurationError(
            "--public-url must not contain a user name or a password"
        )
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ConfigurationError(
            "--public-url must not have a path, a query or a fragment: "
            f"{raw!r}. The proxy needs its own host name."
        )
    hostname = (parts.hostname or "").lower()
    if len(hostname) > 253 or not _HOSTNAME.fullmatch(hostname):
        raise ConfigurationError(
            "--public-url needs a DNS host name, for example "
            f"https://circus.example.ts.net: {raw!r}"
        )
    if hostname == "localhost" or hostname.endswith(".localhost"):
        raise ConfigurationError(
            "--public-url must not use a localhost name. The proxy "
            "already answers to localhost."
        )
    if port == 0:
        raise ConfigurationError(f"--public-url has an invalid port: {raw!r}")
    if port == _DEFAULT_PORTS[scheme]:
        port = None
    return PublicUrl(scheme=scheme, hostname=hostname, port=port, daemons=daemons)


def host_without_port(host: str) -> str:
    """Return the lowercase name part of a ``Host`` header value.

    Handles bracketed IPv6 (``[::1]:7700``), which a plain split at the
    first colon would cut wrongly.

    :param host: Host header value, e.g. ``Circus.Example:443``.
    :returns: The name without the port, e.g. ``circus.example``. A
        bracketed IPv6 literal keeps its brackets.
    """
    host = host.strip().lower()
    if host.startswith("["):
        return host.partition("]")[0] + "]"
    return host.split(":", 1)[0]


def is_public_host(host: str | None, public_url: PublicUrl | None) -> bool:
    """Return whether *host* names the dashboard under the public URL.

    The port in *host* is ignored, because the reverse proxy may or may
    not forward it. The name must equal the public host name exactly.

    :param host: Host header value, or ``None``.
    :param public_url: The public URL, or ``None`` when not configured.
    :returns: ``True`` only for the public host name.
    """
    if host is None or public_url is None:
        return False
    return host_without_port(host) == public_url.hostname


def split_public_daemon_host(
    host: str | None, public_url: PublicUrl | None
) -> str | None:
    """Return the part of *host* in front of the public host name.

    The caller checks this part against the daemon and sandbox
    grammar. The check needs a dot in front of the public host name,
    so ``evilcircus.example`` does not match ``circus.example``.

    :param host: Host header value, or ``None``.
    :param public_url: The public URL, or ``None`` when not configured.
    :returns: For example ``web.agents-foo`` for
        ``web.agents-foo.circus.example:443``; ``None`` when *host* is
        not below the public host name, or when the public URL does not
        serve daemons (:attr:`PublicUrl.daemons`).
    """
    if host is None or public_url is None or not public_url.daemons:
        return None
    name = host_without_port(host)
    suffix = "." + public_url.hostname
    if not name.endswith(suffix):
        return None
    return name[: -len(suffix)]


def public_daemon_url(daemon: str, sandbox: str, public_url: PublicUrl) -> str:
    """Return the public URL of a daemon.

    :param daemon: Daemon name (first label).
    :param sandbox: Sandbox name (second label).
    :param public_url: The public URL of the proxy.
    :returns: URL like ``https://opencode-web.agents-foo.circus.example/``.
    """
    return f"{public_url.scheme}://{daemon}.{sandbox}.{public_url.netloc}/"
