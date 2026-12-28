"""Bundled, bilingual feed presets. Reading the catalog performs no network requests."""

from functools import lru_cache
from pathlib import Path

from pydantic import TypeAdapter

from gunther.feed_adapters import ADAPTERS
from gunther.schemas import FeedCatalogEntryOut

_CATALOG = Path(__file__).with_name("data") / "feeds" / "catalog.json"


@lru_cache(maxsize=1)
def load_catalog() -> tuple[FeedCatalogEntryOut, ...]:
    """Validate the bundled definitions and their adapter settings once per process."""
    entries = TypeAdapter(tuple[FeedCatalogEntryOut, ...]).validate_json(_CATALOG.read_bytes())
    seen = set()
    for entry in entries:
        if not entry.id.strip() or entry.id in seen:
            raise ValueError(f"Missing or duplicate feed catalog ID {entry.id!r}.")
        seen.add(entry.id)
        if entry.requires_bridge != (entry.adapter == "rsshub"):
            raise ValueError(f"Invalid bridge setting for {entry.id}.")
        labels = (
            entry.title, entry.title_zh, entry.publisher, entry.reason,
            entry.description, entry.description_zh,
        )
        if not all(value.strip() for value in labels):
            raise ValueError(f"Missing feed catalog text for {entry.id}.")
        ADAPTERS[entry.adapter].normalize(entry.config)
    return entries


def catalog_by_id(catalog_id: str) -> FeedCatalogEntryOut | None:
    """Look up the stable preset ID without using a localized label for identity."""
    return next((entry for entry in load_catalog() if entry.id == catalog_id), None)
