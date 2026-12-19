"""Unit tests for SAR export redaction (ADR-040). Synthetic names only."""

from types import SimpleNamespace

import nextcloud_mcp_sar as sar_plugin
import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from nextcloud_mcp_sar import SarSettings, sar_available
from nextcloud_mcp_sar.redaction import (
    _NOT_NAMES,
    Redactor,
    counts,
    detect_entities,
)
from nextcloud_mcp_sar.redaction import settings as ner_config
from nextcloud_mcp_sar.redaction.settings import NerSettings, ner_endpoint

pytestmark = pytest.mark.unit


def test_keeps_subject_and_redacts_third_party():
    r = Redactor({"Jane Doe", "Karen Smith"}, keep=["Jane Doe"])
    assert r.redact("Jane Doe met Karen Smith.") == "Jane Doe met [PERSON_1]."


def test_roles_detected_as_people_are_not_names():
    # The model tags "student" in a query and "Father" in a contact list as
    # people; as name forms they would be redacted wherever the word occurs.
    r = Redactor({"student", "Father", "Mrs Mother", "Tom Father"})
    assert (
        r.redact("Student Record. Father: Tom Father. The student's mother.")
        == "Student Record. Father: [PERSON_1]. The student's mother."
    )


def test_job_title_detected_as_person_is_not_split_into_words():
    # "Academic Mentor" tagged as a person must not make "academic" a name.
    r = Redactor({"Academic Mentor", "Father Brown"})
    assert (
        r.redact("Academic Mentor: Brown. 2024 Academic Year. Father Brown said.")
        == "[PERSON_1]: Brown. 2024 Academic Year. [PERSON_2] said."
    )


def test_propagates_and_expands_tokens():
    # NER saw "Karen Smith" once; the bare surname and a case variant elsewhere
    # are redacted too, as the same person: the token belongs to no one else.
    r = Redactor({"Karen Smith"})
    assert (
        r.redact("Karen Smith wrote. Later SMITH replied; Karen agreed.")
        == "[PERSON_1] wrote. Later [PERSON_1] replied; [PERSON_1] agreed."
    )


def test_token_shared_by_two_third_parties_keeps_its_own_number():
    # "Smith" could be either person, so it is redacted without being
    # attributed to one of them.
    r = Redactor({"Karen Smith", "Tom Smith"})
    assert r.redact("Karen Smith, Tom Smith; Smith") == (
        "[PERSON_1], [PERSON_2]; [PERSON_3]"
    )


def test_numbering_is_consistent_across_calls():
    r = Redactor({"Karen Smith", "Tom Brown"})
    assert r.redact("Tom Brown and Karen Smith") == "[PERSON_1] and [PERSON_2]"
    assert r.redact("letter from Karen Smith") == "letter from [PERSON_2]"


def test_matches_across_line_breaks_and_filename_separators():
    r = Redactor({"Karen Smith"})
    assert r.redact("signed Karen\nSmith") == "signed [PERSON_1]"
    assert r.redact("/HR/KAREN_SMITH.pdf") == "/HR/[PERSON_1].pdf"


def test_hyphenated_name_is_one_person():
    r = Redactor({"Anna Smith-Jones"})
    assert r.redact("Anna Smith-Jones") == "[PERSON_1]"


def test_does_not_match_inside_words():
    r = Redactor({"Ann Lee"})
    assert r.redact("Annual leave for Ann") == "Annual leave for [PERSON_1]"


def test_kept_name_is_not_token_expanded():
    r = Redactor({"Jane Doe"}, keep=["Jane Doe"])
    assert r.redact("Dear Jane, re Jane Doe") == "Dear Jane, re Jane Doe"


def test_shared_token_with_third_party_is_redacted():
    # "Doe" is a token of a third party's name, so a bare "Doe" is ambiguous
    # and redacted unless the caller lists it as an alias of the subject.
    r = Redactor({"Jane Doe", "John Doe"}, keep=["Jane Doe"])
    assert (
        r.redact("Jane Doe and John Doe; Doe") == "Jane Doe and [PERSON_1]; [PERSON_2]"
    )
    r = Redactor({"Jane Doe", "John Doe"}, keep=["Jane Doe", "Doe"])
    assert r.redact("Doe") == "Doe"


