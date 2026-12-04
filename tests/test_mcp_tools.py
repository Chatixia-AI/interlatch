"""The MCP tool list as directories (Glama) and clients' models read it: every tool says what it returns and every
argument is described; tools/call checks arguments against the schema before a tool runs, and a fault inside a tool
is reported as the tool failing, redacted, not as bad arguments."""

import pytest

from interlatch.interfaces.mcp import TOOLS, _handle

from conftest import SECRET


def _call(name, arguments, handler=None):
    seen = []

    def tool(**kw):
        seen.append(kw)
        return handler(**kw) if handler else "ok"

    reply = _handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
                    {name: tool})
    return reply["result"], seen


@pytest.mark.parametrize("tool", TOOLS, ids=lambda t: t["name"])
def test_every_tool_and_argument_is_described(tool):
    assert tool["description"].count(". ") >= 2, "say what it returns and when to use it"
    assert tool["annotations"]["readOnlyHint"] and not tool["annotations"]["openWorldHint"]
    for name, spec in tool["inputSchema"]["properties"].items():
        assert len(spec.get("description", "")) >= 20, f"{tool['name']}.{name} needs a description"
        if spec["type"] == "integer":
            assert "minimum" in spec and "default" in spec, f"{tool['name']}.{name}"
            assert name == "offset" or "maximum" in spec, f"{tool['name']}.{name} needs a maximum"


def test_counts_move_into_their_range_and_may_come_as_strings():
    assert _call("recent_sessions", {"limit": -1, "days": 10**9})[1] == [{"limit": 1, "days": 36500}]
    assert _call("search_knowledge", {"query": "x", "limit": "500"})[1] == [{"query": "x", "limit": 50}]
    assert _call("get_transcript", {"session_id": "a", "offset": -5, "include_tools": None})[1] == [
        {"session_id": "a", "offset": 0}]  # null means omitted


@pytest.mark.parametrize("arguments, says", [
    ({"query": "x", "limit": "many"}, "limit must be an integer"),
    ({"query": "x", "limit": True}, "limit must be an integer"),
    ({"query": "x", "kind": "secret"}, "kind must be one of fix, gotcha"),
    ({"query": 3}, "query must be a string"),
    ({"query": "x", "bogus": 1}, "unknown argument 'bogus'"),
    ({"project": "x"}, "missing query"),
])
def test_bad_arguments_are_refused_before_the_tool_runs(arguments, says):
    result, seen = _call("search_knowledge", arguments)
    assert result["isError"] and result["content"][0]["text"].startswith("Bad arguments: ") and says in result["content"][0]["text"]
    assert seen == []


def test_a_fault_inside_a_tool_is_the_tool_failing_and_is_redacted(capsys):
    def broken(**kw):
        raise TypeError(f"unsupported operand near {SECRET}")

    result, seen = _call("get_session", {"session_id": "abc"}, broken)
    text = result["content"][0]["text"]
    assert result["isError"] and seen == [{"session_id": "abc"}]
    assert text.startswith("get_session failed: unsupported operand") and "Bad arguments" not in text
    assert SECRET not in text and "[REDACTED" in text
    assert "TypeError" in capsys.readouterr().err  # the traceback goes to the server's log, not to the client
