"""Enforce direct package dependencies, including relative and type-only imports."""

import ast
from importlib.util import resolve_name
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1] / "src" / "permits"
ALLOWED: dict[str, set[str]] = {
    "core": set(),
    "db": {"core"},
    "storage": {"core"},
    "fetch": {"core", "db", "storage"},
    "iceberg": {"core", "db", "storage"},
    "connectors": {"core", "fetch"},
    "worker": {"core", "db", "connectors", "fetch"},
    "discovery": {"core", "connectors", "fetch"},
    "requests": {"core", "db", "storage"},
    "checks": {"core", "db", "iceberg", "storage"},
    "cli": {
        "core",
        "db",
        "storage",
        "fetch",
        "iceberg",
        "worker",
        "connectors",
        "discovery",
        "requests",
        "checks",
    },
}

# Pure parsing and type dependencies available to platform and finder code.
PARSING = {
    "__future__",
    "abc",
    "bs4",
    "collections",
    "csv",
    "dataclasses",
    "datetime",
    "decimal",
    "enum",
    "hashlib",
    "html",
    "io",
    "itertools",
    "json",
    "math",
    "pydantic",
    "re",
    "soupsieve",
    "typing",
    "urllib.parse",
    "uuid",
    "xml",
    "zipfile",
}


def imports(source: str, package: str):
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                yield node.lineno, f"{base}.{alias.name}"


def violations(path: Path, source: str) -> list[str]:
    relative = path.relative_to(ROOT)
    package = ".".join(("permits", *relative.parts[:-1]))
    owner = relative.parts[0] if len(relative.parts) > 1 else ""
    errors = []
    if owner and owner not in ALLOWED:
        return [f"{relative}: package has no declared import rules"]
    guarded = owner == "connectors" or relative.parts[:2] == ("discovery", "finders")
    for line, name in imports(source, package):
        top, _, tail = name.partition(".")
        if top == "permits":
            target = tail.partition(".")[0]
            valid = bool(target) and (
                target == owner or target in ALLOWED.get(owner, set())
            )
            if guarded and owner == "discovery":
                valid = target in {"core", "fetch"} or name.startswith(
                    "permits.discovery.finders."
                )
            if guarded and target == "fetch":
                valid = name == "permits.fetch.fetcher.Fetcher" or name.startswith(
                    ("permits.fetch.errors.", "permits.fetch.validators.")
                )
        else:
            valid = not guarded or any(
                name == dep or name.startswith(dep + ".") for dep in PARSING
            )
        if not valid:
            errors.append(f"{relative}:{line}: forbidden import {name}")
    return errors


def test_package_imports():
    errors = [
        message
        for path in sorted(ROOT.rglob("*.py"))
        for message in violations(path, path.read_text(encoding="utf-8"))
    ]
    assert not errors, "\n".join(errors)


@pytest.mark.parametrize(
    "statement",
    [
        "from permits.db import queue",
        "from .. import storage",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from ..worker import runtime",
        "from urllib import request",
        "import httpx",
        "from permits.fetch.fetcher import httpx",
        "from permits.fetch import fetcher",
        "from permits.fetch._body import httpx",
        "import socket",
    ],
)
def test_connector_boundary_rejects_forbidden_imports(statement):
    assert violations(ROOT / "connectors" / "example.py", statement)


def test_connector_can_import_fetcher_and_parse_urls():
    source = (
        "from ..fetch.fetcher import Fetcher\n"
        "from ..fetch.validators import validate_pdf\n"
        "from ..fetch.errors import ShapeError\n"
        "from urllib.parse import urlsplit"
    )
    assert not violations(ROOT / "connectors" / "example.py", source)
