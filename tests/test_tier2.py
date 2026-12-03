"""Tier 2 reads pinned manifest objects and evaluates real DuckDB queries offline."""

import hashlib
import io
import json
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import duckdb
import pyarrow as pa
import pytest
from typer.testing import CliRunner

from permits.checks.tier2 import (
    BPSSeed,
    load_bps_seed,
    required_tier2_checks,
    run_tier2,
    source_config_sha256,
)
from permits.cli import app
from permits.core.config import Settings


def configuration(**changes):
    return {
        "tier2": {
            "format": "json",
            "task_kinds": ["window"],
            "request_params": {},
            "permit_id_field": ":id",
            "issued_date_field": "issued",
            "number_gaps": {
                "applicable": True,
                "field": "number",
                "pattern": "BLD-([0-9]+)",
            },
            **changes,
        }
    }


def records(numbers=(1, 2, 3), *, year=2020):
    return [
        {
            ":id": f"{year}-{number}",
            "number": f"BLD-{number}",
            "issued": f"{year}-06-01T12:00:00",
            "type": "New Residential",
            "units": 1,
        }
        for number in numbers
    ]


def benchmark():
    return {
        "applicable": True,
        "type_field": "type",
        "new_residential_values": ["New Residential"],
        "housing_units_field": "units",
        "scope": "complete_place",
        "scope_reason": "Reviewed portal covers all residential construction for this place.",
    }


def archived(body, **changes):
    if not isinstance(body, bytes):
        body = json.dumps(body).encode()
    digest = hashlib.sha256(body).hexdigest()
    return {
        "origin": "crawler",
        "task_kind": "window",
        "status_code": 200,
        "request_params": None,
        "sha256": digest,
        "s3_key": f"raw/sha256/{digest[:2]}/{digest}",
        "bytes": len(body),
        **changes,
    }, body


@pytest.fixture
def setup_archive(monkeypatch):
    def setup(
        objects,
        config=None,
        *,
        places=(),
        start=date(2020, 1, 1),
        end=date(2020, 12, 31),
        cutoff=date(2026, 11, 30),
    ):
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        written = []

        def execute(sql, params):
            if sql.startswith("SELECT config"):
                return SimpleNamespace(
                    fetchone=lambda: {
                        "config": config if config is not None else configuration(),
                        "date_from": start,
                        "date_to": end,
                    }
                )
            if sql.startswith("SELECT sc.issuer_id"):
                return SimpleNamespace(
                    fetchall=lambda: [{"issuer_id": issuer} for issuer in places]
                )
            if sql.startswith("INSERT INTO completeness_checks"):
                written.append(params)
                return None
            pytest.fail(f"Unexpected SQL: {sql}")

        cursor.execute.side_effect = execute
        table = MagicMock()
        table.current_snapshot.return_value = SimpleNamespace(snapshot_id=2718)
        manifest = (
            pa.Table.from_pylist([row for row, _ in objects])
            if objects
            else pa.table({"sha256": pa.array([], pa.string())})
        )
        table.scan.return_value.to_arrow_batch_reader.side_effect = lambda: (
            pa.RecordBatchReader.from_batches(manifest.schema, manifest.to_batches())
        )
        catalog = MagicMock()
        catalog.__enter__.return_value.load_table.return_value = table
        load = MagicMock(return_value=catalog)
        monkeypatch.setattr("permits.checks.tier2.load_iceberg_catalog", load)
        bodies = {row["s3_key"]: body for row, body in objects}
        client = MagicMock()
        streams = []

        def get_object(*, Bucket, Key):
            assert Bucket == "permit-raw"
            stream = io.BytesIO(bodies[Key])
            streams.append(stream)
            return {"Body": stream}

        client.get_object.side_effect = get_object
        create_client = MagicMock(return_value=client)
        monkeypatch.setattr("permits.checks.tier2.create_s3_client", create_client)
        settings = Settings.model_construct(
            s3_bucket="permit-raw", backfill_as_of=cutoff
        )
        return SimpleNamespace(
            db=connection,
            settings=settings,
            table=table,
            client=client,
            load=load,
            create_client=create_client,
            written=written,
            streams=streams,
        )

    return setup


def run(archive, **kwargs):
    return {
        result.name: result
        for result in run_tier2(archive.db, "portal", archive.settings, **kwargs)
    }


