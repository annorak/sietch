"""Reviewed records-law configuration and weekday-based follow-up dates.

Operational business-day arithmetic excludes weekends only. Federal statutory
dates also exclude observed federal holidays. Review local holidays, receipt
rules, extensions and agency-specific deadlines before filing.
"""

from datetime import date, timedelta
from functools import cache
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    model_validator,
)

from permits.core.yaml import parse_yaml

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
DEFAULT_LAWS_PATH = Path("config/records_laws.yaml")


class RecordsLaw(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    statute_name: Text
    citation: Text
    review_status: Literal["todo", "reviewed"]
    response_days: Annotated[int, Field(ge=0)] | None
    response_day_type: Literal["business", "calendar", "none", "unknown"]
    business_day_calendar: Literal["weekdays", "us_federal"] = "weekdays"
    appeal_path: Text
    residency_rule: Text
    fee_notes: Text
    source_url: Text

    @model_validator(mode="after")
    def validate_deadline(self) -> Self:
        has_days = self.response_day_type in {"business", "calendar"}
        if has_days != (self.response_days is not None):
            raise ValueError(
                "Fixed deadlines require response_days; none/unknown forbid it"
            )
        if self.review_status == "reviewed" and self.response_day_type == "unknown":
            raise ValueError("Reviewed laws must specify a deadline or explicitly none")
        if self.review_status == "todo" and self.response_day_type != "unknown":
            raise ValueError("TODO laws must keep the deadline unknown until reviewed")
        legal_text = (
            self.statute_name,
            self.citation,
            self.appeal_path,
            self.residency_rule,
            self.fee_notes,
            self.source_url,
        )
        if self.review_status == "reviewed" and any(
            "TODO" in value.upper() for value in legal_text
        ):
            raise ValueError("Reviewed laws cannot contain TODO legal fields")
        return self


def load_laws(path: Path | None = None) -> dict[str, RecordsLaw]:
    """Load jurisdiction codes mapped to validated law entries, rejecting duplicate keys."""
    entries = TypeAdapter(dict[str, RecordsLaw | Literal["TODO"]]).validate_python(
        parse_yaml((path or DEFAULT_LAWS_PATH).read_bytes())
    )
    return {
        code: entry
        if isinstance(entry, RecordsLaw)
        else RecordsLaw(
            statute_name=f"TODO: verify {code} public records statute",
            citation="TODO: statutory citation",
            review_status="todo",
            response_days=None,
            response_day_type="unknown",
            appeal_path="TODO: appeal path",
            residency_rule="TODO: residency rule",
            fee_notes="TODO: fee notes",
            source_url="TODO: official statute",
        )
        for code, entry in entries.items()
    }


def lookup_law(jurisdiction: str, path: Path | None = None) -> RecordsLaw:
    """Return a configured state/US entry; unknown jurisdictions fail visibly."""
    laws = load_laws(path)
    code = jurisdiction.upper()
    if code not in laws:
        raise ValueError(
            f"No records law configured for {code}; add a reviewed entry or explicit TODO"
        )
    return laws[code]


def add_business_days(start: date, days: int, *, federal: bool = False) -> date:
    """Count days after the start, optionally excluding federal observed holidays."""
    if days < 0:
        raise ValueError("days must be nonnegative")
    current = start
    remaining = days
    while remaining:
        current += timedelta(days=1)
        if current.weekday() >= 5:
            continue
        if federal and current in _federal_holidays(current.year):
            continue
        remaining -= 1
    return current


@cache
def _federal_holidays(year: int) -> frozenset[date]:
    """Nationwide observed holidays under 5 USC 6103 and the OPM schedule.

    Inauguration Day applies only to certain DC-area employees and is not a
    nationwide holiday. Agency closures and extensions require coordinator review.
    """
    fixed = [(1, 1), (7, 4), (11, 11), (12, 25)]
    if year >= 2021:
        fixed.append((6, 19))
    holidays = set()
    # A Saturday New Year's Day is observed the preceding Friday.
    year_end = date(year, 12, 31)
    if year_end.weekday() == 4:
        holidays.add(year_end)
    for month, day in fixed:
        holiday = date(year, month, day)
        offset = -1 if holiday.weekday() == 5 else 1 if holiday.weekday() == 6 else 0
        holidays.add(holiday + timedelta(days=offset))
    # month, weekday (Monday=0), occurrence; Memorial Day is the last Monday.
    floating = [(2, 0, 3), (5, 0, 5), (9, 0, 1), (10, 0, 2), (11, 3, 4)]
    if year >= 1986:
        floating.append((1, 0, 3))
    for month, weekday, occurrence in floating:
        first = date(year, month, 1)
        holiday = first + timedelta(
            days=(weekday - first.weekday()) % 7 + 7 * (occurrence - 1)
        )
        if holiday.month != month:
            holiday -= timedelta(days=7)
        holidays.add(holiday)
    return frozenset(holidays)


def filing_dates(filed_at: date, law: RecordsLaw) -> tuple[date | None, date]:
    """Return response due date and first follow-up; refuse unreviewed deadlines."""
    if law.review_status != "reviewed":
        raise ValueError(
            "TODO: review this jurisdiction's law before recording filing dates"
        )
    if law.response_day_type == "none":
        return None, add_business_days(filed_at, 10)
    assert law.response_days is not None
    if law.response_day_type == "calendar":
        due_at = filed_at + timedelta(days=law.response_days)
    else:
        due_at = add_business_days(
            filed_at,
            law.response_days,
            federal=law.business_day_calendar == "us_federal",
        )
    return due_at, add_business_days(due_at, 2)
