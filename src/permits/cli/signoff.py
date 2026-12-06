"""Read-only M1 signoff from durable evidence and a dated operator review."""

import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime
from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Any, Self

import psycopg
import typer
import yaml
from psycopg.rows import dict_row
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from permits.checks.coverage_signoff import (
    FINAL_CELL_STATUSES,
    CoverageReview,
    evaluate_coverage,
)
from permits.checks.signoff_evidence import (
    FILED_REQUEST_SQL,
    SourceChecks,
    is_current,
    is_waived,
)
from permits.checks.tier1 import required_tier1_checks
from permits.checks.tier2 import CHECK_NAMES as TIER2_CHECK_NAMES
from permits.checks.tier2 import (
    SourceEvidence,
    passing_evidence_error,
    required_tier2_checks,
    source_config_sha256,
)
from permits.cli.cells import DEFAULT_RULES
from permits.cli.reports import unruled_issuer_counts
from permits.core.yaml import parse_yaml
from permits.discovery.issuers import STATE_FIPS

type Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
type Row = dict[str, Any]
type Detail = tuple[str, str, str]

REQUEST_CELLS = frozenset({"blocked", "no_online_source", "partial", "requested"})


class WrittenReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reviewer: Text
    reason: Text


class DeadTaskAcceptance(WrittenReview):
    task_id: Annotated[int, Field(gt=0, strict=True)]
    failure_event_id: Annotated[int, Field(gt=0, strict=True)] | None


class DecisionNotToFile(WrittenReview):
    issuer_id: Text
    permit_type: Text


class MissingRulesWaiver(WrittenReview):
    state: Text

    @field_validator("state")
    @classmethod
    def jurisdiction_code(cls, value: str) -> str:
        if value not in STATE_FIPS.values():
            raise ValueError("state must be a US state, DC or territory code")
        return value


class SignoffReview(BaseModel):
    """Only explicit review decisions bound to the configured backfill belong here."""

    model_config = ConfigDict(extra="forbid")

    backfill_as_of: date
    coverage: CoverageReview | None = None
    missing_rules_waivers: list[MissingRulesWaiver] = Field(default_factory=list)
    dead_task_acceptances: list[DeadTaskAcceptance] = Field(default_factory=list)
    decisions_not_to_file: list[DecisionNotToFile] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_decisions(self) -> Self:
        states = [waiver.state for waiver in self.missing_rules_waivers]
        if len(set(states)) != len(states):
            raise ValueError("Missing rules waivers must have unique states")
        task_keys = [
            (r.task_id, r.failure_event_id) for r in self.dead_task_acceptances
        ]
        cell_keys = [(r.issuer_id, r.permit_type) for r in self.decisions_not_to_file]
        if len(set(task_keys)) != len(task_keys) or len(set(cell_keys)) != len(
            cell_keys
        ):
            raise ValueError(
                "Review decisions must have unique task episodes and cells"
            )
        return self


@dataclass(frozen=True)
class Criterion:
    name: str
    passed: bool
    details: list[Detail]


def report_signoff(
    ctx: typer.Context,
    review: Annotated[
        Path | None,
        typer.Option(
            exists=True,
            dir_okay=False,
            readable=True,
            help="Dated YAML coverage review and explicit acceptance decisions.",
        ),
    ] = None,
    rules_dir: Annotated[
        Path,
        typer.Option(
            exists=True,
            file_okay=False,
            help="Directory of reviewed jurisdiction rules.",
        ),
    ] = DEFAULT_RULES,
    output: Annotated[
        Path | None,
        typer.Option(dir_okay=False, help="Atomically write Markdown here."),
    ] = None,
) -> None:
    """Evaluate all seven M1 criteria. Exit 1 until every criterion is green."""
    settings = ctx.obj
    evidence = None
    if review is not None:
        try:
            evidence = SignoffReview.model_validate(parse_yaml(review.read_bytes()))
            if evidence.backfill_as_of != settings.backfill_as_of:
                raise ValueError("backfill_as_of must match BACKFILL_AS_OF")
        except (OSError, ValueError, yaml.YAMLError) as error:
            raise typer.BadParameter(str(error), param_hint="--review") from None
    with psycopg.connect(
        settings.database_url.get_secret_value(),
        connect_timeout=10,
        row_factory=dict_row,
    ) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        snapshot = db.execute(
            "SELECT transaction_timestamp() AS at, count(*) AS cells, "
            "count(DISTINCT c.issuer_id) AS issuers, "
            "array_agg(DISTINCT coalesce(i.state_code,i.level::text) "
            "ORDER BY coalesce(i.state_code,i.level::text)) AS jurisdictions "
            "FROM cells c JOIN issuers i USING (issuer_id) WHERE c.retired_at IS NULL"
        ).fetchone()
        assert snapshot is not None
        criteria = evaluate_signoff(db, evidence, settings.backfill_as_of, rules_dir)
    scope = f"{snapshot['cells']} active cells across {snapshot['issuers']} issuers"
    if snapshot["jurisdictions"]:
        scope += f" ({', '.join(snapshot['jurisdictions'])})"
    markdown = render_signoff(
        criteria, settings.backfill_as_of, snapshot["at"], review, scope
    )
    if output is None:
        typer.echo(markdown, nl=False)
    else:
        try:
            _write_report(output, markdown)
        except OSError as error:
            raise typer.BadParameter(str(error), param_hint="--output") from None
    if not all(item.passed for item in criteria):
        raise typer.Exit(1)


