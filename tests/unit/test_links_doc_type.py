"""Every linkable row names its type in ``doc_type`` (ADR-035 §5, Deck card #895).

A client that builds links from tool results needs both the row's ``url`` and a
type word for it. These tests pin the word per model, and make a model added to
``_URL_BUILDERS`` without one fail unless it is exempt with a reason.
"""

import pytest
from nextcloud_client.models.deck import (
    DeckAttachment,
    DeckBoard,
    DeckBoardSummary,
    DeckCard,
    DeckCardSummary,
    DeckStack,
)
from pydantic import BaseModel

from nextcloud_mcp_server.links import _URL_BUILDERS
from nextcloud_mcp_server.models.collectives import (
    Collective,
    CreateCollectiveResponse,
    CreatePageResponse,
    PageInfo,
    UpdatePageContentResponse,
)
from nextcloud_mcp_server.models.deck import (
    CardOperationResponse,
    CreateCardResponse,
    DueCardRow,
)
from nextcloud_mcp_server.models.notes import (
    AppendContentResponse,
    CreateNoteResponse,
    Note,
    NoteSearchResult,
    UpdateNoteResponse,
)
from nextcloud_mcp_server.models.webdav import FileInfo
from nextcloud_mcp_server.vector.scanner import INDEXED_DOC_TYPES

pytestmark = pytest.mark.unit

#: The word each model carries, as the cross-repo contract fixes it.
EXPECTED: dict[type[BaseModel], str] = {
    Note: "note",
    NoteSearchResult: "note",
    CreateNoteResponse: "note",
    UpdateNoteResponse: "note",
    AppendContentResponse: "note",
    FileInfo: "file",
    DeckCard: "deck_card",
    DeckCardSummary: "deck_card",
    DueCardRow: "deck_card",
    CreateCardResponse: "deck_card",
    CardOperationResponse: "deck_card",
    PageInfo: "collective_page",
    CreatePageResponse: "collective_page",
    UpdatePageContentResponse: "collective_page",
}

#: Linkable models with no ``doc_type``, each with its reason.
EXEMPT: dict[type[BaseModel], str] = {
    DeckBoard: "a board is a container, not an indexed document",
    DeckBoardSummary: "a board is a container, not an indexed document",
    DeckStack: "a stack is a container, not an indexed document",
    DeckAttachment: "an attachment of a card, not an indexed document",
    Collective: "a collective is a container, not an indexed document",
    CreateCollectiveResponse: "a collective is a container, not an indexed document",
}


def _doc_type_default(model: type[BaseModel]) -> object:
    field = model.model_fields.get("doc_type")
    return None if field is None else field.default


@pytest.mark.parametrize("model", list(EXPECTED), ids=lambda m: m.__name__)
def test_model_declares_its_doc_type(model: type[BaseModel]) -> None:
    assert _doc_type_default(model) == EXPECTED[model]
    # A constant, so the schema advertises the one word and nothing else.
    schema = model.model_json_schema()["properties"]["doc_type"]
    assert schema.get("const", schema.get("enum", [None])[0]) == EXPECTED[model]


def test_every_linkable_model_has_a_doc_type_or_an_exemption() -> None:
    missing = [
        model.__name__
        for model in _URL_BUILDERS
        if model not in EXEMPT and _doc_type_default(model) not in INDEXED_DOC_TYPES
    ]
    assert not missing, (
        f"{missing} are in _URL_BUILDERS without a doc_type from "
        "INDEXED_DOC_TYPES. Declare one (see ADR-035 §5), or add the model to "
        "EXEMPT with a reason."
    )


def test_exempt_models_are_linkable_and_carry_no_doc_type() -> None:
    """Keeps EXEMPT honest: a stale entry would hide a real gap."""
    for model, reason in EXEMPT.items():
        assert reason
        assert model in _URL_BUILDERS, f"{model.__name__} is no longer linkable"
        assert "doc_type" not in model.model_fields, (
            f"{model.__name__} declares doc_type; drop it from EXEMPT"
        )


def test_expected_covers_exactly_the_typed_registry_models() -> None:
    typed = {m for m in _URL_BUILDERS if "doc_type" in m.model_fields}
    assert typed == set(EXPECTED)


def test_doc_type_is_serialised_without_a_browser_base() -> None:
    """A field, not something the link walker stamps in: always present."""
    row = FileInfo(name="a.pdf", path="/a.pdf", is_directory=False)
    assert row.url is None
    assert row.model_dump()["doc_type"] == "file"
    folder = FileInfo(name="Docs", path="/Docs", is_directory=True)
    assert folder.model_dump()["doc_type"] == "file"
