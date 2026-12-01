"""Inspect response bodies before saving or treating a request as successful."""

from collections.abc import Callable
from typing import BinaryIO

type Validator = Callable[[BinaryIO], None]


def validate_pdf(body: BinaryIO) -> None:
    """Require the PDF signature and raise ShapeError for mismatched bytes."""
    raise NotImplementedError


def require_json_keys(*keys: str) -> Validator:
    """Build a validator for the fields required by a platform response."""
    raise NotImplementedError


def validate_access(body: BinaryIO) -> None:
    """Recognize login, CAPTCHA and soft error pages even when HTTP reports success."""
    raise NotImplementedError
