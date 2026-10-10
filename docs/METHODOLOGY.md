# Methodology

This document defines each measure, its numerator and denominator, and the choices behind it. It contains no cohort results.

## Source fields

The pipeline reads Fannie Mae's Single-Family Loan Performance file by position. The measures depend on:

| Purpose | Field |
|---|---|
| Loan key (kept private, never exported) | Loan identifier |
| Calendar | Monthly reporting period |
| Payment status | Current loan delinquency status: `00` current, `01`-`99` months delinquent, `XX` unknown |
| Exposure | Current actual unpaid principal balance (UPB) |
| Exits | Zero-balance code and effective date |
| Loan age | Reported loan age, origination date, first payment date |
| Segment attributes | Borrower credit score at origination, original loan-to-value, debt-to-income, occupancy, loan purpose |

"30+ days past due" means a status of `01` or higher. An unknown status is never treated as current.

## The observation anchor

Month 0 is the first reporting month in which a loan appears in the file.

- This is **first observation**, not origination and not a certified acquisition date.
- Some loans are first observed after their first scheduled payment. Their earlier history is unseen, so the measure is first *observed* delinquency, not lifetime first delinquency.
- Follow-up windows are equal in length for every loan. Loans are therefore compared over the same follow-up time, not at the same loan age or in the same calendar months.

## Measures

### 1. First-entry incidence

- **Eligible baseline:** loans that are current and not removed at month 0. Loans already delinquent at month 0 are excluded and counted separately.
- **Event:** the first reported 30+ status in months 1 to H, for H = 6 and H = 12.
- **Rate:** events divided by the eligible baseline. Each loan counts once.

### 2. Competing exits

A loan that prepays, matures or is repurchased before any delinquency has left the risk set without the event.

- These loans stay in the baseline denominator. They are not treated as defaults and not assumed to have stayed current.
- Exit counts are reported next to each incidence figure.
- The reported rate is therefore a cumulative proportion of the starting cohort. It is not the rate among loans that remained outstanding.
- A month-by-month risk-set calculation is run alongside. Where there is no unexplained censoring, it equals events divided by baseline, which is the reconciliation the pipeline asserts.
- If an event and an exit fall in the same month, the event takes priority; the opposite ordering is reported as a sensitivity.

### 3. Monthly arrears rate

Loans with status `01`-`99` divided by loans with a known status and no effective removal in that month. Removal records are counted separately rather than kept in the denominator.

This is a stock measure. In a fixed cohort it rises with seasoning and changes as loans leave, so it is not a like-for-like trend.

### 4. Balance-weighted rate

Delinquent eligible UPB divided by total eligible UPB, held in integer cents.

Balances are masked early in a loan's life. The pipeline excludes, in order: loans with inconsistent date or age histories, missing age, the first six months after first observation, reported age of six months or less, and missing or non-positive balances. The age boundary is a conservative screen based on rounding patterns observed in the data, not an official specification. A zero denominator yields "unavailable", never zero.

### 5. Monthly transition rate

- **Denominator:** loans current and not removed in month *t* with a known, unremoved status in month *t* + 1.
- **Numerator:** those reported 30+ in month *t* + 1.

This is conditional on the loan being observed in both months. It can include loans re-entering delinquency after curing, unlike first-entry incidence.

### 6. Segment comparison

First-entry incidence by band of credit score, loan-to-value, debt-to-income, occupancy and loan purpose.

- Bands are analyst-defined for comparison. They are not underwriting rules.
- Relative risk is each band's incidence divided by a stated reference band within the same attribute.
- Missing values are kept as their own group, not imputed or dropped.
- Selected two-attribute combinations are reported only above minimum loan and event counts.
- All comparisons are unadjusted. They describe association, not cause.

## Disclosure control

Before anything leaves the working database as an aggregate:

- A segment must meet minimum counts of loans, events and non-events, otherwise it is suppressed.
- Where one suppressed group could be recovered by subtraction from a total, a further group is suppressed.
- Suppressed and unavailable values are exported as blank, never zero, and the dashboard measures preserve that.

## Validation

- The reader checks every record against the positional layout and reports rejects instead of skipping them.
- The coverage audit confirms one record per loan per month, no internal gaps, and that every exit is dated.
- Each stage matches a fingerprint of every source row against the audit, so later stages cannot silently read a different file.
- Aggregates must partition exactly: events + exits + event-free = baseline, and segment totals must equal the cohort total.
- Unit tests run on synthetic records and cover invalid values, masking boundaries, censoring, gaps, event/exit ties and resume-after-crash behaviour.

## What this method does not do

- It does not estimate default, loss or loss severity.
- It does not adjust for confounding or estimate causal effects.
- It does not predict future delinquency; no model is fitted.
- It does not support claims about loans outside the selected cohort.