def test_subject_detected_with_a_title_or_first_name_alone_is_kept():
    # The model tags "Mr Jane Doe" in an address block and "Jane" alone in a
    # salutation. Both are the subject; neither may become a placeholder.
    r = Redactor({"Mr Jane Doe", "Jane", "Mr Sam Roe", "Sam"}, keep=["Jane Doe"])
    text = "Mr Jane Doe\nDear Jane\nSigned Mr Sam Roe. Regards, Sam"
    assert r.redact(text) == (
        "Mr Jane Doe\nDear Jane\nSigned [PERSON_1]. Regards, [PERSON_1]"
    )


def test_subject_form_sharing_a_word_with_a_third_party_is_redacted():
    # "Doe" alone could be the subject or "John Doe": it stays redacted, while
    # the title-led full name is still the subject.
    r = Redactor({"Mr Jane Doe", "Doe", "John Doe"}, keep=["Jane Doe"])
    assert r.redact("Mr Jane Doe; Doe; John Doe") == (
        "Mr Jane Doe; [PERSON_1]; [PERSON_2]"
    )


def test_a_kept_name_with_a_title_is_the_whole_name():
    # keep holds "Mr Jane Doe"; the model tags "Jane Doe" and "Ms Jane Doe".
    r = Redactor({"Jane Doe", "Ms Jane Doe", "John Doe"}, keep=["Mr Jane Doe"])
    assert r.redact("Jane Doe; Ms Jane Doe; John Doe") == (
        "Jane Doe; Ms Jane Doe; [PERSON_1]"
    )


def test_a_kept_address_does_not_make_a_third_party_the_subject():
    # "Jane" is a word of the subject's kept address, not of their name.
    r = Redactor({"Jane"}, keep=["Sam Roe", "12 Jane Street"])
    assert r.redact("Jane called") == "[PERSON_1] called"


# Titles and role words change how a name is treated; keep them out.
_WORD = st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=3, max_size=8).filter(
    lambda w: w not in _NOT_NAMES
)


@given(
    first=_WORD,
    last=_WORD,
    title=st.sampled_from(["", "Mr ", "Ms ", "Dr "]),
    others=st.lists(st.tuples(_WORD, _WORD), max_size=3),
)
@example(first="jane", last="doe", title="Mr ", others=[("sam", "roe")])
def test_subject_forms_survive_when_no_third_party_shares_a_word(
    first, last, title, others
):
    subject = {first, last}
    others = [(a, b) for a, b in others if not {a, b} & subject]
    names = {f"{title}{first} {last}", first, *(f"{a} {b}" for a, b in others)}
    r = Redactor(names, keep=[f"{first} {last}"])
    text = f"{title}{first} {last}; Dear {first}"
    assert r.redact(text) == text


def test_honorifics_and_short_tokens_are_not_expanded():
    r = Redactor({"Mrs Al Green"})
    assert r.redact("Mrs Al Green; Mrs Lee; Al") == "[PERSON_1]; Mrs Lee; Al"
    r = Redactor({"Rev Tom Brown"})
    assert r.redact("the Rev spoke; Brown left") == "the Rev spoke; [PERSON_1] left"


def test_name_detected_with_a_title_recurring_without_it_is_one_placeholder():
    r = Redactor({"Rev Tom Brown"})
    redacted = r.redact("Rev Tom Brown will officiate. Tom Brown has served 20 years.")
    assert redacted.count("[PERSON_") == 2  # not three: "Tom Brown" is one span
    assert "Tom" not in redacted and "Brown" not in redacted


def test_title_free_phrase_shares_the_full_names_number():
    r = Redactor({"Rev Tom Brown"})
    assert r.redact("Rev Tom Brown spoke. Tom Brown left. Brown sat.") == (
        "[PERSON_1] spoke. [PERSON_1] left. [PERSON_1] sat."
    )


def test_keep_alias_with_initial():
    r = Redactor({"J. Doe"}, keep=["J. Doe"])
    assert r.redact("J. Doe and J Doe") == "J. Doe and J Doe"


def test_no_names_is_identity():
    assert Redactor(set()).redact("nothing here") == "nothing here"
    assert Redactor({"X Y"}).redact(None) is None


