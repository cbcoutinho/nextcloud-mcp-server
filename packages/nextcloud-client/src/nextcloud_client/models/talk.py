"""Pydantic models for the Nextcloud Talk (spreed) integration."""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

#: The actor sources spreed accepts when adding a participant. A ``Literal``
#: rather than a bare ``str`` so an unsupported source is rejected by the schema
#: -- and appears as an enum in the MCP tool definition -- instead of reaching
#: the server as a bare 400 that names no field.
TalkParticipantSource = Literal[
    "users", "groups", "emails", "circles", "federated_users"
]

#: The room types spreed accepts: 1=one-to-one, 2=group, 3=public. A ``Literal``
#: for the same reason as the source above.
TalkRoomType = Literal[1, 2, 3]

# Domain models


class _TalkMessageBase(BaseModel):
    """Fields shared by chat messages, reply parents, and ``lastMessage``.

    See spreed docs/chat.md for the field definitions. We map only the
    fields that are useful to MCP consumers; spreed returns more.
    """

    # ``populate_by_name=True`` lets us deserialize spreed's ``reactionsSelf``
    # wire key into ``reactions_self`` while still allowing internal callers
    # to construct the model with ``reactions_self=...`` directly.
    model_config = ConfigDict(populate_by_name=True)

    actorType: str
    actorId: str
    actorDisplayName: str
    timestamp: int
    systemMessage: str = ""
    messageType: str
    message: str
    messageParameters: dict[str, Any] = Field(default_factory=dict)
    expirationTimestamp: int | None = None
    referenceId: str | None = None
    markdown: bool | None = None
    # Present when the room's spreed "threads" feature is enabled (OCS
    # capability spreed.features includes "threads"); undocumented in
    # docs/chat.md at the time of writing. threadId is the id of the
    # thread's root message; isThread is True on that root message itself.
    threadId: int | None = None
    isThread: bool | None = None
    reactions: dict[str, int] = Field(
        default_factory=dict,
        description="Emoji -> reaction count on this message.",
    )
    reactions_self: list[str] = Field(
        default_factory=list,
        alias="reactionsSelf",
        description="Emoji the current user reacted to this message with.",
    )

    @field_validator("messageParameters", mode="before")
    @classmethod
    def _coerce_empty_list_params(cls, v: Any) -> Any:
        # spreed serializes an empty parameter map as `[]` (PHP array) rather
        # than `{}`; normalize so pydantic accepts it as a dict.
        if isinstance(v, list) and not v:
            return {}
        return v

    @field_validator("reactions", mode="before")
    @classmethod
    def _coerce_empty_reactions(cls, v: Any) -> Any:
        # Mirrors ``nextcloud_client.talk._reaction_map``: spreed represents
        # "no reactions" as ``{}``, ``[]`` (PHP empty array), or ``null``.
        # Match only those shapes (not ``if not v:``) so ``0``, ``""``,
        # ``False``, and non-empty lists still fail validation.
        if v is None or (isinstance(v, list) and not v):
            return {}
        return v

    @field_validator("reactions_self", mode="before")
    @classmethod
    def _coerce_null_reactions_self(cls, v: Any) -> Any:
        # spreed omits ``reactionsSelf`` or sends ``null`` when the current
        # user has not reacted; normalize ``null`` to an empty list.
        if v is None:
            return []
        return v


class TalkParentMessage(_TalkMessageBase):
    """Embedded ``parent`` message on a reply in a Talk conversation.

    Same shape as :class:`TalkMessage` without a nested ``parent`` field,
    matching spreed ``docs/chat.md`` / ``ResponseDefinitions.php`` where
    replies are nested at most one level deep. Keeping this separate from
    :class:`TalkMessage` keeps the generated JSON Schema acyclic and avoids
    emitting a redundant ``"parent": null`` on every embedded parent.
    """

    id: int
    token: str


class TalkDeletedMessage(BaseModel):
    """Placeholder returned by spreed for a deleted or inaccessible ``parent``.

    When a reply references a parent message that has been permanently
    removed or cannot be exposed to the reader, spreed returns a minimal
    ``{"id": ..., "deleted": true}`` object instead of a full message.
    """

    id: int
    deleted: Literal[True]