def evaluate_signoff(
    db: psycopg.Connection[Row],
    review: SignoffReview | None,
    as_of: date,
    rules_dir: Path = DEFAULT_RULES,
) -> list[Criterion]:
    """Evaluate one database snapshot without changing operational state."""
    cells = db.execute(
        "SELECT issuer_id, permit_type, status, covered_from, covered_to, reason "
        "FROM cells WHERE retired_at IS NULL ORDER BY issuer_id, permit_type"
    ).fetchall()
    evidence = SourceChecks.read(db)
    tasks = db.execute(
        "SELECT task_id, source_id, lane, status, params, last_error, finished_at "
        "FROM tasks WHERE status IN ('ready','running','dead') OR task_id IN "
        "(SELECT task_id FROM ops_task_events WHERE status='dead') ORDER BY task_id"
    ).fetchall()
    archive = db.execute(
        "SELECT last_manifest_change_at FROM ops_history WHERE id=1"
    ).fetchone()
    assert archive is not None
    archive_at = archive["last_manifest_change_at"]
    coverage_passed, coverage_details = evaluate_coverage(
        db, review.coverage if review else None, as_of, evidence
    )
    unruled = unruled_issuer_counts(db, rules_dir)
    waivers = (
        {waiver.state: waiver for waiver in review.missing_rules_waivers}
        if review
        else {}
    )
    coverage_details.append(
        (
            "Jurisdiction rules inventory",
            f"{sum(unruled.values())} issuers across {len(unruled)} jurisdictions",
            "Missing rules files remain unknown scope even with explicit or baseline cells. Each jurisdiction needs a written waiver.",
        )
    )
    for state, count in unruled.items():
        waiver = waivers.get(state)
        if waiver is None:
            coverage_passed = False
        coverage_details.append(
            (
                f"Unruled issuers in {state}",
                str(count),
                f"WAIVED by {waiver.reviewer}: {waiver.reason}"
                if waiver
                else "Missing written jurisdiction waiver",
            )
        )
    return [
        _final_cells(cells),
        _finished_sources(evidence.sources, tasks, evidence.latest, as_of),
        _dead_tasks(db, tasks, review),
        _completeness(evidence.sources, evidence.latest, as_of, archive_at),
        _ledger(db, archive_at),
        Criterion(
            "Coverage targets and publication", coverage_passed, coverage_details
        ),
        _requests(db, cells, review),
    ]


def _final_cells(cells: list[Row]) -> Criterion:
    details = []
    passed = bool(cells)
    for cell in cells:
        valid = cell["status"] in FINAL_CELL_STATUSES and (
            cell["status"] == "covered" or bool((cell["reason"] or "").strip())
        )
        passed = passed and valid
        details.append(
            (
                f"{cell['issuer_id']} / {cell['permit_type']}",
                f"{cell['status']}; {cell['covered_from'] or 'unknown'} to {cell['covered_to'] or 'unknown'}",
                ("Final" if valid else "Not final or missing written reason")
                + f"; reason: {cell['reason'] or 'none'}",
            )
        )
    return Criterion(
        "Final cells and written reasons",
        passed,
        details or [("Active cells", "0", "No expected-cell evidence is available")],
    )


