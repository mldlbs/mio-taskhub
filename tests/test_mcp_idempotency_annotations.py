"""MCP tool annotations must not overstate idempotency.

The hint is a client-facing behavioral contract, not a statement inferred from
HTTP verbs. Read-only tools are safe to repeat; write tools remain conservative
unless their endpoint behavior has been independently proven idempotent.
"""

from mio_taskhub import mcp_server


def _annotation_value(tool, name):
    annotations = tool.annotations
    if isinstance(annotations, dict):
        return annotations[name]
    return getattr(annotations, name)


def test_read_only_tools_are_marked_idempotent():
    tools = mcp_server.mcp._tool_manager._tools
    read_only = [
        name for name, tool in tools.items()
        if _annotation_value(tool, "readOnlyHint")
    ]

    assert read_only, "expected registered read-only MCP tools"
    for name in read_only:
        assert _annotation_value(tools[name], "idempotentHint") is True, name


def test_write_tools_are_not_claimed_idempotent_by_default():
    tools = mcp_server.mcp._tool_manager._tools
    write_tools = [
        name for name, tool in tools.items()
        if not _annotation_value(tool, "readOnlyHint")
    ]

    assert write_tools, "expected registered write MCP tools"
    for name in write_tools:
        assert _annotation_value(tools[name], "idempotentHint") is False, name


def test_read_document_is_not_advertised_as_read_only_or_idempotent():
    tool = mcp_server.mcp._tool_manager._tools["taskhub_read_document"]

    # Supplying run_id records ReadEvidence, so this tool has a stateful mode.
    assert _annotation_value(tool, "readOnlyHint") is False
    assert _annotation_value(tool, "idempotentHint") is False


def test_known_non_idempotent_write_tools_have_false_hint():
    tools = mcp_server.mcp._tool_manager._tools
    known_writes = (
        "taskhub_add_decision",
        "taskhub_resolve_decision",
        "taskhub_register",
        "taskhub_agent_heartbeat",
        "taskhub_claim",
        "taskhub_submit_result",
    )

    for name in known_writes:
        assert name in tools
        assert _annotation_value(tools[name], "idempotentHint") is False, name
