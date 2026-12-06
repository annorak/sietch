from pathlib import Path

import pytest

from permits.connectors.registry import build_registry


@pytest.mark.parametrize(
    ("host", "name"),
    [
        ("bournema.viewpointcloud.com", "bourne"),
        ("cambridgema.viewpointcloud.com", "cambridge"),
        ("countyoflakeca.portal.opengov.com", "lake-county"),
        ("townofwarrenton.portal.opengov.com", "warrenton"),
    ],
)
def test_recorded_policy_stops_portal_request(host, name, make_task, open_portal):
    url = f"https://{host}/"
    policy = (
        Path(__file__).with_name("recordings") / f"{name}-robots.txt"
    ).read_bytes()
    task = make_task("opengov", {"url": url}, kind="probe", host=host)
    with open_portal(
        task, lambda _: pytest.fail("Excluded portal requested"), robots=policy
    ) as (fetch, raw, staging, calls):
        result = build_registry()["opengov"].probe(url, fetch)
        assert not result.ok and result.access == "blocked"
        assert result.blocked_reason == "robots"
        assert "robots.txt disallows" in result.notes
        assert len(calls) == 0
        assert raw.put.call_count == staging.insert.call_count == 1
        assert staging.insert.call_args.args[0].url == url + "robots.txt"
