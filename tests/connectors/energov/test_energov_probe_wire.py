"""Probe access failures through the real shared Fetcher."""


def test_probe_wire_failures(check_vendor_probe_error):
    check_vendor_probe_error("energov")
