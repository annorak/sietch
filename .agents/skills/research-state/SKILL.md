---
name: research-state
description: Research permit authority and public records for one US state, DC, or territory and update its rules, agency registry, and source registry.
---

# Research one jurisdiction

Use the jurisdiction's two-letter postal code for `<ST>`. Read project sections 8.5, 10.2, and 10.3, the permit taxonomy, and the existing files for the jurisdiction. California has partial examples.

## Establish authority and find records

Start with the state permit handbook. Follow each permit family to the administering agency's site, the statute or administrative rule granting authority, and any delegation agreements. Check which office actually issues the permit, where its authority applies, and when that responsibility changed. Counties, cities, and districts may serve different areas. A publisher can hold records for several issuers.

Every expectation, agency, and source needs a primary-source URL you have opened or a precise statute citation. State what the evidence establishes for that entry. Never invent a URL. Keep unverified claims as `TODO` comments naming the open question. A handbook omission leaves a research gap. Record the available years separately from the agency's current authority.

## Update the three files

- `config/rules/<ST>.yaml` records expectations using existing taxonomy codes. Put the citation and scope in each rule's `note`. Check predicates against actual seed names and issuer kinds. The national BPS rule already expects `building` for each matched place. Research other permit types independently. For a documented exception, such as a zoning-only office, narrow `not_applicable` to the affected issuers. Write the reason followed by an official URL or `statute: <citation>` in its `note`. Create a jurisdiction rules file only after reviewing that jurisdiction. [Census BPS methodology](https://www.census.gov/construction/bps/methodology.html)
- `config/agencies/<ST>.yaml` records the official agency name, stable ID, known website, and agency-specific permit assignments. Cite the evidence beside each entry and assignment in YAML comments. Reuse Census identities for local governments and districts. An explicit agency assignment establishes an expectation even when a broader rule excludes it.
- `config/sources/states/<ST>.yaml` records verified publication URLs. Follow `config/sources/states/TEMPLATE.yaml.example`. Identify the publisher, platform, connector configuration, and each covered issuer and permit type. Cite the official catalog or dataset that establishes the record scope. Open a sample and check the dates, geography, and record type. Keep handbooks and other seed evidence through the project's manual-ingest workflow.

## Validate the result

From the repository root, use a database with the taxonomy and Census seeds loaded. Run the commands against the full configuration directories.

```sh
uv run permits cells validate
uv run permits issuers load research
uv run permits cells generate
uv run permits report cells --by state
```

Check the jurisdiction's active counts against the reviewed expectations. Inspect representative issuer and permit pairs for broad rules. Account for any retired cells and keep unresolved authority questions on the TODO list.

For new registry entries, run `uv run permits discover run --finder finder-registry` and process the tasks with a discovery worker. Use the resulting `discovery-N` ID for each saved candidate.

```sh
uv run permits sources verify "$SOURCE_ID"
uv run permits sources show "$SOURCE_ID"
```

`sources verify` can return a queued or running probe. Let the discovery worker finish, then check the verification result and source-cell links before reporting the source as verified. Report any historical gaps and pending probes with the research results.