@pytest.mark.parametrize("shape", ["socrata", "arcgis", "csv", "nested"])
def test_manifest_s3_duckdb_reads_real_export_shapes(setup_archive, shape):
    config = configuration()
    data = records()
    if shape == "arcgis":
        for item in data:
            item["issued"] = 1591012800000
        body = {"features": [{"attributes": row} for row in data]}
        config["tier2"].update(
            records_path=["features", "attributes"], issued_date_format="epoch_ms"
        )
    elif shape == "csv":
        body = b":id,number,issued,type,units\n2020-1,BLD-1,2020-06-01,New Residential,1\n2020-2,BLD-2,2020-06-01,New Residential,1\n"
        config["tier2"]["format"] = "csv"
    elif shape == "nested":
        body = {"data": {"results": data}}
        config["tier2"]["records_path"] = ["data", "results"]
    else:
        body = data
    archive = setup_archive([archived(body)], config)
    before = datetime.now(UTC)

    result = run(archive)["number_gaps"]

    assert result.passed, result.details
    assert result.details["manifest_snapshot_id"] == 2718
    assert result.details["source_config_sha256"] == source_config_sha256(config)
    assert result.details["as_of"] == "2026-11-30"
    assert result.details["object_count"] == 1
    assert archive.written[0][4] >= before
    assert archive.written[0][4] <= datetime.now(UTC)
    archive.load.assert_called_once_with(archive.settings, initialize=False)
    archive.create_client.assert_called_once_with(archive.settings)
    assert archive.table.scan.call_args.kwargs["snapshot_id"] == 2718
    assert all(stream.closed for stream in archive.streams)
    archive.client.close.assert_called_once()


@pytest.mark.parametrize("missing,passed", [(1, True), (2, False), (3, False)])
def test_number_gaps_strict_two_percent_boundary(setup_archive, missing, passed):
    numbers = [
        number for number in range(1, 101) if number not in range(50, 50 + missing)
    ]
    archive = setup_archive([archived(records(numbers))])

    result = run(archive)["number_gaps"]

    assert result.passed is passed, result.details
    assert result.details["missing_numbers"] == missing
    assert result.details["expected_numbers"] == 100


def test_duplicate_downloads_and_overlapping_pages_do_not_inflate_counts(setup_archive):
    first = archived(records((1, 2)))
    second = archived(records((2, 3)))
    archive = setup_archive([first, first, second])

    result = run(archive)["number_gaps"]

    assert result.passed, result.details
    assert result.details["observed_numbers"] == 3
    assert result.details["object_count"] == 2
    assert archive.client.get_object.call_count == 2


@pytest.mark.parametrize(
    "defect", ["conflicting_id", "collision", "missing_group", "bad_sequence"]
)
def test_unreliable_number_identity_is_inconclusive(setup_archive, defect):
    data = records()
    config = configuration()
    if defect == "conflicting_id":
        data.append({**data[0], "number": "BLD-5"})
    elif defect == "collision":
        data.append({**data[0], ":id": "another-id"})
    elif defect == "missing_group":
        config["tier2"]["number_gaps"]["group_fields"] = ["missing_series"]
    else:
        data[0]["number"] = "BLD-1.6"
        config["tier2"]["number_gaps"]["pattern"] = "BLD-(.+)"
    result = run(setup_archive([archived(data)], config))["number_gaps"]
    assert not result.passed
    assert "error" in result.details


def test_unrecognized_numbers_do_not_collide_on_a_null_sequence(setup_archive):
    data = records((1, 2))
    data[0]["number"], data[1]["number"] = "AFP-1", "AFP-2"
    result = run(setup_archive([archived(data)]))["number_gaps"]

    assert not result.passed
    assert (
        "2 invalid values, 0 conflicting IDs, 0 sequence collisions"
        in (result.details["error"])
    )