def _sar(monkeypatch, **values) -> None:
    monkeypatch.setattr(sar_plugin, "sar_settings", lambda: SarSettings(**values))


@pytest.mark.parametrize("enabled", [True, False])
def test_sar_available_is_opt_in(monkeypatch, enabled):
    """Everything SAR needs is there; it is served only if the deployment asked."""
    _sar(monkeypatch, sar_enabled=enabled)
    settings = SimpleNamespace(vector_sync_enabled=True, embedding_gateway_url="g")
    assert sar_available(settings) is enabled


@pytest.mark.parametrize("vector_sync,gateway", [(False, "https://gw"), (True, None)])
def test_sar_enabled_without_what_it_needs_fails(monkeypatch, vector_sync, gateway):
    """Opting in without the index or the gateway fails startup rather than
    silently advertising nothing."""
    _sar(monkeypatch, sar_enabled=True)
    settings = SimpleNamespace(
        vector_sync_enabled=vector_sync, embedding_gateway_url=gateway
    )
    with pytest.raises(ValueError, match="SAR_ENABLED requires"):
        sar_available(settings)


def test_settings_read_env_and_validate(monkeypatch):
    sar_plugin.sar_settings.cache_clear()
    ner_config.ner_settings.cache_clear()
    monkeypatch.setenv("SAR_ENABLED", "true")
    monkeypatch.setenv("NER_BATCH_SIZE", "32")
    try:
        assert sar_plugin.sar_settings().sar_enabled is True
        ner = ner_config.ner_settings()
        assert ner.ner_batch_size == 32
        assert ner.ner_threshold == pytest.approx(0.5)
    finally:
        sar_plugin.sar_settings.cache_clear()
        ner_config.ner_settings.cache_clear()


def test_empty_env_vars_count_as_unset(monkeypatch):
    """A bare ``SAR_ENABLED=`` / ``NER_THRESHOLD=`` from a compose passthrough
    falls back to the default instead of failing validation."""
    sar_plugin.sar_settings.cache_clear()
    ner_config.ner_settings.cache_clear()
    monkeypatch.setenv("SAR_ENABLED", "")
    monkeypatch.setenv("NER_THRESHOLD", "")
    try:
        assert sar_plugin.sar_settings().sar_enabled is False
        assert ner_config.ner_settings().ner_threshold == pytest.approx(0.5)
    finally:
        sar_plugin.sar_settings.cache_clear()
        ner_config.ner_settings.cache_clear()


def test_sar_is_off_by_default(monkeypatch):
    monkeypatch.delenv("SAR_ENABLED", raising=False)
    sar_plugin.sar_settings.cache_clear()
    try:
        assert sar_plugin.sar_settings().sar_enabled is False
    finally:
        sar_plugin.sar_settings.cache_clear()


def test_emails_phones_and_ni_numbers_are_redacted_except_the_subjects():
    r = Redactor(
        set(),
        keep=["jane.doe@example.org", "+44 7700 900111", "AB 12 34 56 C"],
    )
    text = (
        "From jane.doe@example.org to karen.smith@example.org; "
        "call 07700 900111 or 07700 900222; NI AB123456C, CE 12 34 56 D."
    )
    assert r.redact(text) == (
        "From jane.doe@example.org to [EMAIL_1]; "
        "call 07700 900111 or [PHONE_1]; NI AB123456C, [NI_1]."
    )


def test_dates_and_short_numbers_are_not_phones():
    r = Redactor(set())
    text = "On 01-02-2021 14:30, ref 0123 45, amount 1000000."
    assert r.redact(text) == text


def test_invalid_ni_prefix_is_not_redacted():
    assert Redactor(set()).redact("GB123456A") == "GB123456A"


def test_email_is_one_placeholder_not_a_name():
    r = Redactor({"Karen Smith"})
    assert r.redact("karen.smith@example.org") == "[EMAIL_1]"


def test_seen_counts_per_call():
    r = Redactor({"Karen Smith", "Tom Brown"})
    first: set = set()
    r.redact("Karen Smith, karen@example.org", first)
    second: set = set()
    r.redact("Tom Brown and Karen Smith", second)
    assert counts(first) == {"PERSON": 1, "EMAIL": 1}
    assert counts(second) == {"PERSON": 2}
    # Numbering is archive-wide: Karen is [PERSON_1] in both.
    assert r.redact("Karen Smith") == "[PERSON_1]"


