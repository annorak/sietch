"""Settings used at process startup."""

from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class Settings:
    """Backfill cutoff shared by planners, discovery, and coverage checks."""

    backfill_as_of: date


def load_settings() -> Settings:
    """Read BACKFILL_AS_OF from the environment using pydantic-settings."""
    raise NotImplementedError
