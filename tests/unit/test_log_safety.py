"""The file descriptor (C5) and the one URL sanitiser (C4, C0.4, C0.5)."""

import pytest

from nextcloud_client.log_safety import (
    describe_file,
    sanitize_url,
    sanitize_url_path,
)
from tests.unit._leak_patterns import assert_no_leak

pytestmark = pytest.mark.unit

FILES_TEMPLATE = "/remote.php/dav/files/{user}/{path}"


class TestDescribeFile:
    def test_long_name_with_spaces_and_upper_case_extension(self):
        desc = describe_file(4711, "/Invented Folder/Quarterly report - long title.PDF")
        assert str(desc) == "file_id=4711 ext=pdf"
        assert desc.extra == {"file_id": 4711, "file_ext": "pdf"}
        assert_no_leak(str(desc) + repr(desc.extra), "Invented Folder", "Quarterly")

    def test_name_without_extension(self):
        assert str(describe_file(12, "Invented Folder/README")) == "file_id=12 ext=none"

    def test_dotfile_has_no_extension(self):
        desc = describe_file(13, "/home/.invented-profile")
        assert str(desc) == "file_id=13 ext=none"
        assert desc.extra["file_ext"] is None

    def test_missing_id(self):
        desc = describe_file(None, "invented.pdf")
        assert str(desc) == "file_id=none ext=pdf"
        assert desc.extra == {"file_id": None, "file_ext": "pdf"}

    def test_digit_string_id_and_unusable_extension(self):
        assert str(describe_file("42", "notes.final draft")) == "file_id=42 ext=none"
        assert str(describe_file("not-an-id", "a.txt")) == "file_id=none ext=txt"

    def test_optional_details(self):
        desc = describe_file(
            7,
            "x/Invented.docx",
            doc_type="file",
            size=1024,
            content_type="application/pdf; name=Invented.pdf",
        )
        assert desc.fragment == (
            "file_id=7 ext=docx doc_type=file size=1024 content_type=application/pdf"
        )
        assert desc.extra["content_type"] == "application/pdf"
        assert_no_leak(desc.fragment + repr(desc.extra), "Invented")


class TestSanitizeUrl:
    URL = (
        "https://cloud.example.test:8443/remote.php/dav/files/invented-user-7/"
        "Invented Folder/Sub/Quarterly%20report.pdf?sig=abc#frag"
    )

    def test_files_url_path_is_the_c4_template(self):
        assert sanitize_url_path(self.URL) == FILES_TEMPLATE

    def test_files_url_keeps_scheme_host_and_port(self):
        assert (
            sanitize_url(self.URL) == f"https://cloud.example.test:8443{FILES_TEMPLATE}"
        )

    def test_user_info_is_dropped(self):
        url = "https://bob:secret@cloud.example.test/ocs/v2.php/cloud/user?format=json"
        assert sanitize_url(url) == "https://cloud.example.test/ocs/v2.php/cloud/user"

    def test_non_dav_route_keeps_path_loses_query(self):
        assert (
            sanitize_url("/index.php/apps/notes/api/v1/notes/12?exclude=content")
            == "/index.php/apps/notes/api/v1/notes/12"
        )

    def test_sub_path_prefix_is_kept(self):
        url = "https://h.example.test/nextcloud/remote.php/dav/files/u1/a/b.txt?x=1"
        assert sanitize_url(url) == (
            "https://h.example.test/nextcloud/remote.php/dav/files/{user}/{path}"
        )

    def test_user_root_without_path(self):
        assert sanitize_url_path("/remote.php/dav/files/invented-user-7/") == (
            "/remote.php/dav/files/{user}"
        )
        assert sanitize_url_path("/remote.php/dav/files/") == "/remote.php/dav/files/"

    def test_ipv6_host(self):
        assert (
            sanitize_url("http://[::1]:8080/status.php?x=1")
            == "http://[::1]:8080/status.php"
        )

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            (
                "/remote.php/dav/trashbin/invented-user-7/trash/Invented.pdf.d123?x=1",
                "/remote.php/dav/trashbin/{user}/{path}",
            ),
            (
                "/remote.php/dav/versions/invented-user-7/versions/991?x=1",
                "/remote.php/dav/versions/{user}/{path}",
            ),
            (
                "/remote.php/dav/calendars/invented-user-7/invented-cal/?export=1",
                "/remote.php/dav/calendars/{user}/{path}",
            ),
            (
                "/remote.php/dav/addressbooks/users/invented-user-7/invented-book/x.vcf?a=b",
                "/remote.php/dav/addressbooks/users/{user}/{path}",
            ),
            (
                "/remote.php/dav/photos/invented-user-7/albums/Invented Album/55-pic.jpg?q=1",
                "/remote.php/dav/photos/{user}/{path}",
            ),
        ],
    )
    def test_other_dav_roots(self, url, expected):
        result = sanitize_url(url)
        assert result == expected
        assert_no_leak(result, "invented-user-7", "invented-", "Invented", "?", "x=1")

    @pytest.mark.parametrize(
        "path", ["/remote.php/dav/meta/4711", "/remote.php/dav/systemtags/12"]
    )
    def test_numeric_dav_roots_are_kept(self, path):
        assert sanitize_url(f"{path}?foo=bar") == path
