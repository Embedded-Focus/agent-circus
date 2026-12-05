"""Tests for the public URL of the proxy (--public-url)."""

import pytest

from agent_circus.config import ConfigurationError
from agent_circus.public_url import (
    PublicUrl,
    is_public_host,
    parse_public_url,
    public_daemon_url,
    split_public_daemon_host,
)


@pytest.mark.parametrize(
    ("raw", "expected", "origin", "ws_origin"),
    [
        (
            "https://circus.example.ts.net",
            PublicUrl("https", "circus.example.ts.net", None),
            "https://circus.example.ts.net",
            "wss://circus.example.ts.net",
        ),
        (
            "HTTPS://Circus.Example.TS.net/",
            PublicUrl("https", "circus.example.ts.net", None),
            "https://circus.example.ts.net",
            "wss://circus.example.ts.net",
        ),
        (
            "https://circus.example:443",
            PublicUrl("https", "circus.example", None),
            "https://circus.example",
            "wss://circus.example",
        ),
        (
            "https://circus.example:8443",
            PublicUrl("https", "circus.example", 8443),
            "https://circus.example:8443",
            "wss://circus.example:8443",
        ),
        (
            "http://box:80",
            PublicUrl("http", "box", None),
            "http://box",
            "ws://box",
        ),
        (
            " https://circus.example ",
            PublicUrl("https", "circus.example", None),
            "https://circus.example",
            "wss://circus.example",
        ),
    ],
)
def test_parse_public_url_accepts_origins(raw, expected, origin, ws_origin):
    parsed = parse_public_url(raw)
    assert parsed == expected
    assert parsed.origin == origin
    assert parsed.websocket_origin == ws_origin


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "circus.example",
        "ftp://circus.example",
        "https://",
        "https://user:pw@circus.example",
        "https://user@circus.example",
        "https://circus.example/agent-circus",
        "https://circus.example/?a=1",
        "https://circus.example/#x",
        "https://localhost",
        "https://foo.localhost",
        "https://[::1]",
        "https://bad_name.example",
        "https://-bad.example",
        "https://circus.example.",
        "https://circus.example:0",
        "https://circus.example:99999",
    ],
)
def test_parse_public_url_rejects_invalid_values(raw):
    with pytest.raises(ConfigurationError, match="--public-url"):
        parse_public_url(raw)


PUBLIC = PublicUrl("https", "circus.example", None, daemons=True)


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("circus.example", True),
        ("Circus.Example:443", True),
        ("circus.example:8443", True),
        ("evilcircus.example", False),
        ("circus.example.evil.com", False),
        ("web.agents-foo.circus.example", False),
        ("localhost:7700", False),
        (None, False),
    ],
)
def test_is_public_host_matches_only_the_public_name(host, expected):
    assert is_public_host(host, PUBLIC) is expected


def test_is_public_host_is_false_without_public_url():
    assert is_public_host("circus.example", None) is False


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("web.agents-foo.circus.example", "web.agents-foo"),
        ("Web.Agents-Foo.Circus.Example:443", "web.agents-foo"),
        ("circus.example", None),
        ("evilcircus.example", None),
        ("web.agents-foo.other.example", None),
        (None, None),
    ],
)
def test_split_public_daemon_host_needs_dot_before_public_name(host, expected):
    assert split_public_daemon_host(host, PUBLIC) == expected


def test_split_public_daemon_host_is_none_without_public_url():
    assert split_public_daemon_host("web.agents-foo.circus.example", None) is None


def test_public_daemon_url_keeps_scheme_and_port():
    public = PublicUrl("https", "circus.example", 8443)
    assert (
        public_daemon_url("web", "agents-foo", public)
        == "https://web.agents-foo.circus.example:8443/"
    )


def test_parse_public_url_sets_daemons_only_when_asked():
    assert parse_public_url("https://circus.example").daemons is False
    assert parse_public_url("https://circus.example", daemons=True).daemons is True


def test_split_public_daemon_host_is_none_without_public_daemons():
    public = PublicUrl("https", "circus.example", None)
    assert split_public_daemon_host("web.agents-foo.circus.example", public) is None


def test_is_public_host_does_not_need_public_daemons():
    public = PublicUrl("https", "circus.example", None)
    assert is_public_host("circus.example", public) is True