@pytest.mark.parametrize(
    "numbers,excluded,should_pass",
    [
        (["BLD-1", "BLD-2", "AFP-7"], "AFP-[0-9]+", True),
        (["BLD-1", "OTHER", "AFP-7"], "AFP-[0-9]+", False),
        (["BLD-1", "BLD-2", "AFP-7"], ".+-[0-9]+", False),
        (["AFP-1", "AFP-2", "AFP-3"], "AFP-[0-9]+", False),
        (["BLD-1", "BLD-3", "AFP-7"], "AFP-[0-9]+", False),
    ],
)
def test_declared_nonsequential_numbers(setup_archive, numbers, excluded, should_pass):
    data = records((1, 2, 3))
    for row, number in zip(data, numbers, strict=True):
        row["number"] = number
        if number.startswith("BLD"):
            row["series"] = "building"
    config = configuration()
    config["tier2"]["number_gaps"]["group_fields"] = ["series"]
    config["tier2"]["number_gaps"]["nonsequential"] = {
        "pattern": excluded,
        "reason": "AFP identifies a separately issued annual facilities permit.",
    }
    result = run(setup_archive([archived(data)], config))["number_gaps"]
    assert result.passed is should_pass
    if "error" not in result.details:
        assert result.details["nonsequential_rows"] == 1
        assert result.details["observed_numbers"] == 2
        assert result.details["missing_numbers"] == (0 if should_pass else 1)


@pytest.mark.parametrize("reset,passed", [(False, False), (True, True)])
def test_continuous_sequence_checks_december_january_gap(setup_archive, reset, passed):
    data = [records((1,), year=2020)[0], records((100,), year=2021)[0]]
    data[0]["issued"] = "2020-12-31"
    data[1]["issued"] = "2021-01-01"
    config = configuration()
    config["tier2"]["number_gaps"]["reset_each_year"] = reset
    result = run(setup_archive([archived(data)], config))["number_gaps"]
    assert result.passed is passed, result.details


def test_request_subset_selects_socrata_pages_among_same_task_count_responses(
    setup_archive,
):
    config = configuration(request_params={"$select": "*, :id"})
    objects = [
        archived(
            [{"total": "3"}],
            request_params=json.dumps({"$select": "count(*) AS total"}),
        ),
        archived(
            records(), request_params=json.dumps({"$select": "*, :id", "$offset": 0})
        ),
        archived(b"invalid probe", task_kind="probe"),
    ]
    archive = setup_archive(objects, config)

    result = run(archive)["number_gaps"]

    assert result.passed, result.details
    assert archive.client.get_object.call_count == 1


@pytest.mark.parametrize(
    "case", ["none", "snapshot", "hash", "key", "date", "shape", "count"]
)
def test_missing_or_invalid_evidence_stays_red(setup_archive, case):
    config = configuration()
    obj = archived(records())
    if case == "hash":
        obj = (obj[0], b"different content")
    elif case == "key":
        obj[0]["s3_key"] = "raw/noncanonical"
    elif case == "date":
        obj = archived([{**records()[0], "issued": "unknown"}])
    elif case == "shape":
        obj = archived({"error": "query rejected"})
    elif case == "count":
        config["tier2"]["task_kinds"] = ["count"]
    archive = setup_archive([] if case == "none" else [obj], config)
    if case == "snapshot":
        archive.table.current_snapshot.return_value = None

    result = run(archive)["number_gaps"]

    assert not result.passed
    assert result.details["error"]
    assert archive.written[0][2] is False
    assert all(stream.closed for stream in archive.streams)


@pytest.mark.parametrize(
    "observed,passed", [(80, True), (79, False), (120, True), (121, False)]
)
def test_bps_compares_housing_units_with_exact_twenty_percent_boundary(
    setup_archive, tmp_path, observed, passed
):
    data = records((1, 2))
    data[0]["units"] = observed - 1
    config = configuration(bps_benchmark=benchmark())
    archive = setup_archive([archived(data), archived(data)], config, places=("city",))
    seed = tmp_path / "annual.csv"
    seed.write_text("issuer_id,year,housing_units\ncity,2020,100\n")

    result = run(archive, bps_seed=seed)["bps_benchmark"]

    assert result.passed is passed, result.details
    assert result.details["comparisons"][0]["observed_housing_units"] == observed
    assert (
        result.details["bps_seed_sha256"]
        == hashlib.sha256(seed.read_bytes()).hexdigest()
    )
    assert result.details["bps_issuer_ids"] == ["city"]
    assert bool(result.details["review_sample"]) is not passed