def test_found_lists_each_replaced_surface_with_its_label_and_key():
    r = Redactor({"Karen Smith"}, addresses={"1 Example Street"})
    found: list = []
    r.redact(
        "Karen Smith (karen@example.org, 07700 900123) of 1 Example Street; Smith",
        found=found,
    )
    assert found == [
        ("EMAIL", "karen@example.org", "karen@example.org"),
        ("ADDRESS", "1 example street", "1 Example Street"),
        ("PHONE", "07700900123", "07700 900123"),
        ("PERSON", "karen smith", "Karen Smith"),
        # A bare token is attributed to the full name it belongs to.
        ("PERSON", "karen smith", "Smith"),
    ]


def test_found_stays_empty_when_nothing_is_replaced():
    found: list = []
    assert Redactor({"Karen Smith"}).redact("", found=found) == ""
    Redactor({"Karen Smith"}).redact("nothing personal here", found=found)
    assert found == []


_NAMES = ["Karen Smith", "Tom Brown"]


@given(
    st.lists(
        st.one_of(
            st.sampled_from(
                [*_NAMES, "karen.smith@example.org", "07700 900123", "SW1A 1AA"]
            ),
            st.text(max_size=12),
        ),
        max_size=8,
    ).map(" ".join)
)
@example("KAREN_SMITH and tom\nbrown")
def test_every_found_surface_is_text_from_the_input(text):
    """The viewer searches the page for each surface, so it must be verbatim."""
    found: list = []
    Redactor(_NAMES).redact(text, found=found)
    assert all(surface and surface in text for _, _, surface in found)


def test_ner_endpoint_normalises_v1_suffix():
    assert ner_endpoint(SimpleNamespace(embedding_gateway_url="https://gw/")) == (
        "https://gw/v1/ner"
    )
    assert ner_endpoint(SimpleNamespace(embedding_gateway_url="https://gw/v1")) == (
        "https://gw/v1/ner"
    )


async def test_detect_entities_windows_long_text_and_splits_labels(mocker):
    client = mocker.AsyncMock()
    client.detect.return_value = [
        {("person", "Karen Smith")},
        {("person", "Tom Brown"), ("address", "14 Mill Lane")},
        set(),
    ]
    names, addresses = await detect_entities(client, ["x" * 2500, "", "short"])
    sent, labels = client.detect.call_args.args
    assert len(sent) == 3  # 2 windows + "short"; the empty text is skipped
    assert labels == ("person", "address")
    assert names == {"Karen Smith", "Tom Brown"}
    assert addresses == {"14 Mill Lane"}


def test_address_is_redacted_wherever_it_occurs_across_line_breaks():
    r = Redactor(set(), addresses={"14 Mill Lane, Harbourvale"})

    assert r.redact(
        "Lives at 14 Mill Lane,\nHarbourvale. Also 14 mill lane harbourvale."
    ) == ("Lives at [ADDRESS_1]. Also [ADDRESS_1].")


def test_address_words_are_not_expanded_and_one_word_addresses_ignored():
    r = Redactor(set(), addresses={"14 Mill Lane", "Harbourvale"})

    assert (
        r.redact("Mill Lane School in Harbourvale") == "Mill Lane School in Harbourvale"
    )


def test_standalone_postcodes_are_redacted_but_the_subjects_kept():
    r = Redactor(set(), keep=["Jane Doe", "3 Oak Road, XK1 1AA"])

    assert r.redact("XA9 8QT and XA98QT, not XK1 1AA or xa9 8qt") == (
        "[ADDRESS_1] and [ADDRESS_1], not XK1 1AA or xa9 8qt"
    )


def test_a_fragment_of_the_subjects_address_is_kept():
    r = Redactor(
        set(),
        keep=["3 Oak Road, Harbourvale, XK1 1AA"],
        addresses={"3 Oak Road", "Oak Road, Harbourvale", "13 Oak Road"},
    )

    assert r.redact("3 Oak Road; 13 Oak Road") == "3 Oak Road; [ADDRESS_1]"


