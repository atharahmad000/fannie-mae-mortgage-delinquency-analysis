# Early Mortgage Delinquency Risk Analysis

**A tested Python pipeline and three-page Power BI report for measuring how quickly a newly acquired mortgage cohort falls behind on payments, and which loan characteristics mark the groups that need closer monitoring.**

Independent research by [Athar Ahmad](https://www.linkedin.com/in/athar-ahmad-2385112ba) using Fannie Mae's publicly released Single-Family Loan Performance Data. I am not employed by or affiliated with Fannie Mae, and this work is not endorsed by it.

> **What is and is not in this repository.** The code, tests, methodology, summary results and dashboard pages are published here as non-commercial research. The dataset and all loan-level records are **not**: the data licence restricts redistribution. See [DATA_NOTICE.md](DATA_NOTICE.md).

## Business problem

A mortgage investor or servicer needs an early read on a new cohort of loans:

- How many loans become delinquent in their first months, measured on a clock that is the same for every loan?
- Is the stock of arrears growing because loans are deteriorating, or simply because the cohort is ageing?
- Which borrower and loan characteristics separate the groups that deserve closer review?

Portfolio-level arrears rates answer these poorly. They mix new and seasoned loans and silently drop loans that prepay. This project builds the measures needed to answer them properly, with every numerator, denominator and exclusion stated.

**Stakeholder:** a credit-risk or portfolio-surveillance team deciding where to focus early-payment monitoring.

## Dataset

| | |
|---|---|
| Source | [Fannie Mae Single-Family Loan Performance Data](https://capitalmarkets.fanniemae.com/credit-risk-transfer/fannie-mae-single-family-loan-performance-data) |
| Cohort studied | 2025 Q1 acquisition file, followed monthly from January 2025 to March 2026 |
| Scale | 192,096 mortgages, 2,584,320 loan-month records |
| Population | A selected set of conventional, fully amortising, fixed-rate single-family loans |
| Format | Pipe-delimited, 113 positional fields, no header |
| Access | Free registration with Fannie Mae; you accept the licence yourself |

The data are not included here. Results describe one selected cohort and should not be generalised to all US mortgages.

## Methodology

| Measure | Definition |
|---|---|
| First-entry incidence | Share of loans that are current when first observed and are first reported 30+ days past due within the next 6 or 12 months |
| Competing exits | Loans that prepay or are repurchased before any delinquency stay in the denominator and are reported separately; they are never treated as defaults |
| Monthly arrears rate | Loans 30+ past due divided by outstanding loans with a known status |
| Balance-weighted rate | Delinquent unpaid balance divided by eligible unpaid balance, excluding early months where balances are masked |
| Monthly transition rate | Loans current one month and 30+ past due the next, among loans observed in both |
| Segment comparison | Incidence by credit score, loan-to-value, debt-to-income, occupancy and loan purpose, with unadjusted relative risk against a stated reference group |

Design choices that matter:

- **Fixed follow-up clock.** Windows begin the month after a loan is first observed, so every loan is compared over the same follow-up time. This is not time since origination.
- **Nothing dropped silently.** Each aggregate carries its exclusion counts, and partitions must sum exactly (events + exits + event-free = baseline).
- **Small cells suppressed.** Segments below a minimum size are withheld, with complementary suppression so they cannot be recovered by subtraction.
- **Descriptive only.** No causal adjustment and no predictive model. Delinquency is payment strain, not default or loss.

Full definitions: [docs/METHODOLOGY.md](docs/METHODOLOGY.md).

## Key findings

All figures are descriptive, unadjusted rates for this cohort.

| Measure | Result |
|---|---|
| First reported 30+ days past due within six months of first observation | **2.13%** (4,083 of 191,626 initially-current loans) |
| First reported 30+ within twelve months | **3.91%** (7,496 of 191,626) |
| Left before any delinquency (prepaid or repurchased) | 3.1% within six months, 11.7% within twelve |
| Outstanding loans 30+ past due, March 2026 | **1.43%** of loans, **1.35%** of eligible balance |

**1. Credit score is the clearest early-delinquency signal.**
Six-month incidence is 7.62% for scores of 300-659 against 1.03% for 780-850. Loans below 700 are 11.9% of the cohort but 32.3% of six-month first delinquencies. The contrast holds in each entry month.

**2. Low loan-to-value alone does not establish low repayment risk when credit scores are weak.**
Loans at 96-97% LTV show lower incidence than those at or below 80% (1.64% against 2.18%), but that group is almost entirely purchase loans with few low-score borrowers. Among scores of 300-659, loans at or below 80% LTV still show 7.26%.

**3. Cash-out refinancing and debt burden mark a sizeable monitoring group.**
Cash-out loans show 3.02%, 1.57 times purchase loans. Cash-out combined with a 44-50% debt-to-income ratio reaches 3.39%. Investment properties are a further monitored segment at 3.18%.

These groups overlap and must not be added together. Small groups are suppressed and not reported.

## Monitoring design

The report is built to support four practices rather than one headline number:

- Benchmark each cohort on the same fixed follow-up clock.
- Monitor by segment, not a single pooled rate.
- Track the monthly transition rate alongside cohort seasoning, so an ageing cohort is not mistaken for deterioration.
- Report loan-count and balance-weighted rates together.

## Power BI dashboard

Three pages, built on a two-table aggregate model that contains no loan-level data.

| Page | Question it answers |
|---|---|
| 1. Early Delinquency Overview | How large is early delinquency, and is it moving? |
| 2. Risk Drivers & Interactions | Which characteristics separate higher-risk loans? |
| 3. Monitoring Priorities | Where should review effort go, and with what caveats? |

### Page 1 - Early Delinquency Overview

![Early Delinquency Overview](assets/page1_overview.png)

### Page 2 - Risk Drivers & Interactions

![Risk Drivers and Interactions](assets/page2_risk_drivers.png)

### Page 3 - Monitoring Priorities

![Monitoring Priorities](assets/page3_monitoring.png)

The report's DAX measures are in [powerbi/measures.dax](powerbi/measures.dax). Each returns blank unless exactly one valid aggregate row is selected, so suppressed and unavailable values never appear as zero and nothing is summed across overlapping segments. Details: [docs/DASHBOARD.md](docs/DASHBOARD.md).

## Technology

| Area | Tools |
|---|---|
| Processing and analysis | Python 3.12, standard library only (`sqlite3`, `decimal`, `hashlib`, `csv`, `argparse`) |
| Storage | SQLite working databases, kept outside version control |
| Testing | `unittest`, 68 synthetic-data tests |
| Reporting | Power BI Desktop (PBIP project format), DAX |

## Reproduce

```bash
git clone https://github.com/atharahmad000/fannie-mae-mortgage-delinquency-analysis.git
cd fannie-mae-mortgage-delinquency-analysis
python -m unittest discover -s tests -t .
```

The tests use synthetic records only and need no data download.

To run the pipeline on real data, obtain the file from Fannie Mae under its licence, place it at `data/raw/2025Q1.csv` (or set `LOAN_DATA_FILE`), and follow [docs/PIPELINE.md](docs/PIPELINE.md). Working databases and reports are written to `work/` and `reports/`, both ignored by Git.

## Limitations and responsible interpretation

- Results are descriptive and unadjusted. Differences between segments may reflect credit, purpose, servicer or calendar mix.
- A 30+ day delinquency is not a default, foreclosure or credit loss.
- The follow-up clock starts at first observation. Earlier payment history is unseen for loans first observed after their first scheduled payment.
- Prepayments shrink the population over time; long-horizon rates are shares of the starting cohort.
- Early balances are masked in the source, so balance-weighted rates are unavailable or partial in early months.
- The published population is selected and can be revised by the source.
- The pipeline is configured for the 2025 Q1 cohort. Other quarters need the cohort dates in the scripts adjusted.

## Repository layout

```
src/        pipeline modules (reader, coverage audit, metrics, segments, dashboard export)
tests/      synthetic-data unit tests
schemas/    positional layout used by the reader
docs/       methodology, pipeline guide, dashboard notes
powerbi/    DAX measures and model notes
assets/     dashboard page images
```

## Licence

Code is released under the [MIT Licence](LICENSE). That licence covers my code only. It grants no rights to Fannie Mae's data, which remains subject to Fannie Mae's own terms.

---

Athar Ahmad · [GitHub](https://github.com/atharahmad000) · [LinkedIn](https://www.linkedin.com/in/athar-ahmad-2385112ba)
