# Generate the Phase 1 issuer checklist

Run these commands from the repository root with the Phase 0 Postgres and S3 settings. Apply the migration before starting the updated CLI or workers.

```sh
uv run alembic upgrade head
uv run permits cells validate
uv run permits load-taxonomy
```

## Load seed files

Keep each published download in its original format. Set `CENSUS_ZIP` to the local ZIP path and `CENSUS_SOURCE` to its source URL or acquisition note. The command uses your OS username unless you supply `--operator`. It prints the SHA-256 after the immutable object exists and the manifest row reaches Postgres staging. The normal committer publishes that row to Iceberg.

```sh
digest=$(uv run permits manual ingest --file "$CENSUS_ZIP" --how "$CENSUS_SOURCE")
uv run permits issuers load census-puf --sha256 "$digest"
```

Repeat the two commands for each file, using the seed name in the table. Each loader verifies the bytes against the supplied digest.

| Seed | Input and result |
|---|---|
| `census-puf` | The 2025 Census ZIP contains an Excel workbook. Load local general-purpose governments and special districts. Preserve valid websites and leading zeros in geographic codes. Exclude school districts. [Census source](https://www.census.gov/data/datasets/2025/econ/gus/public-use-files.html) |
| `bps` | Load Census first. The loader accepts the two-header regional place file and the CSV fixture layout. It matches state and place FIPS first. Named county unincorporated areas use state and county FIPS. A name match must be unique and compatible with available geographic codes. [BPS place files](https://www.census.gov/construction/bps/index.html) |
| `federal-inventory` | Read the published inventory columns for permit or review, responsible agency, and bureau. Reviewed titles in `config/federal-permit-map.yaml` supply taxonomy assignments. Check the command output for unmapped titles and ambiguous authorities. [Federal inventory](https://www.permits.performance.gov/tools/federal-environmental-review-and-authorization-inventory-excel) |
| `tribes` | Read the annual notice's full-text XML. The BIA lists two joint organizations authorized to act for member tribes. The loader distinguishes these organizations from individual nations. [2026 notice](https://www.federalregister.gov/d/2026-01899) and [BIA clarification](https://public-inspection.federalregister.gov/2023-00504.pdf) |
| `gov-domains` | Enrich missing websites with a unique compatible issuer and domain from CISA's `current-full.csv`. Other official websites can come from Census or reviewed agency research. [CISA registry](https://get.gov/about/data/) |

Review `exceptions/bps_unmatched.csv` after each BPS load. It includes ambiguous matches, the input geography, and the reason. Loading a regional file adds membership for that region. Use `--exceptions exceptions/bps_south.csv` or another distinct path to retain each region's exceptions.

## Load research and generate cells

Put reviewed agencies in `config/agencies/<CODE>.yaml`. Use the state's postal code, DC, a territory code, or US. Give each agency a stable short `id` and a `name`. Include its official `website` when known. Use `permit_types` for agency-specific assignments and cite the authority for each one. Shared rules belong in the jurisdiction's rules file. A research reload replaces assignments owned by that file, including when its reviewed `agencies` list is empty. Independent sources retain their assignments.

```sh
uv run permits issuers load research
uv run permits cells generate
uv run permits cells sample --n 100
uv run permits report cells --by level --by state
```

The generator applies `config/rules/US.yaml` first. Every issuer matched to the Census BPS place list gets an expected building cell, including issuers in jurisdictions that lack a rules file. Follow the [jurisdiction research skill](../.agents/skills/research-state/SKILL.md) to add state expectations or a cited exception. A reviewed agency assignment independently establishes an expected cell.

Regeneration preserves final cells, including their timestamps and evidence. It retires obsolete generated cells that are still `expected` or `searching`. Their source links survive. Reintroducing an expectation reactivates the same row. A missing state file preserves earlier state-rule evidence. A state file with empty `rules` and `not_applicable` lists withdraws that state's own expectations and retains the national baseline.

For an application rollback, stop generation and keep migration `0005_issuer_seed_facts` applied. Older reports count retired cells. Downgrading the schema discards BPS membership, agency assignments, and retirement timestamps. Back up those tables before a schema downgrade.

## Check the installation

```sh
uv run pytest -q -s tests/test_phase1_cli.py
```

This test ingests four sample files, reads them by digest, loads California research, generates twice, samples cells, and prints the grouped report. It checks the BPS building cells for Tulsa, Oklahoma, and Tolland, Connecticut, alongside California's local rules and one unmatched BPS row.

The California file cites sources for the rules it enables and lists outstanding research as TODOs. Nationwide sign-off requires the jurisdiction reviews and human sample audit described in the project plan.

## Source reconciliation

The 2025 Census workbook produced 3,031 counties, 19,489 municipalities, 16,184 townships, and 40,199 special districts. School districts are outside the permit issuer universe. The South regional BPS annual file contained 4,458 rows. Of these, 4,381 matched by FIPS and 77 require manual review. Other regional extracts require their own reconciliation. [2025 Government Units Listing](https://www.census.gov/data/datasets/2025/econ/gus/public-use-files.html) and [South BPS annual file](https://www2.census.gov/econ/bps/Place/South%20Region/so2025a.txt)

The January 2026 BIA notice produced 575 tribal nations and two jointly authorized organizations. The loader preserves the full notice in the raw-ingest workflow and excludes cross-reference and previous-name annotations from issuer IDs. [BIA notice](https://www.federalregister.gov/d/2026-01899) and [clarification of the two joint entities](https://public-inspection.federalregister.gov/2023-00504.pdf)
