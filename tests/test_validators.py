from io import BytesIO

import pytest

from permits.fetch import validators
from permits.fetch.errors import BlockedError, ShapeError, TemporaryError
from permits.fetch.validators import validate_pdf


def test_pdf_validator_rejects_html():
    with pytest.raises(ShapeError):
        validate_pdf(BytesIO(b"<html>Permit search</html>"))


def test_pdf_validator_accepts_pdf_signature():
    validate_pdf(BytesIO(b"%PDF-1.7\n"))


@pytest.mark.parametrize(
    "markup",
    [
        b"<FORM><INPUT TYPE=PASSWORD></FORM>",
        b'<script src="//www.google.com/recaptcha/api.js"></script>',
        b'<script src="https://www.recaptcha.net/recaptcha/enterprise.js"></script>',
        b'<script src="https://js.hcaptcha.com/1/api.js"></script>',
        b'<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>',
    ],
)
def test_access_rejects_login_or_captcha(markup):
    with pytest.raises(BlockedError):
        validators.validate_access(BytesIO(markup))


def test_access_checks_entire_html_document_even_with_wrong_media_type():
    body = BytesIO(b"<html>" + b" " * 200_000 + b'<input type="password">')
    with pytest.raises(BlockedError):
        validators.validate_access(body, content_type="application/pdf")


def test_access_recognizes_utf16_html_mislabeled_as_pdf():
    body = BytesIO('<html><input type="password"></html>'.encode("utf-16"))
    with pytest.raises(BlockedError):
        validators.validate_access(body, content_type="application/pdf")


def test_access_only_reads_a_prefix_of_a_binary_export():
    body = BytesIO(b"%PDF-1.7\n" + bytes(2_000_000))
    validators.validate_access(body, content_type="application/pdf")
    assert 0 < body.tell() < 2_000_000


@pytest.mark.parametrize(
    "body",
    [
        b"<title>Permit search</title><p>Service unavailable during inspection.</p>",
        b'<!-- <input type="password"> --><script src="https://hcaptcha.com.example.org/x.js"></script>',
        b'<script src="https://www.google.com/maps/api/js"></script>',
        b'{"notes":"example <input type=password>"}',
        b"%PDF-1.7\n<input type=password>",
    ],
)
def test_access_accepts_public_documents(body):
    validators.validate_access(BytesIO(body))


@pytest.mark.parametrize(
    "body",
    [
        b"<html><title>503 Service Unavailable</title></html>",
        b"<h1>Internal Server Error</h1>",
        b"Service temporarily unavailable",
    ],
)
def test_access_classifies_soft_server_errors_as_temporary(body):
    with pytest.raises(TemporaryError):
        validators.validate_access(BytesIO(body))


def test_json_requires_all_named_fields_but_permits_empty_results():
    check = validators.require_json_keys("records", "total")
    check(BytesIO(b'{"records": [], "total": 0}'))
    with pytest.raises(ShapeError, match="total"):
        check(BytesIO(b'{"records": []}'))


@pytest.mark.parametrize("body", [b"{", b"null", b'["records"]', b"\xff"])
def test_json_requires_valid_object(body):
    with pytest.raises(ShapeError):
        validators.require_json_keys("records")(BytesIO(body))


def test_json_checks_late_keys_without_an_unbounded_read():
    class BoundedReader(BytesIO):
        def read(self, size=-1):
            assert 0 <= size <= 128 * 1024, f"unbounded JSON read({size})"
            return super().read(size)

        def readinto(self, buffer):
            assert len(buffer) <= 128 * 1024
            return super().readinto(buffer)

    rows = b'{"id":1,"nested":{"records":false}},' * 20_000
    body = BoundedReader(b'{"items":[' + rows + b'{}],"records":null,"more":false}')
    validators.require_json_keys("records", "more")(body)


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "utf-32"])
def test_json_preserves_unicode_key_names_and_byte_order_marks(encoding):
    body = BytesIO('{"市": true}'.encode(encoding))
    validators.require_json_keys("市")(body)


def test_json_rejects_malformed_tail_after_required_keys():
    with pytest.raises(ShapeError):
        validators.require_json_keys("records")(BytesIO(b'{"records": []} garbage'))


def test_json_requires_top_level_keys_only():
    with pytest.raises(ShapeError, match="records"):
        validators.require_json_keys("records")(BytesIO(b'{"items":[{"records":1}]}'))


def test_valid_empty_object_with_no_required_keys():
    validators.require_json_keys()(BytesIO(b"{}"))


def test_content_type_ignores_case_and_parameters():
    validators.check_content_type("Application/JSON; charset=utf-8", "application/json")


@pytest.mark.parametrize("actual", ["text/html", None])
def test_content_type_rejects_wrong_or_missing_media_type(actual):
    with pytest.raises(ShapeError):
        validators.check_content_type(actual, "application/json")


def test_count_checks_observed_records_against_expected_total():
    validators.check_count(0, 0)
    with pytest.raises(ShapeError, match="3"):
        validators.check_count(2, 3)
