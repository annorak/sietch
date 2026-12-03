# Mesa annual housing-unit benchmark

The [Census Building Permits Survey](https://www.census.gov/construction/bps/) measures units authorized for privately owned new residential construction. Each annual file covers January through December. Mesa reported all 12 months in both years.

| Year | Annual release | Archived bytes | SHA-256 | 1 unit | 2 units | 3–4 units | 5+ units | Total units |
| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 2024 | [West 2024](https://www2.census.gov/econ/bps/Place/West%20Region/we2024a.txt) | 322399 | `52ab04745122f7383e4ce274af3b4166a42f8c2556788f839306071b8117d864` | 1367 | 4 | 21 | 1343 | 2735 |
| 2025 | [West 2025](https://www2.census.gov/econ/bps/Place/West%20Region/we2025a.txt) | 322164 | `c8208d2708ad75003c7c890e201dd522816e503a5fc1150f85b272b725f9d8c5` | 1069 | 2 | 9 | 935 | 2015 |

In each release, match the year, state FIPS `04`, and place FIPS `46000` after trimming whitespace. This selects Mesa, Arizona, survey office `209000`. The 2025 Census Government Units List, General Purpose sheet, identifies CITY OF MESA as government `100250` with the same state and place codes. The registry assigns `us-az-city-mesa`.

To reproduce the seed, read `phase8-census-we2024a.txt` and `phase8-census-we2025a.txt` as comma-separated text. Skip the two header rows. For each matching row, sum the estimates-with-imputation housing-unit fields in **one-based columns 19, 22, 25 and 28**. Write each sum to `phase8-bps-annual.csv` under `issuer_id,year,housing_units`. The four reported-only unit columns agree for both releases. [Census annual place file layout, Attachment B](https://www2.census.gov/programs-surveys/bps/technical-documentation/complete-technical-documentation/placeasc.pdf)
