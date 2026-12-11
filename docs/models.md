# Models

Every row of `demand_forecast_daily` names the model that made it. This is the list of model ids, what
each one is, and where its rows come from.

| Column | Meaning |
|---|---|
| `source` | `live`: the daily job's forecast, made on the day from that day's ensemble run. `backtest`: a past run forecast again afterwards |
| `model` | The model id below. Part of the key: one run can hold a live forecast and backtests of several models |
| `release` | The package version that wrote the row. Empty for rows written before 0.3.0 |

The dashboard and the daily job read `source = 'live'` only.

## Rules

- **A changed model is a new id.** A refit, or any change to the inputs or outputs (a correction to the
  ensemble, a transformation of the results), gets a new `model` id. The table records results, not model
  features, so it has no column for adjustments.
- **The id says the model and, for a fit, when it was fitted:** `cwv-<fit date>` for the live model.
  Backtest ids say what they were fitted before, e.g. `cwv-pre-winter-2526`.
- **A backtest never overwrites a live forecast.** They differ in `source`, so both rows are kept.

## The models

| Model | Source | Runs | What it is |
|---|---|---|---|
| `cwv-2026-10-14` | live | from 13 Oct 2026 | The final CWV model ([methodology.md](methodology.md)), fitted on 14 Oct 2026 on every usable day up to then, with its error pool from the out-of-sample residuals |
| `cwv-2026-10-14` | backtest | 1 Oct 2025 – 26 Feb 2026 | The same model on the 2025/26 winter's runs (release 0.2.0). **In sample**: the fit includes that winter, so these rows flatter the model. Kept for comparison, not for scoring |
| `cwv-pre-winter-2526` | backtest | 2025/26 winter | The same model fitted only on days before 1 Oct 2025, with the error pool from before then. Out of sample: nothing from the winter enters the fit or the error pool |
| `cwv-pre-winter-2526-offset` | backtest | 2025/26 winter | `cwv-pre-winter-2526`, with the ensemble corrected before the model sees it: the mean ensemble − ERA5 difference over leads 0–2, per variable and LDZ, subtracted from every member |
| `cwv-pre-winter-2526-offset-spread` | backtest | 2025/26 winter | `cwv-pre-winter-2526-offset`, with each member's distance from the member mean also scaled per variable and lead, so the spread matches the error of the corrected mean |

| `cwv-pre-winter-2425` | backtest | 2024/25 winter | The same model fitted only on days before 1 Oct 2024, with the error pool from before then (one year, from 1 Oct 2023) |
| `cwv-pre-winter-2425-leadcorr2526` | backtest | 2024/25 winter | `cwv-pre-winter-2425` with every value scaled by lead day by 1 / (1 + a straight line through the 2025/26 winter's GB P50 bias by lead). One factor per lead for GB and every LDZ, so GB stays their sum. Out of sample: the correction comes from the other winter |
| `cwv-pre-winter-2526-leadcorr2425` | backtest | 2025/26 winter | The same the other way round: `cwv-pre-winter-2526` scaled with the line from 2024/25 |

The offset and the spread scale were set from the 2025/26 winter's own ensemble and ERA5, so those two
adjustments are in sample, even though the model fit is not. The lead corrections are fitted on GB, not per
LDZ: each LDZ's bias beyond the shared part did not carry from one winter to the next.
