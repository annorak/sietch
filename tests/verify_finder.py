#!/usr/bin/env python3
"""Verify a finder against offline fixtures and the local Postgres test service."""

import argparse
import sys
from collections import defaultdict
from pathlib import Path

import pytest

from permits.core.models import BuiltinFinder

TESTS = Path(__file__).resolve().parent
REGISTRY = BuiltinFinder.REGISTRY.value
CATALOGS = tuple(
    f.value
    for f in (
        BuiltinFinder.SOCRATA,
        BuiltinFinder.ARCGIS_ONLINE,
        BuiltinFinder.ARCGIS_HUB,
        BuiltinFinder.DATA_GOV,
    )
)
PROVIDERS = {
    BuiltinFinder.CERTIFICATES.value: "test_certificate_finder.py",
    BuiltinFinder.COMMON_CRAWL.value: "test_archive_finder.py",
    BuiltinFinder.WEBSITE.value: "test_website_finder.py",
    BuiltinFinder.SEARCH.value: "test_search_finder.py",
}
GROUPS = {
    "F1": (REGISTRY,),
    "F2": CATALOGS,
    "F3a": (BuiltinFinder.CERTIFICATES.value,),
    "F3b": (BuiltinFinder.COMMON_CRAWL.value,),
    "F4": (BuiltinFinder.WEBSITE.value,),
    "F5": (BuiltinFinder.SEARCH.value,),
}
CHECKS = {
    "fixtures": "Offline fixtures",
    "imports": "Fetcher-only imports",
    "raw": "Raw bytes and provenance",
    "requests": "Request cap",
    "dollars": "Dollar cap",
    "worker": "Worker budget enforcement",
    "matching": "Issuer and platform matching",
    "robots": "Robots policy",
    "dedupe": "Candidate deduplication",
}


def block_external_sockets(attempts):
    def audit(event, args):
        if event in {"socket.connect", "socket.sendto", "socket.sendmsg"}:
            address = args[1]
        elif event == "socket.getaddrinfo":
            address = args[:2]
        elif event in {"socket.gethostbyname", "socket.gethostbyaddr"}:
            address = args
        else:
            return
        if address == ("127.0.0.1", 5432):
            return
        message = f"Offline finder suite blocked {event} to {address!r}"
        attempts.append(message)
        raise OSError(message)

    sys.addaudithook(audit)


class FinderReport:
    def __init__(self, names):
        self.names = names
        self.cases = defaultdict(set)
        self.phases = defaultdict(set)
        self.matching = {}
        self.collected = True
        self.provider_fixtures = set()

    def pytest_generate_tests(self, metafunc):
        if "finder_name" in metafunc.fixturenames:
            metafunc.parametrize("finder_name", self.names)

    def pytest_collectreport(self, report):
        if not report.passed:
            self.collected = False

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, config, items):
        selected, deselected = [], []
        for item in items:
            params = item.callspec.params if hasattr(item, "callspec") else {}
            check = item.get_closest_marker("finder_check")
            fixture = item.get_closest_marker("finder_fixture")
            key = "fixtures"
            if check:
                (key,) = check.args
                names = (
                    (params["name"],)
                    if key == "worker"
                    else (
                        (params["finder_name"],)
                        if "finder_name" in params
                        else fixture.args
                    )
                )
            elif item.path.name == "test_registry_finder.py":
                names = (REGISTRY,)
            elif fixture:
                names = fixture.args
            elif item.path.name in PROVIDERS.values():
                names = tuple(
                    name for name, path in PROVIDERS.items() if path == item.path.name
                )
            elif "key" in params:
                names = tuple(
                    name
                    for name, page in item.module.CATALOG_PAGES.items()
                    if page == params["key"]
                )
            else:
                names = CATALOGS
            targets = set(self.names).intersection(names)
            if not targets:
                deselected.append(item)
                continue
            selected.append(item)
            for name in targets:
                self.cases[name, key].add(item.nodeid)
                if key == "fixtures" and len(names) == 1:
                    self.provider_fixtures.add(name)
        items[:] = selected
        config.hook.pytest_deselected(items=deselected)

    def pytest_runtest_logreport(self, report):
        if report.passed and not hasattr(report, "wasxfail"):
            self.phases[report.nodeid].add(report.when)
        for key, value in report.user_properties:
            if key == "matching":
                self.matching[report.nodeid] = value

    def print_tables(self, attempts):
        ok = self.collected and not attempts
        for name in self.names:
            print(f"\n{name}\n{'Check':<29} Result  Evidence")
            for key, label in CHECKS.items():
                cases = self.cases[name, key]
                passed = sum(
                    self.phases[node] == {"setup", "call", "teardown"} for node in cases
                )
                complete = bool(cases) and passed == len(cases)
                detail = (
                    f"{passed}/{len(cases)} passed" if cases else "no tests collected"
                )
                if key == "fixtures":
                    complete &= (
                        self.collected
                        and not attempts
                        and name in self.provider_fixtures
                    )
                    if name not in self.provider_fixtures:
                        detail += " (missing finder-specific fixtures)"
                    if not self.collected:
                        detail += " (collection failed)"
                    if attempts:
                        detail += f" ({attempts[0]})"
                elif key == "matching":
                    detail = (
                        " ".join(
                            self.matching[node]
                            for node in sorted(cases)
                            if node in self.matching
                        )
                        or detail
                    )
                elif (
                    complete
                    and name == REGISTRY
                    and key in {"raw", "requests", "dollars"}
                ):
                    detail += " (local registry, zero sends and zero spend)"
                elif complete and key == "robots":
                    from permits.fetch.policy import policy_for_platform

                    detail += f" ({policy_for_platform(name)})"
                ok &= complete
                print(f"{label:<29} {'PASS' if complete else 'FAIL':<6}  {detail}")
        return ok


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("finder", choices=[*GROUPS, *(f.value for f in BuiltinFinder)])
    selected = parser.parse_args().finder
    names = GROUPS.get(selected, (selected,))
    report = FinderReport(names)
    files = [
        "finder_checks.py",
        "test_finder_run.py::test_worker_applies_configured_cap",
    ]
    if names == (BuiltinFinder.SEARCH.value,):
        files = [
            "test_search_finder.py",
            "test_finder_run.py::test_worker_applies_configured_cap",
        ]
    if names == (REGISTRY,):
        files.append("test_registry_finder.py")
    elif names[0] in PROVIDERS:
        files.append(PROVIDERS[names[0]])
        if names[0] == BuiltinFinder.COMMON_CRAWL:
            files.extend(["test_archive_cache.py", "test_archive_not_found.py"])
    else:
        files.append("test_catalog_finders.py")
    attempts = []
    block_external_sockets(attempts)
    status = pytest.main(
        [
            "-q",
            "--tb=short",
            "--continue-on-collection-errors",
            "-m",
            "not live",
            *(str(TESTS / path) for path in files),
        ],
        plugins=[report],
    )
    passed = report.print_tables(attempts)
    return int(status != pytest.ExitCode.OK or not passed)


if __name__ == "__main__":
    raise SystemExit(main())