@pytest.mark.parametrize("seed_value", ["1.6", "-1", "NaN", "", "1e2"])
def test_seed_requires_exact_nonnegative_integers(setup_archive, tmp_path, seed_value):
    archive = setup_archive(
        [archived(records())],
        configuration(bps_benchmark=benchmark()),
        places=("city",),
    )
    seed = tmp_path / "annual.csv"
    seed.write_text(f"issuer_id,year,housing_units\ncity,2020,{seed_value}\n")
    result = run(archive, bps_seed=seed)["bps_benchmark"]
    assert not result.passed
    assert "invalid" in result.details["error"]


@pytest.mark.parametrize(
    "problem",
    [
        "no_seed",
        "missing_year",
        "duplicate",
        "ambiguous_header",
        "scope",
        "type",
        "units",
        "conflict",
        "multiple_places",
        "partial_year",
    ],
)
def test_missing_bps_evidence_cannot_pass(setup_archive, tmp_path, problem):
    config = configuration(bps_benchmark=benchmark())
    data = records()
    places = ("city",)
    kwargs = {}
    seed = tmp_path / "annual.csv"
    seed.write_text("issuer_id,year,housing_units\ncity,2020,3\n")
    if problem == "scope":
        del config["tier2"]["bps_benchmark"]["scope"]
    elif problem == "type":
        data[0].pop("type")
    elif problem == "units":
        data[0]["units"] = 1.5
    elif problem == "conflict":
        data.append({**data[0], "units": 99})
    elif problem == "multiple_places":
        places = ("city", "county")
    elif problem == "partial_year":
        kwargs["start"] = date(2020, 2, 1)
    elif problem == "missing_year":
        seed.write_text("issuer_id,year,housing_units\ncity,2021,3\n")
    elif problem == "duplicate":
        seed.write_text("issuer_id,year,housing_units\ncity,2020,3\ncity,2020,3\n")
    elif problem == "ambiguous_header":
        seed.write_text("issuer_id,year,housing_units,housing_units\ncity,2020,99,3\n")
    archive = setup_archive([archived(data)], config, places=places, **kwargs)

    result = run(archive, bps_seed=None if problem == "no_seed" else seed)[
        "bps_benchmark"
    ]

    assert not result.passed
    assert result.details["error"]
    if problem == "units":
        assert result.details["invalid_unit_counts"] == [
            {"issuer_id": "city", "year": 2020, "permits": 1, "expected_bps_units": 3}
        ]


def test_bps_review_sample_only_contains_discrepant_place_years(
    setup_archive, tmp_path
):
    mapping = benchmark()
    mapping["issuer_id_field"] = "issuer"
    matching = [{**row, "issuer": "city"} for row in records(range(1, 151), year=2019)]
    discrepant = [
        {**row, "issuer": "county"} for row in records(range(1, 151), year=2020)
    ]
    data = matching + discrepant
    archive = setup_archive(
        [archived(data)],
        configuration(bps_benchmark=mapping),
        places=("city", "county"),
        start=date(2019, 1, 1),
    )
    seed = tmp_path / "annual.csv"
    seed.write_text(
        "issuer_id,year,housing_units\ncity,2019,150\ncity,2020,0\ncounty,2019,0\ncounty,2020,300\n"
    )

    result = run(archive, bps_seed=seed)["bps_benchmark"]

    assert not result.passed
    assert len(result.details["review_sample"]) == 100
    assert all(
        row["issuer_id"] == "county"
        and row["issued_date"].startswith("2020")
        and row["sha256"]
        for row in result.details["review_sample"]
    )


def test_bps_uses_full_years_and_excludes_after_cutoff(setup_archive, tmp_path):
    data = records(year=2020) + records(year=2021) + records(year=2022)
    archive = setup_archive(
        [archived(data)],
        configuration(bps_benchmark=benchmark()),
        places=("city",),
        start=date(2019, 2, 1),
        end=date(2022, 12, 31),
        cutoff=date(2021, 11, 30),
    )
    seed = tmp_path / "annual.csv"
    seed.write_text("issuer_id,year,housing_units\ncity,2020,3\n")
    result = run(archive, bps_seed=seed)["bps_benchmark"]
    assert result.passed, result.details
    assert result.details["full_years"] == [2020]