class _TalkMessageWithParent(_TalkMessageBase):
    """Fields shared by top-level messages that may reference a ``parent``."""

    # ``union_mode="left_to_right"`` ensures a soft-deleted full parent
    # carrying ``"deleted": true`` (even with laxly-coerced fields) matches
    # ``TalkParentMessage`` before ``TalkDeletedMessage``.
    parent: (
        Annotated[
            TalkParentMessage | TalkDeletedMessage,
            Field(union_mode="left_to_right"),
        ]
        | None
    ) = Field(
        default=None,
        description="Message this message replies to, or a deleted-parent placeholder.",
    )

    @field_validator("parent", mode="before")
    @classmethod
    def _coerce_empty_parent(cls, v: Any) -> Any:
        # spreed serializes an absent object as ``[]`` (PHP empty array);
        # normalize to None.
        if isinstance(v, list) and not v:
            return None
        return v


class TalkMessage(_TalkMessageWithParent):
    """A single chat message in a Talk conversation."""

    id: int
    token: str


class TalkLastMessage(_TalkMessageWithParent):
    """The ``lastMessage`` of a conversation in the room list.

    Same shape as :class:`TalkMessage`, except ``id`` and ``token`` may be
    absent: for a federated conversation spreed returns its cached copy of
    the host's last message, which carries only actor, text, parameters,
    timestamp and type (seen on Talk 25 / Nextcloud 35). Chat history
    messages keep the strict :class:`TalkMessage` contract.
    """

    id: int | None = None
    token: str | None = None


class TalkConversation(BaseModel):
    """A Talk conversation (room).

    See spreed docs/conversation.md for the full field reference. Many
    optional fields are omitted; we keep the ones useful for chat-centric
    flows.
    """

    # ``populate_by_name=True`` lets us deserialize spreed's ``type`` key
    # into the ``room_type`` field while still allowing internal callers
    # to construct the model with ``room_type=...`` directly.
    model_config = ConfigDict(populate_by_name=True)

    id: int
    token: str
    # The spreed JSON wire format uses ``type`` for the room kind, but
    # ``type`` shadows Python's builtin within the class scope, which
    # would silently call this int field if anyone wrote ``type(...)``
    # in a validator or method on this model. Map to ``room_type`` and
    # alias the wire field instead.
    room_type: int = Field(
        alias="type",
        description=(
            "Conversation kind: 1=one-to-one, 2=group, 3=public, "
            "4=changelog, 5=former one-to-one, 6=note-to-self."
        ),
    )
    name: str
    displayName: str
    description: str = ""
    participantType: int | None = None
    unreadMessages: int = 0
    unreadMention: bool = False
    lastActivity: int | None = None
    # spreed returns `0` (not `null`) when the user has not read any
    # message in the room yet — compare to ``None`` explicitly rather
    # than relying on truthiness, since `0` is falsy but valid.
    lastReadMessage: int | None = None
    lastMessage: TalkLastMessage | None = None
    readOnly: int | None = None
    isFavorite: bool | None = None
    notificationLevel: int | None = None
    objectType: str | None = None
    objectId: str | None = None

    @field_validator("lastMessage", mode="before")
    @classmethod
    def _coerce_empty_last_message(cls, v: Any) -> Any:
        # spreed returns `lastMessage: []` (PHP empty array) when there has
        # never been a message in the room; normalize to None.
        if isinstance(v, list) and not v:
            return None
        return v


class TalkParticipant(BaseModel):
    """A participant (attendee) in a Talk conversation."""

    attendeeId: int
    actorType: str
    actorId: str
    displayName: str
    participantType: int
    inCall: int = 0
    lastPing: int = 0
    sessionIds: list[str] = Field(default_factory=list)
    status: str | None = None
    statusIcon: str | None = None
    statusMessage: str | None = None


class TalkReactionActor(BaseModel):
    """One actor's reaction to a chat message."""

    actorType: str
    actorId: str
    actorDisplayName: str = ""
    timestamp: int = 0
