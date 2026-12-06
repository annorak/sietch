"""Exercise raw reuse after the manifest committer has drained staging."""

from contextlib import closing
from hashlib import sha256
from io import BytesIO
from unittest.mock import Mock

import pytest
import respx
from botocore.exceptions import ClientError
from robots_cache import mock_robots_hosts

from permits.core.models import BuiltinFinder, Source, Task
from permits.fetch.errors import ShapeError
from permits.fetch.fetcher import open_fetcher
from permits.storage.raw import RawStore, raw_key
from permits.storage.staging import Staging

pytest_plugins = ("test_migrations",)
pytestmark = pytest.mark.finder_fixture(BuiltinFinder.COMMON_CRAWL.value)


def test_cache_validates_bytes_and_references_original_after_drain(db, monkeypatch):
    monkeypatch.setenv("COMMON_CRAWL_CACHE_DAYS", "7")
    platform = BuiltinFinder.COMMON_CRAWL.value
    db.execute(
        "INSERT INTO sources(source_id,platform,config) VALUES (%s,%s,'{}')",
        (platform, platform),
    )
    task_ids = [
        row[0]
        for row in db.execute(
            "INSERT INTO tasks(source_id,kind,params,params_hash,host) "
            "SELECT %s,'index_publication','{}',n::text,'index.commoncrawl.org' "
            "FROM generate_series(1,2) n RETURNING task_id",
            (platform,),
        )
    ]
    db.commit()
    db.autocommit = True
    objects = {}
    s3 = Mock()

    def put(Key, Body, IfNoneMatch, **kwargs):
        assert IfNoneMatch == "*"
        objects.setdefault(Key, Body.read())

    s3.put_object.side_effect = put
    s3.get_object.side_effect = lambda Key, **kwargs: {
        "Body": closing(BytesIO(objects[Key]))
    }
    raw = RawStore(s3, "fixture")
    host_budget = mock_robots_hosts()
    reserve = Mock()
    source = Mock(spec=Source, platform=platform, issuer_id=None)
    url = "https://index.commoncrawl.org/collinfo.json"
    calls = []

    def run(task_id, params=None, expected=b"first"):
        def validate(body):
            calls.append(body.read())
            if calls[-1] != expected:
                raise ShapeError("fixture response has changed")

        task = Mock(
            spec=Task,
            task_id=task_id,
            source=source,
            source_id=platform,
            kind="index_publication",
            params={},
            claim_deadline=None,
        )
        with open_fetcher(
            task, "1", host_budget, raw, Staging(db), reserve_send=reserve
        ) as fetch:
            row = fetch.get(url, params=params, validate=validate)
            assert row.body.read() == expected
            return row.fetch_id

    with respx.mock(assert_all_mocked=True) as http:
        route = http.get(url).respond(content=b"first")
        original = run(task_ids[0])
        staged_time, digest = db.execute(
            "SELECT fetched_at,sha256 FROM fetch_staging"
        ).fetchone()
        assert digest == sha256(b"first").hexdigest()
        db.execute("DELETE FROM fetch_staging WHERE fetch_id=%s", (original,))
        db.commit()
        assert run(task_ids[1]) == original
        assert route.call_count == reserve.call_count == 1 and calls == [
            b"first",
            b"first",
        ]
        assert db.execute(
            "SELECT task_id,fetch_id,fetched_at FROM finder_cache_uses"
        ).fetchall() == [(task_ids[1], original, staged_time)]
        assert db.execute("SELECT count(*) FROM fetch_staging").fetchone() == (0,)
        # Today's validator rejects the old representation and triggers a real send.
        route.respond(content=b"second")
        assert run(task_ids[1], expected=b"second") != original
        assert calls[-2:] == [b"first", b"second"]
        assert route.call_count == reserve.call_count == 2
        # Every distinct query has its own cached representation.
        assert run(task_ids[1], {"collection": "different"}, b"second") != original
        assert route.call_count == reserve.call_count == 3
        db.execute(
            "UPDATE finder_response_cache SET fetched_at=now() + interval '1 day'"
        )
        run(task_ids[1], expected=b"second")
        db.execute(
            "UPDATE finder_response_cache SET fetched_at=now() - interval '7 days'"
        )
        run(task_ids[1], expected=b"second")
        assert route.call_count == reserve.call_count == 5
        # An occupied immutable key with invalid bytes needs operator attention.
        objects[raw_key(sha256(b"second").hexdigest())] = b"incorrect bytes"
        staged_before = db.execute("SELECT count(*) FROM fetch_staging").fetchone()
        with pytest.raises(ShapeError, match="immutable"):
            run(task_ids[1], expected=b"second")
        assert route.call_count == reserve.call_count == 5
        assert (
            db.execute("SELECT count(*) FROM fetch_staging").fetchone() == staged_before
        )
        s3.get_object.side_effect = ClientError(
            {"Error": {"Code": "NoSuchKey"}}, "GetObject"
        )
        route.respond(content=b"fourth")
        run(task_ids[1], expected=b"fourth")
        assert route.call_count == reserve.call_count == 6
        monkeypatch.setenv("COMMON_CRAWL_CACHE_DAYS", "0")
        s3.get_object.side_effect = AssertionError("disabled cache read")
        first = run(task_ids[0], expected=b"fourth")
        assert run(task_ids[1], expected=b"fourth") != first
        assert route.call_count == reserve.call_count == 8
