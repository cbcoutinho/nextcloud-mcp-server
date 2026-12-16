"""Pydantic models for the Nextcloud Talk (spreed) integration."""

from typing import Any, Literal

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
    """Fields shared by chat messages and a conversation's ``lastMessage``.

    See spreed docs/chat.md for the field definitions. We map only the
    fields that are useful to MCP consumers; spreed returns more.
    """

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
        description="Number of reactions per emoji",
    )
    # spreed sets this only when the current user reacted, and never on a
    # conversation's lastMessage (it skips the lookup there for performance),
    # so None means "not reported" rather than "no reactions of mine".
    reactionsSelf: list[str] | None = Field(
        default=None,
        description="Emoji the current user reacted with, when spreed reports it",
    )

    @field_validator("messageParameters", "reactions", mode="before")
    @classmethod
    def _coerce_empty_list_map(cls, v: Any) -> Any:
        # spreed serializes an empty parameter map as `[]` (PHP array) rather
        # than `{}`. Current spreed forces an empty reaction map to `{}`, but
        # `[]` is accepted there too rather than failing a whole page of
        # history on it. Normalize so pydantic accepts either as a dict.
        if isinstance(v, list) and not v:
            return {}
        return v


class TalkParentMessage(_TalkMessageBase):
    """The message a reply answers, as spreed embeds it in ``parent``.

    Same shape as :class:`TalkMessage` minus its own ``parent``: spreed never
    nests parents, so the model stops at one level.
    """

    id: int
    token: str


class TalkDeletedParent(BaseModel):
    """The ``parent`` of a reply whose parent the user can no longer see.

    spreed sends only the id and ``deleted: true`` when the parent message was
    deleted or is not visible to the user (spreed docs/chat.md, "Parent data").
    """

    id: int
    deleted: Literal[True]


class TalkMessage(_TalkMessageBase):
    """A single chat message in a Talk conversation."""

    id: int
    token: str
    # left_to_right: a parent its author deleted is still sent in full, with
    # messageType "comment_deleted" and deleted: true, so it satisfies both
    # shapes. Try the full shape first so its content is kept, and fall back
    # to the stub only when the full shape does not validate -- explicitly,
    # rather than through smart mode's count of fields set.
    parent: TalkParentMessage | TalkDeletedParent | None = Field(
        default=None,
        union_mode="left_to_right",
        description=(
            "The message this one replies to, or a stub with deleted=true "
            "when that message was deleted or is hidden from the user; None "
            "when this message is not a reply"
        ),
    )


class TalkLastMessage(_TalkMessageBase):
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