def _finished_sources(
    sources: list[Row],
    tasks: list[Row],
    checks: dict[tuple[str, str], Row],
    as_of: date,
) -> Criterion:
    details = []
    pending = [task for task in tasks if task["status"] in {"ready", "running"}]
    passed = bool(sources) and not pending
    for task in pending:
        details.append(
            (
                f"Task {task['task_id']} / {task['source_id']}",
                f"{task['lane']} / {task['status']}",
                json.dumps(task["params"], sort_keys=True),
            )
        )
    for source in sources:
        current = [
            checks.get((source["source_id"], name))
            for name in required_tier1_checks(source["platform"])
        ]
        reviewed = all(
            is_current(check, source, as_of)
            and check is not None
            and (check["passed"] or is_waived(check))
            for check in current
        ) and any(
            check is not None and not check["passed"] and is_waived(check)
            for check in current
        )
        hold_reason = (source["notes"] or "").strip() or source["failure_reasons"]
        held = source["status"] in {"blocked", "gone"} and bool(hold_reason)
        finished = source["status"] == "done" or held or reviewed
        if not source["task_count"] and not held and not reviewed:
            finished = False
        passed = passed and finished
        explanation = "Finished" if finished else "Unfinished permit source"
        if held:
            explanation += f"; explicit {source['status']}: {hold_reason}"
        if reviewed:
            explanation += (
                "; latest Tier 1 evidence includes an explicit written waiver"
            )
        details.append(
            (
                source["source_id"],
                f"{source['status']}; tasks={source['task_count']}; {source['date_from'] or 'unknown'} to {source['date_to'] or 'unknown'}",
                explanation,
            )
        )
    if not sources:
        details.append(
            ("Permit sources", "0", "No verified permit-source evidence is available")
        )
    if not pending:
        details.append(
            ("All task lanes", "ready=0; running=0", "No queued or leased work")
        )
    return Criterion("Finished sources and drained task lanes", passed, details)


def _dead_tasks(
    db: psycopg.Connection[Row], tasks: list[Row], review: SignoffReview | None
) -> Criterion:
    episodes = db.execute(
        "SELECT DISTINCT ON (task_id) task_id, event_id, occurred_at "
        "FROM ops_task_events WHERE status='dead' ORDER BY task_id, event_id DESC"
    ).fetchall()
    latest = {row["task_id"]: row for row in episodes}
    accepted = (
        {
            (item.task_id, item.failure_event_id): item
            for item in review.dead_task_acceptances
        }
        if review
        else {}
    )
    details = []
    passed = True
    for task in tasks:
        episode = latest.get(task["task_id"])
        if task["status"] != "dead" and episode is None:
            continue
        if task["status"] != "dead":
            resolved = task["status"] in {"done", "split"}
            passed = passed and resolved
            details.append(
                (
                    f"Task {task['task_id']} / {task['source_id']}",
                    task["status"],
                    "Fixed and rerun"
                    if resolved
                    else "Previous dead episode has not completed a successful rerun",
                )
            )
            continue
        event_id = episode["event_id"] if episode else None
        decision = accepted.get((task["task_id"], event_id))
        passed = passed and decision is not None
        reason = (
            f"ACCEPTED by {decision.reviewer}: {decision.reason}"
            if decision
            else "No matching written acceptance; fix and rerun or review this failure episode"
        )
        if event_id is None:
            reason += "; failure predates event tracking (failure_event_id: null)"
        details.append(
            (
                f"Task {task['task_id']} / {task['source_id']}",
                f"dead; failure_event_id={event_id}; {task['finished_at'] or 'unknown time'}",
                f"{reason}; error: {task['last_error'] or 'none'}; params: {json.dumps(task['params'], sort_keys=True)}",
            )
        )
    return Criterion(
        "Dead tasks resolved or explicitly accepted",
        passed,
        details
        or [("Dead tasks", "0", "No unresolved or recorded dead task episodes")],
    )


