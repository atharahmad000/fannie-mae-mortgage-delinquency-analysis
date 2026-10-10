# Pipeline guide

Five stages, each a module in `src/`. Run commands from the repository root. Python 3.12, standard library only.

| Stage | Module | Reads | Writes |
|---|---|---|---|
| 1. Bounded reader check | `src/loan_reader.py` | First *N* records of the raw file | Aggregate quality report |
| 2. Coverage audit | `src/coverage_audit.py` | Whole raw file, one pass | Audit database, coverage report |
| 3. Delinquency metrics | `src/delinquency_metrics.py` | Raw file once (two fields), then SQLite only | Metrics panel, metrics report |
| 4. Segment analysis | `src/segment_analysis.py` | Raw file once (baseline attributes), then SQLite only | Segment baseline, segment report |
| 5. Dashboard export | `src/dashboard_export.py` | Saved aggregate reports | Two aggregate CSVs for Power BI |

## Before you start

1. Obtain the data from Fannie Mae under its licence (see `DATA_NOTICE.md`).
2. Place it at `data/raw/2025Q1.csv`, or set `LOAN_DATA_FILE`. See `config.example.env`.
3. Run the tests: `python -m unittest discover -s tests -t .`

Working databases contain loan-level data. They are written to `work/`, which Git ignores. Keep them private.

## Commands

```bash
mkdir -p work reports

# 1. Check the reader against the first 1,000 records
python -m src.loan_reader --input data/raw/2025Q1.csv --max-rows 1000 --report reports/reader_sample.json

# 2. Full coverage audit (long-running; resumable with --resume)
python -m src.coverage_audit --input data/raw/2025Q1.csv --full \
    --checkpoint work/coverage_audit.sqlite --report reports/coverage_audit.json

# 3. Delinquency metrics: extract once, then analyse from SQLite
python -m src.delinquency_metrics --extract --input data/raw/2025Q1.csv \
    --audit work/coverage_audit.sqlite --database work/delinquency_panel.sqlite \
    --report reports/delinquency_metrics.json

# 4. Segment analysis
python -m src.segment_analysis prepare
python -m src.segment_analysis extract --input data/raw/2025Q1.csv
python -m src.segment_analysis analyze

# 5. Aggregate export for Power BI
python -m src.dashboard_export
```

Report paths must be new files. The scripts refuse to overwrite an existing report or the input.

## Design notes

- **Bounded by default.** The reader has no unlimited mode; a full pass must be requested explicitly.
- **Resumable.** The coverage audit commits in batches and can continue after an interruption. On resume it re-reads and verifies the committed prefix before continuing.
- **One raw pass per need.** Later stages reuse SQLite and verify every source-row fingerprint against the audit.
- **Aggregate-only outputs.** Reports and exports contain counts and rates, never loan identifiers.

## Known constraints

- **Cohort-specific configuration.** The scripts assume the 2025 Q1 cohort and its reporting months. Other quarters need those dates changed in `coverage_audit.py`, `segment_analysis.py` and `dashboard_export.py`.
- **Stage 5 needs one extra input.** `dashboard_export.py` reads `reports/ltv_mix_check.json`, a small composition table that was produced by a one-off query not included here. Without it, stage 5 stops.
- **Published code path.** File locations and a few cohort-specific constants were generalised for this release. The unit tests pass on the released code; the full pipeline was not re-run end to end on the source file after that change.
- **Layout drift.** `schemas/primary_113.json` reflects the layout I transcribed. Verify it against the layout document for your download.
