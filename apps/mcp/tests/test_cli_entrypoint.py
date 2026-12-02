"""`content-mcp`'s argv handling — and the one channel it must not touch.

Over stdio, which is the default transport and the one every MCP client uses,
**stdout is the JSON-RPC framing channel**. A stray line on it is not a cosmetic
blemish: it is a byte sequence the client tries to parse as a protocol message.
So the rule this file pins is narrower than "errors go to stderr" — it is that
the only two things this command ever writes to stdout are the two an installer
asks for by name, `--help` and `--version`.

`main()` had no test at all, which is how the refusal path came to answer on
stdout while its sibling in `_transport_config` answered on stderr.
"""

from __future__ import annotations

import pytest
from content_mcp import server


def test_help_goes_to_stdout_and_starts_nothing(capsys, monkeypatch):
    """`--help` is a thing an installer asks for: stdout is correct here."""
    monkeypatch.setattr(server, "build_server", _never_built)
    server.main(["--help"])
    captured = capsys.readouterr()
    assert "content-mcp" in captured.out
    assert captured.err == ""


def test_version_goes_to_stdout_and_starts_nothing(capsys, monkeypatch):
    monkeypatch.setattr(server, "build_server", _never_built)
    server.main(["--version"])
    captured = capsys.readouterr()
    assert "content-mcp" in captured.out
    assert captured.err == ""


def test_an_unexpected_argument_leaves_stdout_untouched(capsys, monkeypatch):
    """The regression: this message used to land on the framing channel.

    An MCP client passes no arguments, so reaching this branch means a human
    typed something — but the process may already be wired to a client's pipes,
    and a line on stdout is a line the client tries to parse.
    """
    monkeypatch.setattr(server, "build_server", _never_built)
    with pytest.raises(SystemExit) as exit_info:
        server.main(["--transport=stdio"])
    assert exit_info.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == "", "stdout carries JSON-RPC framing, never diagnostics"
    assert "unexpected argument" in captured.err
    assert "--transport=stdio" in captured.err


def test_an_unknown_transport_is_refused_by_name(monkeypatch):
    """The sibling refusal, kept beside this one so the pair stays symmetric:
    `SystemExit(message)` is printed by the interpreter, on stderr."""
    monkeypatch.setenv("CONTENT_MCP_TRANSPORT", "websocket")
    with pytest.raises(SystemExit) as exit_info:
        server._transport_config()
    assert "websocket" in str(exit_info.value)


def _never_built(*args, **kwargs):  # pragma: no cover - the point is it is not
    raise AssertionError("no transport may start on an argv-only path")
