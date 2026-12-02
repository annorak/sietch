#!/usr/bin/env python3
"""Run one platform's offline fixtures and report the Appendix B.1 checks."""

import argparse
import inspect
import re
from collections import defaultdict
from pathlib import Path

import pytest
import yaml
from test_import_rules import violations

ROOT = Path(__file__).resolve().parents[1]
CHECKS = {
    "fixtures": "Fixture suite",
    "done": "DONE",
    "rate_limit": "RETRY (429)",
    "unavailable": "RETRY (503)",
    "split": "SPLIT",
    "login": "BLOCKED (login)",
    "captcha": "BLOCKED (CAPTCHA)",
    "gone": "GONE (404)",
    "missing_fields": "BROKEN (missing fields)",
    "fake_success": "Fake-success 200",
    "split_coverage": "SPLIT exact coverage",
    "counts": "Saved and reported counts",
    "interface": "Registered interface",
    "imports": "Connector imports",
    "fingerprints.yaml": "Fingerprint rule",
    "platform_terms.yaml": "Platform terms entry",
}


@pytest.fixture
def connector(connector_platform):
    from permits.connectors.registry import build_registry

    return build_registry()[connector_platform]


@pytest.mark.connector_check("interface")
def test_registered_interface(connector, connector_platform):
    assert connector.platform == connector_platform
    assert isinstance(connector.version, str) and connector.version.strip()
    for method in ("probe", "plan", "run"):
        assert callable(getattr(connector, method, None)), method


@pytest.mark.connector_check("imports")
def test_connector_imports(connector):
    implementation = connector if inspect.ismodule(connector) else type(connector)
    path = Path(inspect.getfile(implementation)).resolve()
    assert path.is_relative_to(ROOT / "src" / "permits" / "connectors"), path
    errors = violations(path, path.read_text(encoding="utf-8"))
    assert not errors, "\n".join(errors)


@pytest.mark.parametrize(
    ("filename", "fields"),
    [
        pytest.param(
            "fingerprints.yaml",
            ("url_pattern", "page_marker"),
            marks=pytest.mark.connector_check("fingerprints.yaml"),
        ),
        pytest.param(
            "platform_terms.yaml",
            ("status",),
            marks=pytest.mark.connector_check("platform_terms.yaml"),
        ),
    ],
)
def test_platform_entry(connector_platform, filename, fields):
    with (ROOT / "config" / filename).open(encoding="utf-8") as stream:
        entries = yaml.safe_load(stream)
    entry = entries[connector_platform]
    assert isinstance(entry, dict)
    assert any(
        isinstance(entry.get(field), str) and entry[field].strip() for field in fields
    ), f"{filename} requires one of {fields}"


class FixtureReport:
    def __init__(self, platform):
        self.platform = platform
        self.cases = defaultdict(set)
        self.passed = set()
        self.collection_ok = True

    @pytest.fixture
    def connector_platform(self):
        return self.platform

    def pytest_collectreport(self, report):
        if not report.passed:
            self.collection_ok = False

    def pytest_collection_finish(self, session):
        for item in session.items:
            if item.path != Path(__file__).resolve():
                self.cases["fixtures"].add(item.nodeid)
            for marker in item.iter_markers("connector_check"):
                self.cases[marker.args[0]].add(item.nodeid)

    def pytest_runtest_logreport(self, report):
        if not report.passed or hasattr(report, "wasxfail"):
            self.passed.discard(report.nodeid)
        elif report.when == "call":
            self.passed.add(report.nodeid)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", help="registered connector name")
    platform = parser.parse_args().platform
    if not re.fullmatch(r"[a-z][a-z0-9_]*", platform):
        parser.error("expected a lowercase platform name")

    suite = ROOT / "tests" / "connectors" / platform
    if platform == "mock":
        suite = ROOT / "tests" / "mockportal" / "test_connector.py"
    report = FixtureReport(platform)
    args = [
        "-q",
        "--tb=short",
        "-m",
        "not live",
        "--continue-on-collection-errors",
        __file__,
    ]
    if suite.exists():
        args.append(str(suite))
    status = pytest.main(args, plugins=[report])

    print(f"\n{platform}\n{'Check':<26}  Result  Details")
    failed = status != pytest.ExitCode.OK
    for key, label in CHECKS.items():
        cases = report.cases[key]
        passed = len(cases & report.passed)
        ok = bool(cases) and passed == len(cases)
        if key == "fixtures":
            ok = ok and report.collection_ok
        detail = f"{passed}/{len(cases)} passed" if cases else "no tests collected"
        print(f"{label:<26}  {'PASS' if ok else 'FAIL':<6}  {detail}")
        failed |= not ok
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
