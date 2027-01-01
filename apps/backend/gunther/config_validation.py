"""Scalar and collection checks shared by the three provider registries."""

import re
from typing import Any
from urllib.parse import urlsplit


def clean_text(value: Any, error_cls: type[Exception], message: str) -> str:
    """Accept optional text without exposing structured values in labels or errors."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise error_cls(message)
    return value.strip()


def clean_http_url(value: Any, what: str, error_cls: type[Exception]) -> str:
    message = f"{what}: use a full address starting with http:// or https://."
    text = clean_text(value, error_cls, message)
    try:
        parts = urlsplit(text)
        # urllib checks the port lazily, including its range.
        host, port = parts.hostname, parts.port
    except ValueError:
        raise error_cls(message) from None
    if (
        parts.scheme not in ("http", "https") or not parts.netloc or not host
        or parts.netloc.endswith(":") or port == 0
    ):
        raise error_cls(message)
    return text.rstrip("/")


def clean_api_key(value: Any, error_cls: type[Exception]) -> str | None:
    if value in (None, ""):
        return None
    message = "API key: paste the key on its own, without spaces."
    text = clean_text(value, error_cls, message)
    if not text or len(text) > 500 or re.search(r"\s", text):
        raise error_cls(message)
    return text


def model_list(
    value: Any, error_cls: type[Exception], defaults: tuple[str, ...] = (),
) -> list[Any]:
    if value is None:
        return list(defaults)
    if not isinstance(value, list):
        raise error_cls("Models must be a list.")
    return value
