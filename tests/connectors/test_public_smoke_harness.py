"""Exercise public-source smoke planning without staging or portal traffic."""

from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
import test_live as smoke

from permits.core.models import Outcome


@pytest.mark.parametrize("platform", ["socrata", "arcgis"])
@pytest.mark.parametrize("dated", [True, False], ids=["dated", "snapshot"])
def test_smoke_follows_real_collection_plan(
    platform, dated, make_task, open_portal, monkeypatch
):
    monkeypatch.setenv("BACKFILL_AS_OF", "2020-01-31")
    url = "https://portal.test/resource/abcd-1234.json"
    config = {
        "base_url": "https://portal.test",
        "dataset_id": "abcd-1234",
        "page_size": 1 if dated else 3,
    }
    date_field = "issued_date"
    if platform == "arcgis":
        url = "https://portal.test/arcgis/rest/services/Permits/FeatureServer/0"
        config = {"layer_url": url}
        date_field = "ISSUED_DATE"
    if dated:
        config["date_field"] = date_field
    monkeypatch.setenv(f"PERMITS_LIVE_{platform.upper()}_URL_1", url)
    connector = smoke.build_registry()[platform]
    executed = []
    results = []

    def run(task, fetch):
        executed.append(task)
        result = connector.run(task, fetch)
        results.append(result)
        return result

    probe = SimpleNamespace(
        ok=True,
        access="public",
        platform=platform,
        config=config,
        earliest_date="2020-01-01" if dated else None,
        notes="offline smoke fixture",
    )
    monkeypatch.setattr(
        smoke,
        "build_registry",
        lambda: {
            platform: SimpleNamespace(
                version=connector.version,
                plan=connector.plan,
                probe=Mock(return_value=probe),
                run=run,
            )
        },
    )
    monkeypatch.setattr(smoke.psycopg, "connect", lambda *a, **k: nullcontext(Mock()))
    monkeypatch.setattr(
        smoke, "Hosts", lambda _: SimpleNamespace(sending=lambda: nullcontext(Mock()))
    )

    def respond(request):
        params = request.url.params
        if platform == "socrata":
            if params.get("$select") == "count(*) AS total":
                return httpx.Response(200, json=[{"total": "2"}])
            rows = [
                {":id": str(i), "issued_date": "2020-01-01T12:00:00"} for i in (1, 2)
            ]
            offset, limit = int(params["$offset"]), int(params["$limit"])
            return httpx.Response(200, json=rows[offset : offset + limit])
        if request.url.path.endswith("/0"):
            return httpx.Response(
                200,
                json={
                    "type": "Feature Layer",
                    "capabilities": "Query",
                    "objectIdField": "FID",
                    "maxRecordCount": 2,
                    "advancedQueryCapabilities": {"supportsPagination": True},
                    "fields": [
                        {"name": "FID", "type": "esriFieldTypeOID"},
                        {"name": "ISSUED_DATE", "type": "esriFieldTypeDate"},
                    ],
                },
            )
        assert "FID >= 0 AND FID <= 15" in params["where"]
        if params.get("returnCountOnly") == "true":
            return httpx.Response(200, json={"count": 1})
        return httpx.Response(
            200,
            json={
                "features": [{"attributes": {"FID": 3, "ISSUED_DATE": 1577836800000}}]
            },
        )

    @contextmanager
    def fetch_offline(task, version, hosts, raw, staging):
        if task.kind == "probe":
            yield None
            return
        with open_portal(task, respond, staging=staging) as (fetch, _, _, _):
            yield fetch

    monkeypatch.setattr(smoke, "open_fetcher", fetch_offline)
    smoke.test_public_source(platform, 1, make_task)

    assert executed[0].kind == ("window" if dated else "snapshot")
    assert all(task.kind not in {"undated", "reconcile"} for task in executed)
    assert results[-1].outcome == Outcome.DONE
    assert results[-1].saved_count == (2 if platform == "socrata" else 1)
    if platform == "socrata" and dated:
        assert [task.kind for task in executed] == ["window", "export"]
        assert executed[-1].scope == "item"
        assert executed[-1].expected_count == 2
