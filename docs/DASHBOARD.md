# Dashboard notes

The Power BI report has three pages on a 1280 x 900 canvas. Page images are in `assets/`. The report file and its data are not published (see `DATA_NOTICE.md`).

## Data model

Two aggregate tables, joined on `slice_key`. No loan-level data reaches Power BI.

| Table | Grain | Key columns |
|---|---|---|
| `dashboard_facts` | One row per metric, slice and period | `slice_key`, `report_month`, `first_observed_month`, `horizon_months`, `numerator`, `denominator`, `eligible_loans`, `competing_exits`, `baseline_excluded`, `status`, `display_note` |
| `dashboard_dimensions` | One row per slice | `slice_key`, `family`, `metric`, `scope`, `attribute`, `segment`, `unit`, `definition`, `reference_label` |

`status` is one of `Available`, `Unavailable` or `Suppressed`. Unavailable and suppressed rows carry blank numerators and denominators.

## Measure design

All measures are in [`powerbi/measures.dax`](../powerbi/measures.dax). The central guard is:

```dax
Valid Cell = COUNTROWS(dashboard_facts) = 1 && SELECTEDVALUE(dashboard_facts[status]) = "Available"
```

Every rate, count and tooltip measure returns blank unless `Valid Cell` is true. This gives three properties:

- Suppressed and unavailable values display as blank, never as zero.
- Rows are never summed across overlapping segments or periods.
- A visual that loses its single-row context shows nothing instead of a misleading total.

Balances are stored in integer cents and converted for display only. Heatmap shading is driven by a measure, so thresholds live in one place.

## Pages

### 1. Early Delinquency Overview

*How large is early delinquency, and is it moving?*

- Six- and twelve-month first-entry incidence, each with its competing-exit count
- Latest monthly snapshot by loan count and by balance, driven by a reporting-month selector
- Arrears stock over time, with a note on cohort seasoning and partial balance coverage
- First-entry rate by entry month at equal follow-up
- Monthly transition indicator
- A short recommended-actions panel

### 2. Risk Drivers & Interactions

*Which characteristics separate higher-risk loans?*

- Loan share against event share by credit-score band
- A credit-score by loan-to-value comparison with conditional shading
- Incidence by debt-to-income, occupancy and loan purpose on a shared scale
- Notes defining relative risk, reference groups and suppressed categories

### 3. Monitoring Priorities

*Where should review effort go, and with what caveats?*

- Candidate segments plotted by size and incidence
- Evidence-backed monitoring recommendations
- A comparison table against the whole cohort
- Coverage, missingness and interpretation limits stated on the page

## Presentation rules followed

- Every page states its denominator and the descriptive-only caveat.
- Headline rates use two decimals; three are used where figures are compared exactly.
- Candidate segments overlap, and the page says they must not be added together.
- Abbreviations are defined where they first appear.
