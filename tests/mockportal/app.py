"""Run with uvicorn app:app --app-dir tests/mockportal --host 127.0.0.1."""

import asyncio
import csv
import io
import time
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Literal

from fastapi import FastAPI, Query, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)

type Permit = dict[str, str]
type Fault = Literal[
    "none",
    "rate_limit",
    "unavailable",
    "flaky",
    "login",
    "captcha",
    "fake_success",
    "slow",
    "missing_fields",
    "truncated",
    "gone",
    "redirect",
    "transport_reset",
]

FIELDS = ("permit_id", "issued_date", "permit_type")


def create_app(
    *,
    records: Sequence[Permit] | None = None,
    max_results: int = 10,
    page_size: int = 3,
    slow_seconds: float = 0.1,
    failures: int = 2,
    retry_after_s: int = 1,
) -> FastAPI:
    """Create independent records, request logs and deterministic fault counters."""
    if (
        min(max_results, page_size) < 1
        or min(slow_seconds, failures, retry_after_s) < 0
    ):
        raise ValueError(
            "Portal limits must be positive and fault settings nonnegative"
        )
    rows = (
        list(records)
        if records is not None
        else [
            {
                "permit_id": f"MOCK-{day:02d}-{number}",
                "issued_date": (date(2020, 1, 1) + timedelta(days=day)).isoformat(),
                "permit_type": "building",
            }
            for day in range(10)
            for number in range(3)
        ]
    )
    rows.sort(key=lambda row: (row["issued_date"], row["permit_id"]))
    requests: list[dict[str, object]] = []
    attempts: Counter[tuple[str, str, str]] = Counter()
    portal = FastAPI(title="Local mock permit portal")

    @portal.middleware("http")
    async def record_request(request: Request, call_next):
        if request.url.path != "/requests":
            requests.append(
                {
                    "monotonic_ns": time.monotonic_ns(),
                    "timestamp": datetime.now(UTC).isoformat(),
                    "host": request.url.hostname or "",
                    "method": request.method,
                    "path": request.url.path,
                    "query": dict(request.query_params),
                    "worker_id": request.headers.get("X-Phase2-Worker")
                    or request.query_params.get("worker_id"),
                }
            )
        return await call_next(request)

    @portal.get("/requests")
    async def request_log() -> dict[str, list[dict[str, object]]]:
        return {"requests": list(requests)}

    async def fault_response(
        request: Request, fault: Fault, scenario: str
    ) -> Response | None:
        key = (request.url.hostname or "", scenario, fault)
        attempts[key] += 1
        if fault == "slow":
            await asyncio.sleep(slow_seconds)
        if fault in {"rate_limit", "unavailable"}:
            return JSONResponse(
                {"error": "try again later"},
                status_code=429 if fault == "rate_limit" else 503,
                headers={"Retry-After": str(retry_after_s)},
            )
        if fault == "flaky" and attempts[key] <= failures:
            return JSONResponse({"error": "temporary failure"}, status_code=500)
        if fault == "transport_reset" and attempts[key] <= failures:
            return Response(
                b'{"platform":"mock",',
                headers={"Content-Length": "128", "Connection": "close"},
                media_type="application/json",
            )
        if fault == "login":
            return HTMLResponse('<form><input type="password" name="password"></form>')
        if fault == "captcha":
            return HTMLResponse(
                '<script src="https://www.google.com/recaptcha/api.js"></script>'
            )
        if fault == "fake_success":
            return HTMLResponse("<html><title>503 Service Unavailable</title></html>")
        if fault == "missing_fields":
            return JSONResponse({"records": []})
        if fault == "gone":
            return JSONResponse({"error": "not found"}, status_code=404)
        if fault == "redirect":
            target = request.url.replace(path="/export").remove_query_params("fault")
            return RedirectResponse(str(target), status_code=302)
        return None

    def matching(start: date | None, end: date | None) -> list[Permit]:
        return [
            row
            for row in rows
            if (start is None or row["issued_date"] >= start.isoformat())
            and (end is None or row["issued_date"] <= end.isoformat())
        ]

    @portal.get("/search", response_model=None)
    async def search(
        request: Request,
        start: Annotated[date | None, Query(alias="from")] = None,
        end: Annotated[date | None, Query(alias="to")] = None,
        page: Annotated[int, Query(ge=1)] = 1,
        fault: Fault = "none",
        scenario: str = "default",
    ) -> Response | dict[str, object]:
        failure = await fault_response(request, fault, scenario)
        if failure is not None:
            return failure
        if start is not None and end is not None and start > end:
            return JSONResponse({"error": "from exceeds to"}, status_code=422)
        selected = matching(start, end)
        capped = selected[:max_results]
        offset = (page - 1) * page_size
        page_rows = capped[offset : offset + page_size]
        return {
            "platform": "mock",
            "issuer": "Mock City",
            "earliest_date": rows[0]["issued_date"] if rows else None,
            "total": len(selected),
            "max_results": max_results,
            "page": page,
            "page_size": page_size,
            "next_page": page + 1 if offset + len(page_rows) < len(capped) else None,
            "records": page_rows,
        }

    @portal.get("/export")
    async def export(
        request: Request,
        start: Annotated[date | None, Query(alias="from")] = None,
        end: Annotated[date | None, Query(alias="to")] = None,
        fault: Fault = "none",
        scenario: str = "default",
    ) -> Response:
        failure = await fault_response(request, fault, scenario)
        if failure is not None:
            return failure
        if start is not None and end is not None and start > end:
            return JSONResponse({"error": "from exceeds to"}, status_code=422)
        selected = matching(start, end)[:max_results]
        if fault == "truncated" and selected:
            selected = selected[:-1]
        body = io.StringIO(newline="")
        writer = csv.DictWriter(body, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(selected)
        return Response(body.getvalue(), media_type="text/csv")

    return portal


app = create_app()
