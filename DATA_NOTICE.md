# Data notice

This repository contains original code, tests and documentation, with summary results and dashboard page images from my own analysis.

## Not included

- Fannie Mae loan performance or acquisition files, in any format
- Loan-level extracts, identifiers or working databases
- The aggregate tables behind the dashboard
- The Power BI report file and its data cache

## Why

The dataset is distributed by Fannie Mae under its own licence, which each user accepts when registering for access. That licence restricts redistribution of the data and of anything that could be used to recreate it. I have not republished the data. The summary results and dashboard images shared here are non-commercial research output: they contain no loan-level records, small groups are suppressed, and they cannot be used to recreate the data.

Nothing in this repository grants rights to Fannie Mae's data. The MIT licence in `LICENSE` applies to my code only.

## Getting the data

1. Register at Fannie Mae's [Single-Family Loan Performance Data](https://capitalmarkets.fanniemae.com/credit-risk-transfer/fannie-mae-single-family-loan-performance-data) page and accept the licence yourself.
2. Download the acquisition-quarter file you want to study.
3. Keep it outside version control. The `.gitignore` here excludes `data/`, `work/`, `reports/` and common data formats.

## Source attribution and non-affiliation

Data source: Fannie Mae Single-Family Loan Performance Data. Fannie Mae is not responsible for this analysis and does not endorse it. I am not employed by or affiliated with Fannie Mae.

The file `schemas/primary_113.json` records field positions and types that I transcribed from Fannie Mae's published file layout so the reader can parse the file. Check it against the layout document for your own download; layouts change between releases.

## Responsible use

If you run this pipeline on real data, keep loan-level outputs private, suppress small groups, and check your own licence terms before sharing results.