def test_applicability_requires_reviewed_exemptions_and_relevant_bps_mapping(
    setup_archive,
):
    assert required_tier2_checks({}) == ()
    assert required_tier2_checks({}, bps_place=True) == ("bps_benchmark",)
    exempt = {
        "tier2": {
            "number_gaps": {
                "applicable": False,
                "reason": "Numbers are assigned randomly.",
            },
            "bps_benchmark": {
                "applicable": False,
                "reason": "Only electrical permits are published.",
            },
        }
    }
    assert required_tier2_checks(exempt, bps_place=True) == ()
    exempt["tier2"]["bps_benchmark"]["reason"] = " "
    assert required_tier2_checks(exempt, bps_place=True) == ("bps_benchmark",)
    archive = setup_archive([archived(records())], configuration(), places=("city",))
    result = run(archive)["bps_benchmark"]
    assert not result.passed
    assert "error" in result.details


def test_duckdb_file_access_is_restricted_to_temporary_archive_directory(
    setup_archive, monkeypatch
):
    original = duckdb.connect
    observed = []

    def connect(**kwargs):
        connection = original(**kwargs)
        observed.append(connection)
        return connection

    monkeypatch.setattr("permits.checks.tier2.duckdb.connect", connect)
    original_client = None
    archive = setup_archive([archived(records())])
    original_client = archive.client.get_object.side_effect

    def get_object(**kwargs):
        with pytest.raises(duckdb.PermissionException):
            observed[0].execute("SELECT * FROM read_text('/etc/passwd')").fetchall()
        return original_client(**kwargs)

    archive.client.get_object.side_effect = get_object
    assert run(archive)["number_gaps"].passed


def test_cli_tier_two_dispatch_and_exit_status(monkeypatch):
    connection = MagicMock()
    connection.__enter__.return_value.execute.return_value.fetchall.return_value = [
        ("portal",)
    ]
    monkeypatch.setattr(
        "permits.cli.checks.psycopg.connect", lambda *args, **kwargs: connection
    )
    from permits.checks.tier1 import CheckResult

    runner = MagicMock(
        return_value=[CheckResult("number_gaps", False, {"missing_numbers": 2})]
    )
    monkeypatch.setattr("permits.cli.checks.run_tier2", runner)

    result = CliRunner().invoke(
        app,
        [
            "checks",
            "run",
            "--source",
            "portal",
            "--tier",
            "2",
            "--bps-seed",
            "/tmp/annual.csv",
        ],
    )

    assert result.exit_code == 1, result.output
    assert isinstance(runner.call_args.kwargs["bps_seed"], BPSSeed)
    assert json.loads(result.output)["checks"][0]["passed"] is False


@pytest.mark.parametrize("mapping", [None, {}, {"number_gap": {"applicable": True}}])
def test_malformed_or_misspelled_mapping_cannot_silently_skip_checks(
    setup_archive, mapping
):
    config = {"tier2": mapping}
    assert required_tier2_checks(config) == ("number_gaps", "bps_benchmark")
    results = run(setup_archive([archived(records())], config))
    assert set(results) == {"number_gaps", "bps_benchmark"}
    assert all(
        not result.passed and result.details["error"] for result in results.values()
    )


def test_seed_hash_binds_every_result_to_same_exact_input(setup_archive, tmp_path):
    archive = setup_archive(
        [archived(records())],
        configuration(bps_benchmark=benchmark()),
        places=("city",),
    )
    seed = tmp_path / "annual.csv"
    seed.write_text("issuer_id,year,housing_units\ncity,2020,3\n")
    results = run(archive, bps_seed=seed)
    digest = hashlib.sha256(seed.read_bytes()).hexdigest()
    assert all(
        result.details["bps_seed_sha256"] == digest for result in results.values()
    )
    assert all(result.passed for result in results.values())


def test_missing_ranges_identify_year_and_group_without_expanding_numbers(
    setup_archive,
):
    data = []
    for module, numbers in (("building", (1, 1_000_000)), ("electrical", (1, 4))):
        data.extend(
            {**row, ":id": f"{module}-{row[':id']}", "module": module}
            for row in records(numbers)
        )
    config = configuration()
    config["tier2"]["number_gaps"].update(group_fields=["module"], reset_each_year=True)
    result = run(setup_archive([archived(data)], config))["number_gaps"]
    assert not result.passed
    assert result.details["missing_range_count"] == 2
    assert result.details["missing_ranges"] == [
        {
            "series": {"year": 2020, "groups": {"module": "building"}},
            "first_missing": 2,
            "last_missing": 999_999,
            "missing_count": 999_998,
        },
        {
            "series": {"year": 2020, "groups": {"module": "electrical"}},
            "first_missing": 2,
            "last_missing": 3,
            "missing_count": 2,
        },
    ]