def test_a_street_without_the_subjects_house_number_is_redacted():
    """ "Oak Road, Harbourvale" is inside the subject's address as text, but
    without the house number it may be a neighbour's: it is not kept."""
    r = Redactor(
        set(),
        keep=["3 Oak Road, Harbourvale, XK1 1AA"],
        addresses={"Oak Road, Harbourvale"},
    )

    assert r.redact("The neighbour at Oak Road, Harbourvale called.") == (
        "The neighbour at [ADDRESS_1] called."
    )


@pytest.mark.parametrize(
    "field", ["ner_threshold", "ner_batch_size", "ner_timeout_seconds"]
)
def test_settings_validate_ner(field):
    with pytest.raises(ValueError, match=field):
        NerSettings.model_validate({field: 0})


async def test_get_ner_client_targets_gateway_and_is_cached(monkeypatch):
    from nextcloud_mcp_sar import redaction

    redaction._reset_ner_state()
    monkeypatch.setattr(
        redaction,
        "ner_settings",
        lambda: NerSettings(
            ner_model="local/m",
            ner_timeout_seconds=5,
            ner_threshold=0.3,
            ner_batch_size=4,
        ),
    )
    settings = SimpleNamespace(
        embedding_gateway_url="https://gw",
        embedding_gateway_client_id=None,
        embedding_gateway_token_file=None,
    )
    try:
        client = await redaction.get_ner_client(settings)
        assert client._url == "https://gw/v1/ner"
        assert client.model == "local/m"
        assert client._threshold == 0.3
        assert client._batch_size == 4
        assert await redaction.get_ner_client(settings) is client
    finally:
        redaction._reset_ner_state()


@pytest.mark.parametrize("mark", ["\u200b", "\u200b\u200b", " \u202d", "\u200e \u200e"])
def test_invisible_characters_hide_nothing(mark):
    text = f"Karen{mark}Smith, 07700{mark}900123, AB{mark}12 34 56 C"
    out = Redactor({"Karen Smith"}).redact(text)
    assert out == "[PERSON_1], [PHONE_1], [NI_1]"


def test_a_joiner_inside_a_name_hides_nothing():
    assert Redactor({"Karen Smith"}).redact("Karen Smi\u00adth") == "[PERSON_1]"


def test_a_pronoun_detected_as_a_person_is_not_a_name():
    redactor = Redactor({"her", "She", "Mr He", "Mrs Her"})
    text = "She saw her mother. Mr He and Mrs Her came."
    assert redactor.redact(text) == (
        "She saw her mother. [PERSON_1] and [PERSON_2] came."
    )


def test_a_couple_is_redacted_without_redacting_and():
    # "and" joins the couple; as a token it would redact every "and" in the
    # archive. The phrase and the bare surname are one person.
    r = Redactor({"Mr and Mrs Hollis"})
    assert r.redact("Mr and Mrs Hollis came and went. Hollis left.") == (
        "[PERSON_1] came and went. [PERSON_1] left."
    )


def test_a_couple_with_first_names_still_expands_each_name():
    r = Redactor({"Anna and Peter Hollis"})
    text = "Anna wrote; Peter called. Hollis and Anna met. Bread and jam."
    assert r.redact(text) == (
        "[PERSON_1] wrote; [PERSON_1] called. [PERSON_1] and [PERSON_1] met."
        " Bread and jam."
    )


def test_only_connectives_and_titles_add_no_names():
    r = Redactor({"Mr and Mrs", "and", "The Student"})
    text = "Dear Mr and Mrs, bread and butter. The student came."
    assert r.redact(text) == text


def test_a_couple_sharing_the_subject_surname_is_not_the_subject():
    # The couple's words include "and", so they are never a subset of the kept
    # name: "Mr and Mrs Doe" is redacted, and a bare "Doe" stays ambiguous.
    r = Redactor({"Jane Doe", "Mr and Mrs Doe"}, keep=["Jane Doe"])
    assert r.redact("Jane Doe met Mr and Mrs Doe and Doe.") == (
        "Jane Doe met [PERSON_1] and [PERSON_2]."
    )


def test_the_in_a_detection_is_not_redacted_elsewhere():
    r = Redactor({"The Hollis Twins"})
    assert r.redact("The Hollis Twins came. The end; the rest.") == (
        "[PERSON_1] came. The end; the rest."
    )