def _completeness(
    sources: list[Row],
    checks: dict[tuple[str, str], Row],
    as_of: date,
    archive_at: datetime,
) -> Criterion:
    details = []
    passed = bool(sources)
    for source in sources:
        tier1 = required_tier1_checks(source["platform"])
        expected = (
            *tier1,
            *required_tier2_checks(
                source["config"], bps_place=bool(source["bps_issuer_ids"])
            ),
        )
        mapping = source["config"].get("tier2", {})
        for name in TIER2_CHECK_NAMES:
            if name not in expected and isinstance(mapping, dict) and name in mapping:
                details.append(
                    (
                        f"{source['source_id']} / {name}",
                        "NOT APPLICABLE",
                        f"Explicit source configuration exemption: {mapping[name]['reason']}",
                    )
                )
        for name in expected:
            check = checks.get((source["source_id"], name))
            target = f"{source['source_id']} / {name}"
            if check is None:
                passed = False
                details.append(
                    (target, "MISSING", "No recorded result; run the required check")
                )
                continue
            current = is_current(check, source, as_of)
            evidence_error = None
            if name not in tier1:
                evidence = (
                    check["details"] if isinstance(check["details"], dict) else {}
                )
                current = (
                    current
                    and check["checked_at"] >= archive_at
                    and (
                        evidence.get("as_of") == as_of.isoformat()
                        and evidence.get("source_config_sha256")
                        == source_config_sha256(source["config"])
                        and evidence.get("source_date_from")
                        == (
                            source["date_from"].isoformat()
                            if source["date_from"]
                            else None
                        )
                        and evidence.get("source_date_to")
                        == (
                            source["date_to"].isoformat() if source["date_to"] else None
                        )
                    )
                )
                if name == "bps_benchmark":
                    current = (
                        current
                        and evidence.get("bps_issuer_ids") == source["bps_issuer_ids"]
                    )
                if current and check["passed"]:
                    evidence_error = passing_evidence_error(
                        name,
                        evidence,
                        SourceEvidence(
                            source["source_id"],
                            source["config"],
                            source["date_from"],
                            source["date_to"],
                            tuple(source["bps_issuer_ids"]),
                        ),
                        as_of,
                    )
            valid = (
                current
                and evidence_error is None
                and (check["passed"] or is_waived(check))
            )
            passed = passed and valid
            state = (
                "PASS" if check["passed"] else "WAIVED" if is_waived(check) else "FAIL"
            )
            if not current:
                state = "STALE " + state
            explanation = json.dumps(check["details"], sort_keys=True, default=str)
            if evidence_error:
                state = "INCOMPLETE PASS"
                explanation = f"{evidence_error}. {explanation}"
            if is_waived(check):
                explanation += (
                    f"; waiver by {check['waived_by']}: {check['waiver_reason']}"
                )
            details.append(
                (
                    target,
                    f"{state}; check_id={check['check_id']}; {check['checked_at']}",
                    explanation,
                )
            )
    return Criterion(
        "Required Tier 1 and Tier 2 checks",
        passed,
        details
        or [
            (
                "Required checks",
                "0 sources",
                "No permit sources exist to establish completeness",
            )
        ],
    )


def _ledger(db: psycopg.Connection[Row], archive_at: datetime) -> Criterion:
    reconciliation = db.execute(
        "SELECT * FROM ops_reconciliations ORDER BY checked_at DESC, "
        "missing_objects DESC, orphan_objects DESC LIMIT 1"
    ).fetchone()
    staging = db.execute(
        "SELECT fetch_id, source_id, task_id, fetched_at, batch_id FROM fetch_staging ORDER BY fetched_at, fetch_id"
    ).fetchall()
    latest_work = db.execute(
        "SELECT greatest((SELECT max(finished_at) FROM tasks), "
        "(SELECT max(occurred_at) FROM ops_task_events), "
        "(SELECT max(last_success_at) FROM sources), %s::timestamptz) AS at",
        (archive_at,),
    ).fetchone()
    assert latest_work is not None
    details = [
        (
            "Archive changes",
            str(archive_at),
            "Durable latest archive write or migration observation",
        )
    ]
    for fetch in staging:
        details.append(
            (
                f"Fetch {fetch['fetch_id']}",
                f"source={fetch['source_id']}; task={fetch['task_id']}",
                f"Pending manifest staging; fetched_at={fetch['fetched_at']}; batch_id={fetch['batch_id']}",
            )
        )
    if reconciliation is None:
        details.append(
            (
                "Published reconciliation",
                "MISSING",
                "Run permits reconcile --publish after the crawl and manifest commit finish",
            )
        )
        return Criterion("Balanced and current raw ledger", False, details)
    boundary = latest_work["at"]
    current = reconciliation["inventory_at"] is not None and (
        reconciliation["checked_at"] >= boundary
        and reconciliation["inventory_at"] >= boundary
    )
    passed = (
        current
        and not staging
        and reconciliation["missing_objects"] == 0
        and reconciliation["orphan_objects"] == 0
    )
    details.append(
        (
            "Latest published reconciliation",
            f"missing_objects={reconciliation['missing_objects']}; orphan_objects={reconciliation['orphan_objects']}",
            (
                f"checked_at={reconciliation['checked_at']}; inventory_at={reconciliation['inventory_at']}; "
                f"latest_work_at={boundary}; {'current' if current else 'STALE or missing inventory timestamp'}; pending_staging={len(staging)}"
            ),
        )
    )
    return Criterion("Balanced and current raw ledger", passed, details)