def test_missing_range_sample_is_bounded_and_ignores_repeated_records(setup_archive):
    data = records(range(1, 206, 2))
    result = run(setup_archive([archived(data + data[:10])]))["number_gaps"]
    assert not result.passed
    assert result.details["missing_range_count"] == 102
    assert len(result.details["missing_ranges"]) == 100
    assert all(
        row["first_missing"] == row["last_missing"] and row["missing_count"] == 1
        for row in result.details["missing_ranges"]
    )
    assert result.details["missing_ranges"][0]["first_missing"] == 2
    assert result.details["missing_ranges"][-1]["first_missing"] == 200


def test_bps_grouped_totals_cover_multiple_places_and_years_including_zero(
    setup_archive, tmp_path
):
    mapping = benchmark()
    mapping["issuer_id_field"] = "issuer"
    config = configuration(bps_benchmark=mapping)
    del config["tier2"]["number_gaps"]
    data = []
    for issuer, year, units in (
        ("city", 2019, (2, 3)),
        ("county", 2019, (7,)),
        ("county", 2020, (11, 13)),
    ):
        data.extend(
            {
                **row,
                ":id": f"{issuer}-{year}-{number}",
                "issuer": issuer,
                "units": count,
            }
            for number, (row, count) in enumerate(
                zip(records(range(1, len(units) + 1), year=year), units, strict=True)
            )
        )
    data.append(
        {
            **records(year=2020)[0],
            ":id": "city-electrical",
            "issuer": "city",
            "type": "Electrical",
        }
    )
    data.append(dict(data[0]))
    archive = setup_archive(
        [archived(data)], config, places=("city", "county"), start=date(2019, 1, 1)
    )
    seed = tmp_path / "annual.csv"
    seed.write_text(
        "issuer_id,year,housing_units\ncity,2019,5\ncity,2020,0\ncounty,2019,7\ncounty,2020,24\n"
    )
    result = run(archive, bps_seed=seed)["bps_benchmark"]
    assert result.passed, result.details
    assert [
        (row["issuer_id"], row["year"], row["observed_housing_units"])
        for row in result.details["comparisons"]
    ] == [
        ("city", 2019, 5),
        ("city", 2020, 0),
        ("county", 2019, 7),
        ("county", 2020, 24),
    ]


def test_preloaded_seed_remains_bound_to_original_bytes(setup_archive, tmp_path):
    path = tmp_path / "annual.csv"
    body = b"issuer_id,year,housing_units\ncity,2020,3\n"
    path.write_bytes(body)
    seed = load_bps_seed(path)
    path.write_text("changed after batch start")
    archive = setup_archive(
        [archived(records())],
        configuration(bps_benchmark=benchmark()),
        places=("city",),
    )
    result = run(archive, bps_seed=seed)["bps_benchmark"]
    assert result.passed, result.details
    assert result.details["bps_seed_sha256"] == hashlib.sha256(body).hexdigest()
    with pytest.raises(TypeError):
        seed.housing_units[("city", 2020)] = 99


def test_cli_reuses_one_validated_seed_for_all_sources(monkeypatch, tmp_path):
    path = tmp_path / "annual.csv"
    path.write_text("issuer_id,year,housing_units\ncity,2020,3\n")
    seed = load_bps_seed(path)
    loader = MagicMock(return_value=seed)
    monkeypatch.setattr("permits.cli.checks.load_bps_seed", loader)
    connection = MagicMock()
    connection.__enter__.return_value.execute.return_value.fetchall.return_value = [
        ("first",),
        ("second",),
    ]
    monkeypatch.setattr(
        "permits.cli.checks.psycopg.connect", lambda *args, **kwargs: connection
    )
    runner = MagicMock(return_value=[])
    monkeypatch.setattr("permits.cli.checks.run_tier2", runner)
    result = CliRunner().invoke(
        app, ["checks", "run", "--tier", "2", "--bps-seed", str(path)]
    )
    assert result.exit_code == 0, result.output
    loader.assert_called_once_with(path)
    assert runner.call_count == 2
    assert all(call.kwargs["bps_seed"] is seed for call in runner.call_args_list)
