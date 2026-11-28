"""Unit tests for Talk message MCP output schemas and wire serialization."""

import json
from typing import Any

import pytest
from mcp.types import CallToolResult, TextContent
from nextcloud_client.models.talk import (
    TalkDeletedMessage,
    TalkMessage,
    TalkParentMessage,
)

from nextcloud_mcp_server.errors import NextcloudMCPServer
from nextcloud_mcp_server.server.talk import configure_talk_tools

pytestmark = pytest.mark.unit


async def test_talk_tools_advertise_reply_and_reaction_fields_without_recursion() -> (
    None
):
    """Talk tools exposing messages advertise reactionsSelf/parent without cycling."""
    mcp = NextcloudMCPServer("test")
    configure_talk_tools(mcp)
    tools = {t.name: t for t in await mcp.list_tools()}

    expected_tools = (
        ("talk_get_messages", "TalkMessage"),
        ("talk_send_message", "TalkMessage"),
        ("talk_list_conversations", "TalkLastMessage"),
        ("talk_get_conversation", "TalkLastMessage"),
        ("talk_create_conversation", "TalkLastMessage"),
    )

    for tool_name, message_def in expected_tools:
        schema = tools[tool_name].output_schema
        assert schema is not None, f"{tool_name} missing output_schema"

        defs = schema["$defs"]
        assert "TalkParentMessage" in defs
        parent_def = defs["TalkParentMessage"]
        parent_props = parent_def["properties"]
        assert {"reactions", "reactionsSelf"} <= set(parent_props)
        assert "reactions_self" not in parent_props
        assert "parent" not in parent_props
        parent_json = json.dumps(parent_def)
        assert "#/$defs/TalkMessage" not in parent_json
        assert "#/$defs/TalkParentMessage" not in parent_json

        assert "TalkDeletedMessage" in defs
        assert set(defs["TalkDeletedMessage"]["required"]) == {"id", "deleted"}

        assert message_def in defs
        msg_props = defs[message_def]["properties"]
        assert {"reactions", "reactionsSelf", "parent"} <= set(msg_props)
        assert "reactions_self" not in msg_props


async def test_talk_get_messages_wire_payload_matches_schema_and_aliases(
    mocker: Any,
) -> None:
    """talk_get_messages emits compact alias-keyed JSON for plain, reply, and deleted parents."""
    # @require_scopes denies a context-bearing request without a verified token
    # only under login-flow; disable it so the tool runs in the unit harness.
    mocker.patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=mocker.MagicMock(enable_login_flow=False),
    )

    plain = TalkMessage(
        id=101,
        token="abc",
        actorType="users",
        actorId="alice",
        actorDisplayName="Alice",
        timestamp=1700000001,
        messageType="comment",
        message="Original message",
    )
    reply_full = TalkMessage(
        id=102,
        token="abc",
        actorType="users",
        actorId="bob",
        actorDisplayName="Bob",
        timestamp=1700000002,
        messageType="comment",
        message="Replying with reactions",
        reactions={"🎉": 2},
        reactions_self=["🎉"],
        parent=TalkParentMessage(
            id=101,
            token="abc",
            actorType="users",
            actorId="alice",
            actorDisplayName="Alice",
            timestamp=1700000001,
            messageType="comment",
            message="Original message",
            reactions={"👍": 1},
            reactions_self=["👍"],
        ),
    )
    reply_deleted = TalkMessage(
        id=103,
        token="abc",
        actorType="users",
        actorId="carol",
        actorDisplayName="Carol",
        timestamp=1700000003,
        messageType="comment",
        message="Replying to deleted parent",
        parent=TalkDeletedMessage(id=42, deleted=True),
    )

    client = mocker.MagicMock()
    client.talk.get_messages = mocker.AsyncMock(
        return_value=([plain, reply_full, reply_deleted], 101)
    )
    mocker.patch(
        "nextcloud_mcp_server.server.talk.get_client",
        mocker.AsyncMock(return_value=client),
    )

    mcp = NextcloudMCPServer("test")
    configure_talk_tools(mcp)

    result = await mcp.call_tool("talk_get_messages", {"token": "abc"})
    assert isinstance(result, CallToolResult)
    assert result.is_error is False
    assert len(result.content) == 1
    first_block = result.content[0]
    assert isinstance(first_block, TextContent)

    assert "\n" not in first_block.text
    assert '"reactions_self"' not in first_block.text
    wire = json.loads(first_block.text)
    assert wire == result.structured_content

    msg_plain, msg_reply_full, msg_reply_deleted = wire["results"]

    assert msg_plain["reactions"] == {}
    assert msg_plain["reactionsSelf"] == []
    assert msg_plain["parent"] is None
    assert "reactions_self" not in msg_plain

    assert msg_reply_full["reactions"] == {"🎉": 2}
    assert msg_reply_full["reactionsSelf"] == ["🎉"]
    assert "reactions_self" not in msg_reply_full
    embedded_parent = msg_reply_full["parent"]
    assert embedded_parent["id"] == 101
    assert embedded_parent["message"] == "Original message"
    assert embedded_parent["reactions"] == {"👍": 1}
    assert embedded_parent["reactionsSelf"] == ["👍"]
    assert "parent" not in embedded_parent
    assert "reactions_self" not in embedded_parent

    assert msg_reply_deleted["parent"] == {"id": 42, "deleted": True}
    assert msg_reply_deleted["reactions"] == {}
    assert msg_reply_deleted["reactionsSelf"] == []
    assert "reactions_self" not in msg_reply_deleted
