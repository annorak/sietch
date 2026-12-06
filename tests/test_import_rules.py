"""Enforce direct package dependencies, including relative and type-only imports."""

import ast
from importlib.util import resolve_name
from pathlib import Path

import pytest

from permits.discovery.finders import Finder
from permits.discovery.finders.archive import ArchiveFinder
from permits.discovery.finders.catalogs import (
    ArcGISHub,
    ArcGISOnline,
    DataGov,
    SocrataCatalog,
)
from permits.discovery.finders.certificates import CertificateFinder
from permits.discovery.finders.planned import SearchLlmFinder
from permits.discovery.finders.registry import RegistryFinder
from permits.discovery.finders.website import WebsiteCrawlFinder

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
    "ipaddress",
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

# Pure dependencies for values passed between discovery, the Fetcher and Postgres.
CORE_DISCOVERY = {
    "__future__",
    "dataclasses",
    "datetime",
    "decimal",
    "enum",
    "ipaddress",
    "typing",
    "urllib.parse",
    "uuid",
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
    core_discovery = relative.parts == ("core", "discovery.py")
    for line, name in imports(source, package):
        top, _, tail = name.partition(".")
        if top == "permits":
            target = tail.partition(".")[0]
            valid = bool(target) and (
                target == owner or target in ALLOWED.get(owner, set())
            )
            if guarded and owner == "discovery":
                valid = name in {
                    "permits.core.models",
                    "permits.core.discovery",
                } or name.startswith(
                    (
                        "permits.core.models.",
                        "permits.core.discovery.",
                        "permits.discovery.finders.",
                    )
                )
                valid = valid or (
                    relative.parts[-1]
                    in {
                        "__init__.py",
                        "registry.py",
                        "publications.py",
                        "certificates.py",
                        "archive.py",
                    }
                    and name == "permits.core.source_registry.RegistryEntry"
                )
                valid = valid or name == "permits.discovery.fingerprints.match_platform"
            if guarded and target == "fetch":
                valid = name == "permits.fetch.fetcher.Fetcher" or name.startswith(
                    ("permits.fetch.errors.", "permits.fetch.validators.")
                )
            if core_discovery:
                valid = name == "permits.core.models" or name.startswith(
                    "permits.core.models."
                )
        else:
            valid = not guarded or any(
                name == dep or name.startswith(dep + ".") for dep in PARSING
            )
            if core_discovery:
                valid = any(
                    name == dep or name.startswith(dep + ".") for dep in CORE_DISCOVERY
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


@pytest.mark.parametrize(
    "statement",
    [
        "from permits.db import queue",
        "from ... import storage",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from permits.worker import runtime",
        "from urllib import request",
        "import httpx",
        "import boto3",
        "from permits.fetch import fetcher",
        "import permits.storage as raw_store",
        "from permits.discovery import verify",
        "from permits.discovery.fingerprints import load_fingerprints",
        "from permits.db import queue as fetcher",
        "import socket",
    ],
)
def test_finder_boundary_rejects_forbidden_imports(statement):
    assert violations(ROOT / "discovery" / "finders" / "example.py", statement)


def test_finder_can_import_shared_values_fetcher_matching_and_pure_dependencies():
    source = (
        "from permits.core.models import Candidate, Outcome\n"
        "from permits.discovery.finders import Finder, FinderBatch, Record\n"
        "from permits.discovery.finders.matching import IssuerIndex\n"
        "from permits.discovery.fingerprints import match_platform\n"
        "from permits.fetch.fetcher import Fetcher\n"
        "from permits.fetch.errors import ShapeError\n"
        "from collections.abc import Sequence\n"
        "from urllib.parse import urlsplit"
    )
    assert not violations(ROOT / "discovery" / "finders" / "planned.py", source)


@pytest.mark.parametrize(
    "statement",
    [
        "from permits.db import queue",
        "from .. import storage",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from permits.fetch import fetcher",
        "from permits.discovery.finders import Finder",
        "from permits.db.discovery_ladder import DiscoveryLedger",
        "import httpx",
    ],
)
def test_discovery_values_reject_service_imports(statement):
    assert violations(ROOT / "core" / "discovery.py", statement)


def test_discovery_values_can_import_candidate_and_pure_types():
    source = (
        "from dataclasses import dataclass\n"
        "from datetime import date\n"
        "from decimal import Decimal\n"
        "from typing import Literal\n"
        "from uuid import UUID\n"
        "from permits.core.models import Candidate"
    )
    assert not violations(ROOT / "core" / "discovery.py", source)


def test_automated_finders_inherit_template_run():
    finders = (
        RegistryFinder,
        SocrataCatalog,
        ArcGISOnline,
        ArcGISHub,
        DataGov,
        CertificateFinder,
        ArchiveFinder,
        WebsiteCrawlFinder,
        SearchLlmFinder,
    )
    assert all(issubclass(finder, Finder) for finder in finders)
    assert all(finder.run is Finder.run for finder in finders)
