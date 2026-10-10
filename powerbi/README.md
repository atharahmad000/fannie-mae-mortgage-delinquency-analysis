# Power BI

| File | Contents |
|---|---|
| `measures.dax` | The 32 report-level DAX measures, exported as text |

The Power BI project itself (`.pbip` report and semantic model) is **not** included. Its cached model holds the aggregate tables, which are not redistributed. See [`DATA_NOTICE.md`](../DATA_NOTICE.md).

To rebuild the report on your own licensed data:

1. Run the pipeline through stage 5 ([`docs/PIPELINE.md`](../docs/PIPELINE.md)) to produce `dashboard_facts.csv` and `dashboard_dimensions.csv`.
2. Import both into Power BI Desktop and relate them on `slice_key` (many facts to one dimension).
3. Add the measures from `measures.dax`.
4. Build the pages described in [`docs/DASHBOARD.md`](../docs/DASHBOARD.md), using the page images in [`assets/`](../assets) as a guide.
