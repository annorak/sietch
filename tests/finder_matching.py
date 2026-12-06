"""Score public Finder.run output against the hand-labeled discovery corpus."""

import csv
from pathlib import Path
from unittest.mock import Mock

from test_catalog_finders import fetcher, issuer, task

from permits.core.models import BuiltinFinder, Outcome, Source
from permits.core.source_registry import RegistryEntry
from permits.discovery.finders.catalogs import catalog_finders
from permits.discovery.finders.registry import RegistryFinder

FIXTURE = Path(__file__).parent / "fixtures/discovery/matching.psv"


def catalog_page(name, row, number):
    """Encode a fixture hit in the selected catalog's public response format."""
    title = row["catalog_title"]
    host = row["host"]
    kind = row["asset"]
    suffix = {
        "feature": "/FeatureServer/0",
        "map": "/MapServer",
        "file": ".csv",
        "landing": "",
        "story": "",
    }[kind]
    url = f"https://{host}/datasets/{row['id']}{suffix}"
    if name == BuiltinFinder.SOCRATA:
        resource = {
            "type": "story" if kind == "story" else "dataset",
            "id": f"perm-{number:04d}",
            "name": title,
        }
        return {
            "resultSetSize": 1,
            "results": [{"resource": resource, "metadata": {"domain": host}}],
        }
    if name == BuiltinFinder.ARCGIS_ONLINE:
        record = {
            "id": f"{number:032x}",
            "title": title,
            "type": {"feature": "Feature Service", "map": "Map Service"}.get(
                kind, "Web Map"
            ),
            "url": url,
        }
        return {"total": 1, "nextStart": -1, "results": [record]}
    if name == BuiltinFinder.ARCGIS_HUB:
        return {
            "type": "FeatureCollection",
            "numberReturned": 1,
            "numberMatched": 1,
            "features": [{"properties": {"title": title, "url": url}}],
        }
    assert name == BuiltinFinder.DATA_GOV, name
    return {
        "results": [{"title": title, "dcat": {"distribution": [{"accessURL": url}]}}]
    }


def registry_hit(row):
    entry = RegistryEntry(
        issuer_id=row["declared_issuer"],
        platform=row["declared_platform"],
        url=f"https://registry.example.invalid/{row['id']}",
        config={},
        cells=[{"issuer_id": "service-town", "permit_type": "building"}],
    )
    finder = RegistryFinder([entry])
    (spec,) = finder.plan(Mock(spec=Source))
    return finder.run(task(spec.kind, spec.params), Mock(spec=[]))


def check_matching(name: str) -> str:
    """Return issuer and platform metrics, raising AssertionError on a failed check."""
    name = BuiltinFinder(name)
    if name == BuiltinFinder.CERTIFICATES:
        from test_certificate_finder import matching_scores

        return matching_scores()
    if name == BuiltinFinder.COMMON_CRAWL:
        from test_archive_finder import matching_scores

        return matching_scores()
    if name == BuiltinFinder.WEBSITE:
        from test_website_finder import matching_scores

        return matching_scores()
    with FIXTURE.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream, delimiter="|"))
    ids = {row["id"] for row in rows}
    assert len(ids) == len(rows) and len(ids) >= 50 and "" not in ids, (
        f"{name}: expected >=50 distinct labeled hits, got {len(ids)} IDs/{len(rows)} rows"
    )
    issuers = [
        issuer("tulsa-city", "City of Tulsa", website="https://tulsa.example"),
        issuer("tulsa-county", "Tulsa County", "county"),
        issuer("springfield-il", "City of Springfield", state="IL"),
        issuer("springfield-mo", "City of Springfield", state="MO"),
        issuer("portland-or", "City of Portland", state="OR"),
        issuer("portland-me", "City of Portland", state="ME"),
        issuer("dane", "Dane County", "county", "WI", "https://dane.example"),
        issuer("reno", "City of Reno", state="NV", website="https://reno.example"),
    ]
    finders = {f.platform: f for f in catalog_finders(issuers, ["building"])}
    platform_columns = {
        BuiltinFinder.SOCRATA: "socrata_gold",
        BuiltinFinder.ARCGIS_ONLINE: "online_gold",
        BuiltinFinder.ARCGIS_HUB: "target_gold",
        BuiltinFinder.DATA_GOV: "target_gold",
    }
    expected = {"issuer": set(), "platform": set()}
    predicted = {"issuer": set(), "platform": set()}
    for number, row in enumerate(rows, 1):
        hit = row["id"]
        if name == BuiltinFinder.REGISTRY:
            result = registry_hit(row)
            issuer_gold, platform_gold = row["registry_gold"].split("/")
        else:
            page = catalog_page(name, row, number)
            result = finders[name].run(task(), fetcher(page))
            platform_gold = row[platform_columns[name]]
            issuer_gold = "-" if platform_gold == "skip" else row["issuer_gold"]
        assert result.outcome == Outcome.DONE, (
            f"{name}/{hit}: {result.outcome} {result.note}"
        )
        if issuer_gold != "-":
            expected["issuer"].add((hit, issuer_gold))
        if platform_gold not in {"-", "skip"}:
            expected["platform"].add((hit, platform_gold))
        for candidate in result.candidates:
            if candidate.issuer_id is not None:
                predicted["issuer"].add((hit, candidate.issuer_id))
            if candidate.platform_guess is not None:
                predicted["platform"].add((hit, candidate.platform_guess))
    return score_labels(name, ids, expected, predicted)


def score_labels(name, ids, expected, predicted):
    assert len(ids) >= 50 and "" not in ids, (
        f"{name}: expected at least 50 distinct labeled hits"
    )
    evidence = [f"{len(ids)} labeled hits"]
    passed = True
    for field, gold in expected.items():
        guesses = predicted[field]
        correct = len(gold & guesses)
        precision = correct / len(guesses) if guesses else 0.0
        recall = correct / len(gold) if gold else 0.0
        evidence.append(
            f"{field} precision={precision:.3f} recall={recall:.3f} "
            f"TP={correct} FP={len(guesses - gold)} FN={len(gold - guesses)}"
        )
        if not gold or precision < 0.9:
            passed = False
            evidence.append(f"{field} unexpected={sorted(guesses - gold)[:3]}")
    detail = " | ".join(evidence)
    assert passed, detail
    return detail
