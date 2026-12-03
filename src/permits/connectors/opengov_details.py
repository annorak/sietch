"""Validate explicitly configured OpenGov fields using observed record evidence."""

from dataclasses import dataclass
from datetime import date
from urllib.parse import urljoin, urlsplit

from permits.connectors.opengov_html import (
    Page,
    issue_date,
    record_columns,
    same_origin,
)
from permits.core.models import Params
from permits.fetch.errors import ShapeError


def _label(value: str) -> str:
    return " ".join(value.strip().rstrip(":").casefold().split())


def required_fields(config: Params) -> list[str]:
    fields = config.get("required_fields", [])
    if not isinstance(fields, list) or any(
        not isinstance(name, str) or not name.strip() for name in fields
    ):
        raise ShapeError("OpenGov required_fields must contain nonempty field names")
    names = [str(name) for name in fields]
    if len({_label(name) for name in names}) != len(names):
        raise ShapeError("OpenGov required_fields contains ambiguous names")
    return names


@dataclass(frozen=True)
class DetailNeed:
    record_id: str
    recorded: date
    fields: list[str]


def missing_fields(
    headers: list[str], rows: list[list[str]], required: list[str]
) -> list[DetailNeed]:
    if not required:
        return []
    columns = {_label(name): index for index, name in enumerate(headers)}
    if len(columns) != len(headers):
        raise ShapeError("OpenGov record headers are ambiguous")
    ids, dates = record_columns(headers)
    needs = []
    for row in rows:
        missing = [
            name
            for name in required
            if _label(name) not in columns or not row[columns[_label(name)]].strip()
        ]
        if missing:
            needs.append(
                DetailNeed(row[ids[0]].strip(), issue_date(row[dates[0]]), missing)
            )
    return needs


def detail_links(
    page: Page,
    headers: list[str],
    rows: list[list[str]],
    base: str,
    entry: str,
    wanted: set[str],
) -> dict[str, str]:
    ids, _ = record_columns(headers)
    present = {row[ids[0]].strip() for row in rows} & wanted
    links = {}
    for identity in present:
        targets = {
            urljoin(base, href)
            for href, label, _ in page.links
            if href and label.strip() == identity
        }
        if len(targets) != 1:
            raise ShapeError(
                "OpenGov missing fields require one observed per-record detail link"
            )
        target = targets.pop()
        if not same_origin(target, entry) or urlsplit(target)._replace(
            fragment=""
        ) == urlsplit(base)._replace(fragment=""):
            raise ShapeError(
                "OpenGov record detail link is unsafe or points at the result page"
            )
        links[identity] = target
    return links


def validate_detail(
    page: Page,
    identity_field: str,
    identity: str,
    required: list[str],
    date_field: str,
    recorded: date,
) -> None:
    labels = {
        _label(identity_field),
        _label(date_field),
        *(_label(name) for name in required),
    }
    values: dict[str, set[str]] = {}
    table_values: dict[str, set[str]] = {}

    def add(name: str, value: str) -> None:
        key = _label(name)
        if key in labels:
            table_values.setdefault(key, set()).add(value.strip())

    for table in page.tables:
        table_values = {}
        if not table:
            continue
        header = [_label(cell) for cell in table[0]]
        is_record_table = header.count(_label(identity_field)) == 1 and (
            len(header) == 1
            or any(name in labels - {_label(identity_field)} for name in header)
        )
        if is_record_table:
            index = header.index(_label(identity_field))
            for row in table[1:]:
                if len(row) == len(header) and row[index].strip() == identity:
                    for name, value in zip(table[0], row, strict=True):
                        add(name, value)
        else:
            for row in table:
                if len(row) == 2:
                    add(row[0], row[1])
        if _label(identity_field) in table_values:
            if table_values[_label(identity_field)] != {identity}:
                raise ShapeError(
                    "OpenGov detail identity differs from the requested record"
                )
            for name, candidates in table_values.items():
                values.setdefault(name, set()).update(candidates)
    if values.get(_label(identity_field)) != {identity}:
        raise ShapeError("OpenGov detail identity differs from the requested record")
    for name in required:
        candidates = values.get(_label(name), set())
        if len(candidates) != 1 or not next(iter(candidates)):
            raise ShapeError(f"OpenGov detail is missing an unambiguous {name}")
    dates = values.get(_label(date_field))
    if dates is not None and (
        len(dates) != 1 or issue_date(next(iter(dates))) != recorded
    ):
        raise ShapeError("OpenGov detail date differs from the exported record")