def _requests(
    db: psycopg.Connection[Row], cells: list[Row], review: SignoffReview | None
) -> Criterion:
    requests = db.execute(
        "SELECT request_id, issuer_id, permit_types, status, filed_at, date_from, date_to, "
        f"{FILED_REQUEST_SQL} AS is_filed "
        "FROM records_requests ORDER BY request_id"
    ).fetchall()
    decisions = (
        {
            (item.issuer_id, item.permit_type): item
            for item in review.decisions_not_to_file
        }
        if review
        else {}
    )
    by_cell: dict[tuple[str, str], list[Row]] = {}
    for request in requests:
        for permit_type in request["permit_types"]:
            by_cell.setdefault((request["issuer_id"], permit_type), []).append(request)
    details = []
    passed = True
    for cell in cells:
        if cell["status"] not in REQUEST_CELLS:
            continue
        target = f"{cell['issuer_id']} / {cell['permit_type']}"
        matching = by_cell.get((cell["issuer_id"], cell["permit_type"]), [])
        filed = [request for request in matching if request["is_filed"]]
        decision = decisions.get((cell["issuer_id"], cell["permit_type"]))
        accepted = decision is not None and cell["status"] != "requested"
        valid = bool(filed) or accepted
        passed = passed and valid
        explanation = (
            f"cell_status={cell['status']}; reason: {cell['reason'] or 'none'}"
        )
        if accepted:
            assert decision is not None
            explanation += (
                f"; DECISION NOT TO FILE by {decision.reviewer}: {decision.reason}"
            )
        if not valid:
            explanation += "; no filed request for this issuer and permit type"
        evidence = "; ".join(
            f"request_id={r['request_id']} status={r['status']} filed_at={r['filed_at'] or 'MISSING'} years={r['date_from'] or 'unknown'} to {r['date_to'] or 'unknown'}"
            for r in matching
        )
        details.append((target, evidence or "No matching request", explanation))
    return Criterion(
        "Records requests or written no-file decisions",
        passed,
        details
        or [
            (
                "Gap cells",
                "0",
                "No active partial, blocked, no_online_source, or requested cells",
            )
        ],
    )


def render_signoff(
    criteria: list[Criterion],
    as_of: date,
    snapshot: datetime,
    review: Path | None,
    scope: str,
) -> str:
    ready = all(item.passed for item in criteria)
    lines = [
        "# M1 signoff report",
        "",
        f"BACKFILL_AS_OF: {as_of}",
        f"Database snapshot: {snapshot.isoformat()}",
        f"Registry evaluated: {_markdown_text(scope)}",
        f"Review input: {_markdown_text(str(review)) if review else 'none supplied'}",
        "",
        f"M1 status: {'READY FOR OWNER REVIEW' if ready else 'BLOCKED'}",
        "",
    ]
    lines += [
        f"- [{'x' if item.passed else ' '}] {'GREEN' if item.passed else 'RED'} {item.name} {'🟢' if item.passed else '🔴'}"
        for item in criteria
    ]
    for item in criteria:
        lines += [
            "",
            f"## {item.name}",
            "",
            "| Target | Measured evidence | Explanation |",
            "|---|---|---|",
        ]
        lines += [
            "| " + " | ".join(_markdown_text(value) for value in row) + " |"
            for row in item.details
        ]
    return "\n".join(lines) + "\n"


def _markdown_text(value: str) -> str:
    value = escape(value, quote=False).replace("\\", "\\\\")
    value = re.sub(r"([`*{}\[\]()#!|])", r"\\\1", value)
    return value.replace("\n", "<br>").replace("\r", "")


def _write_report(path: Path, markdown: str) -> None:
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(markdown)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
