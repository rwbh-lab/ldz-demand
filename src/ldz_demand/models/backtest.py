"""
Forecast backtest over a past winter: the live forecast code rerun on every ensemble run of the winter, with
the model and the error pool refitted on gas days before it, and scored by lead day against closed-out actuals.
Nothing from the test winter enters the fit or the error pool.

    python -m ldz_demand.models.backtest refit [--season 2025/26]
    python -m ldz_demand.models.backtest rerun [--season 2025/26] [--start D] [--end D] [--offset] [--spread]
    python -m ldz_demand.models.backtest score [--season 2025/26] [--offset] [--spread] [--leadcorr 2024/25]
    python -m ldz_demand.models.backtest leadcorr --season 2024/25 --from 2025/26
    python -m ldz_demand.models.backtest ensemble [--season 2025/26] [--also-from 2026-10-01]
    python -m ldz_demand.models.backtest bias [--season 2025/26]

1. refit: the final model (fit.MODEL) fitted on usable days before the winter's first gas day (1 Oct), and the
   error pool from the forward out-of-sample residuals (experiment "final", final_predictions.csv) before then.
   A day with one LDZ repaired or missing is kept, that LDZ filled from the other 12 (fill_one_gap).
2. rerun: forecast.forecast() then statistics() for each run, into demand_forecast_daily as source=backtest
   under the model's id (model_id(): cwv-pre-winter-2526, -offset, -spread; docs/models.md). A run already
   there for that model is skipped, so a rerun resumes. Options adjust the ensemble before the model sees it:
   --offset: subtract the ensemble - ERA5 offset per variable and LDZ (models/data/ens_offset_by_ldz.csv);
   --spread: scale each member's distance from the member mean per variable and lead (models/data/ens_spread_scale.csv).
   leadcorr: the season's base rows scaled by lead day with the GB bias line fitted on another winter
   (fit_lead_correction): the out-of-sample test of a lead correction, written as cwv-pre-winter-2425-leadcorr2526.
3. score: the model's rows from demand_forecast_daily against closed-out actuals: P10-P90 coverage, misses each
   side, widths, bias, MAE and a quantile score by area and lead day.
4. ensemble: the ensemble mean and spread per run, LDZ, gas day and lead from the database (one grouped query).
5. bias: ensemble mean - ERA5 by lead (by month, LDZ, forecast temperature and period), the offset per LDZ over
   leads 0-2, and the spread-skill ratio (error of the corrected mean / mean member spread).

Working files go to data/results/winter_<yy><yy>/ (winter_2526 for 2025/26; not committed). The score tables by
lead are copied to models/data/results/winter_<yy><yy>/, kept with the package. Two parameter files are kept with the package and set by hand
from the bias step: ens_offset_by_ldz.csv (from its offsets) and ens_spread_scale.csv (from its spread-skill).
Writes only the backtest rows of demand_forecast_daily (rerun, leadcorr); the other steps read.
"""

import argparse
import logging
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

from ldz_demand import __version__
from ldz_demand.data.datasets import DEMAND_FORECAST_DAILY
from ldz_demand.models import demand, fit, forecast
from ldz_demand.models import results as res

logger = logging.getLogger(__name__)

OFFSET_FILE = fit.DATA_DIR / "ens_offset_by_ldz.csv"   # variable, ldz, offset (ensemble - ERA5)
SPREAD_FILE = fit.DATA_DIR / "ens_spread_scale.csv"    # variable, lead_days, scale
QUANTILES = (5, 10, 25, 50, 75, 90, 95)
OFFSET_LEADS = 2  # the offset is the mean over leads 0-2, where the forecast should be close to ERA5


class Season:
    """A test winter, 1 Oct - 31 Mar, named like the experiments' held-out years ("2025/26")."""

    def __init__(self, name: str = "2025/26"):
        first = int(name.split("/")[0])
        self.name = name
        self.start, self.end = pd.Timestamp(f"{first}-10-01"), pd.Timestamp(f"{first + 1}-03-31")
        self.short = f"{first % 100:02d}{(first + 1) % 100:02d}"  # 2526, as in fit_pre2526.csv
        self.label = f"winter_{self.short}"
        self.work = fit.ex.RESULTS / self.label
        self.kept = res.DATA_DIR / self.label

    @property
    def fit_file(self) -> Path:
        return self.work / f"fit_pre{self.short}.csv"

    @property
    def pool_file(self) -> Path:
        return self.work / f"error_pool_pre{self.short}.csv"


# --- 1. refit -------------------------------------------------------------------------------------------------

def refit(season: Season, frames: dict | None = None) -> dict:
    """The final model fitted on usable days before the season; written to season.fit_file."""
    frames = frames or fit.model_inputs()
    data, weights = {}, {}
    for ldz, d in frames.items():
        train = fit.usable(d) & (d.index < season.start)
        data[ldz] = (d, train)
        weights[ldz] = demand.recency_weights(d.index, train, fit.MODEL.half_life)
    m = fit.MODEL
    fits = demand.fit_joint(data, m.seasonal, m.breaks, weights, m.summer, m.cold, m.extremes, m.solar)
    table = fit.to_frame(fits)
    table["train_from"] = [str(data[z][0].index[data[z][1]].min().date()) for z in fits]
    table["train_to"] = [str(data[z][0].index[data[z][1]].max().date()) for z in fits]
    season.work.mkdir(parents=True, exist_ok=True)
    with open(season.fit_file, "w") as f:
        f.write(fit.HEADER.replace("the fitted LDZ demand model",
                                   f"the LDZ demand model fitted before {season.start:%-d %b %Y} (backtest)"))
        table.to_csv(f, index=False, float_format="%.8g")
    logger.info(f"Refit: all converged {all(x.success for x in fits.values())}; training days per LDZ "
                f"{table['n_train'].min()}-{table['n_train'].max()}, {table['train_from'].min()} to {table['train_to'].max()}")
    return fits


def fill_one_gap(real: pd.DataFrame, seed: int) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Ratios (gas day x LDZ) with days missing exactly one LDZ filled: that LDZ from the other LDZs by least
    squares on the complete days, plus a residual drawn from that fit's own residuals (so its spread and its
    link to the others are kept). Returns (complete days, filled days, the filled days before filling)."""
    clean = real.dropna()
    one_gap = real[real.isna().sum(axis=1) == 1]
    rng = np.random.default_rng(seed)
    filled = one_gap.copy()
    for ldz in one_gap.columns[one_gap.isna().any()]:
        days = one_gap.index[one_gap[ldz].isna()]
        X, y = clean.drop(columns=ldz), clean[ldz]
        A = np.c_[np.ones(len(X)), X]
        beta = np.linalg.lstsq(A, y, rcond=None)[0]
        resid = y - A @ beta
        filled.loc[days, ldz] = (np.c_[np.ones(len(days)), one_gap.loc[days].drop(columns=ldz)] @ beta
                                 + rng.choice(resid.to_numpy(), size=len(days)))
    return clean, filled, one_gap


def error_pool(season: Season, ldzs) -> pd.DataFrame:
    """Forward out-of-sample ratios (actual / predicted - 1) before the season; written to season.pool_file."""
    p = pd.read_csv(fit.ex.RESULTS / "final_predictions.csv", parse_dates=["gas_day"])
    p = p[(p["input"] == "final") & (p["gas_day"] < season.start) & (p["predicted"] > 0)]
    p = p.assign(ratio=p["actual"] / p["predicted"] - 1)
    real = p[~p["repaired"].astype(bool)].pivot(index="gas_day", columns="ldz", values="ratio").reindex(columns=sorted(ldzs))
    clean, filled, one_gap = fill_one_gap(real, seed=int(season.start.strftime("%Y%m%d")))
    wide = pd.concat([clean, filled]).sort_index()
    pool = wide.stack().rename("ratio").reset_index().rename(columns={"level_1": "ldz"})
    gaps = one_gap.stack(future_stack=True).loc[lambda s: s.isna()].index
    pool["filled"] = pool.set_index(["gas_day", "ldz"]).index.isin(gaps)
    pool = pool[["gas_day", "ldz", "ratio", "filled"]].round({"ratio": 5})
    pool.to_csv(season.pool_file, index=False)
    per_ldz = one_gap.isna().sum()
    logger.info(f"Error pool: {len(wide)} days ({wide.index.min().date()} to {wide.index.max().date()}): {len(clean)} "
                f"complete, {len(filled)} with one LDZ filled ({', '.join(f'{z} {n}' for z, n in per_ldz[per_ldz > 0].items())}); "
                f"{len(real) - len(wide)} days with two or more gaps left out")
    return pool


def refit_check(season: Season, fits: dict, frames: dict) -> pd.DataFrame:
    """Per LDZ, the refit on the season with ERA5 weather, against the experiment's forward fold for the season
    (same training years, so they should agree closely) and the live model in sample."""
    fwd = pd.read_csv(fit.ex.RESULTS / "final_predictions.csv", parse_dates=["gas_day"])
    fwd = fwd[(fwd["input"] == "final") & (fwd["held_out"] == season.name)].set_index(["ldz", "gas_day"])["predicted"]
    live = fit.load()
    rows = []
    for ldz, f in fits.items():
        d = frames[ldz]
        win = ((d.index >= season.start) & (d.index <= season.end)
               & d[["target", "t2m", "ws10"]].notna().all(axis=1).to_numpy())
        y = d["target"][win]
        ours = pd.Series(demand.predict(f, d), index=d.index)[win]
        lv = pd.Series(demand.predict(live[ldz], d), index=d.index)[win]
        fw = fwd.xs(ldz, level="ldz").reindex(y.index) if ldz in fwd.index.get_level_values("ldz") else y * np.nan

        def rmse(p):
            return float(np.sqrt(np.nanmean((p - y) ** 2)))
        rows.append({"ldz": ldz, "days": len(y), "rmse_refit": rmse(ours), "rmse_forward_fold": rmse(fw),
                     "rmse_live_insample": rmse(lv), "max_abs_refit_vs_fold": float(np.nanmax(np.abs(ours - fw))),
                     "bias_refit": float((ours - y).mean())})
    check = pd.DataFrame(rows).round(3)
    check.to_csv(season.work / "refit_check.csv", index=False)
    return check


# --- 2. rerun -------------------------------------------------------------------------------------------------

def apply_offset(rows: pd.DataFrame, offset: pd.Series | None) -> pd.DataFrame:
    """Ensemble rows with the offset (indexed variable, ldz) subtracted; variables or LDZs not in it unchanged."""
    if offset is None or rows.empty:
        return rows
    off = pd.MultiIndex.from_arrays([rows["variable"], rows["ldz"]]).map(offset.to_dict().get)
    return rows.assign(value=rows["value"] - pd.Series(off, index=rows.index).astype(float).fillna(0.0))


def apply_spread(rows: pd.DataFrame, spread: pd.Series | None) -> pd.DataFrame:
    """Ensemble rows with each member's distance from the member mean (per run, LDZ, gas day, variable and
    weather variant) multiplied by the scale (indexed variable, lead_days); the mean is unchanged."""
    if spread is None or rows.empty:
        return rows
    key = ["run_date", "ldz", "gas_day", "variable", "membership", "weighting", "method"]
    mean = rows.groupby([k for k in key if k in rows], dropna=False)["value"].transform("mean")
    s = pd.MultiIndex.from_arrays([rows["variable"], rows["lead_days"]]).map(spread.to_dict().get)
    s = pd.Series(s, index=rows.index).astype(float).fillna(1.0)
    return rows.assign(value=mean + s * (rows["value"] - mean))


class AdjustedStore:
    """The store, with ensemble reads adjusted (apply_offset, then apply_spread) and forecast.history()'s read of
    earlier runs' t2m_heat (about 80 s a run from MySQL) served from one read of every run in the window.
    The history keeps only the offset: it uses earlier runs' ensemble mean, which the spread doesn't change."""

    def __init__(self, store, first_run, last_run, offset=None, spread=None):
        from ldz_demand.data.datasets import ENS_LDZ_DAILY

        self.store, self.dataset, self.offset, self.spread = store, ENS_LDZ_DAILY, offset, spread
        t = time.monotonic()
        first = (pd.Timestamp(first_run) - pd.Timedelta(days=forecast.HISTORY_DAYS)).date()
        t2m = store.read(ENS_LDZ_DAILY, start=first, end=pd.Timestamp(last_run).date(),
                         membership=fit.ex.INPUTS[fit.MODEL.input][0], variable="t2m_heat")
        t2m["run_date"] = pd.to_datetime(t2m["run_date"])
        self.t2m = apply_offset(t2m, offset)
        logger.info(f"Cached {len(self.t2m)} t2m_heat rows ({self.t2m['run_date'].nunique()} runs) "
                    f"in {time.monotonic() - t:.0f} s")

    def read(self, dataset, start=None, end=None, **filters):
        if dataset is self.dataset and filters.get("variable") == "t2m_heat" and start is not None and end is not None:
            rd = self.t2m["run_date"]
            return self.t2m[(rd >= pd.Timestamp(start)) & (rd <= pd.Timestamp(end))].copy()
        rows = self.store.read(dataset, start=start, end=end, **filters)
        return apply_spread(apply_offset(rows, self.offset), self.spread) if dataset is self.dataset else rows

    def __getattr__(self, name):
        return getattr(self.store, name)


def read_offset(path=OFFSET_FILE) -> pd.Series:
    return pd.read_csv(path).set_index(["variable", "ldz"])["offset"]


def read_spread(path=SPREAD_FILE) -> pd.Series:
    return pd.read_csv(path).set_index(["variable", "lead_days"])["scale"]


def model_id(season: Season, offset: bool = False, spread: bool = False, leadcorr: "Season | None" = None) -> str:
    """The backtest's model id in demand_forecast_daily: the model fitted before the season, and the ensemble
    adjustments applied (an adjusted model is a new model: docs/models.md); leadcorr: the winter whose GB bias
    line scales the forecast by lead day."""
    return (f"cwv-pre-winter-{season.short}" + ("-offset" if offset else "") + ("-spread" if spread else "")
            + (f"-leadcorr{leadcorr.short}" if leadcorr else ""))


def backtest_rows(store, season: Season, model: str, start=None, end=None, **filters) -> pd.DataFrame:
    """The model's backtest rows for the season's runs (or start to end)."""
    return store.read(DEMAND_FORECAST_DAILY, start=pd.Timestamp(start or season.start).date(),
                      end=pd.Timestamp(end or season.end).date(), source="backtest", model=model, **filters)


def rerun(season: Season, start=None, end=None, offset=None, spread=None) -> int:
    """Forecast each run from start to end (default the season) into demand_forecast_daily; returns failures."""
    from ldz_demand.config import create_config
    from ldz_demand.data.store import get_store

    start, end = pd.Timestamp(start or season.start), pd.Timestamp(end or season.end)
    model = model_id(season, offset is not None, spread is not None)
    if offset is not None:
        logger.info(f"Ensemble offsets subtracted: {offset.round(2).to_dict()}")
    if spread is not None:
        logger.info(f"Member spread scaled: {spread.to_dict()}")
    base = get_store(create_config())
    done = backtest_rows(base, season, model, start, end, ldz="GB", statistic="p50", lead_days=0)
    done = {pd.Timestamp(d).date().isoformat() for d in done["run_date"].unique()}
    store = AdjustedStore(base, start, end, offset, spread)
    fits = fit.load(season.fit_file)
    inputs = fit.model_inputs(store=store)  # ERA5 only; history() hides what a run couldn't have had
    pool = forecast.error_pool(pd.read_csv(season.pool_file, parse_dates=["gas_day"]))
    logger.info(f"Model {model}; error pool {len(pool)} days ({pool.index.min().date()} to {pool.index.max().date()})"
                f"; {len(done)} runs already in {DEMAND_FORECAST_DAILY.name}")
    runs = [d.date().isoformat() for d in pd.date_range(start, end)]
    failed = 0
    for i, run in enumerate(runs, 1):
        if run in done:
            continue
        t = time.monotonic()
        try:
            fc = forecast.forecast(run, fits, inputs, store)
            st = forecast.statistics(fc, pool).assign(source="backtest", model=model, release=__version__)
            base.write(DEMAND_FORECAST_DAILY, st, on_conflict="replace")
            gb0 = forecast.summary(st).query("ldz == 'GB' and lead_days == 0").iloc[0]
            logger.info(f"[{i}/{len(runs)}] {run}: {fc['bridged_days'].iloc[0]} warm-up days bridged; GB lead 0 "
                        f"P10 {gb0['p10']:.0f} P50 {gb0['p50']:.0f} P90 {gb0['p90']:.0f}; {time.monotonic() - t:.0f} s")
        except Exception as exc:  # noqa: BLE001 - keep going; a rerun retries what failed
            failed += 1
            logger.error(f"[{i}/{len(runs)}] {run}: FAILED {exc!r}")
    logger.info(f"rerun: done, {failed} failed")
    return failed


# --- 3. score -------------------------------------------------------------------------------------------------

SCORE_COLUMNS = {"n": ("in80", "size"), "cover_80": ("in80", "mean"), "below_p10": ("below_p10", "mean"),
                 "above_p90": ("above_p90", "mean"), "cover_90": ("in90", "mean"),
                 "weather_cover_80": ("w_in80", "mean"), "width_80": ("width_80", "mean"),
                 "weather_width_80": ("weather_width_80", "mean"), "bias": ("bias", "mean"), "mae": ("mae", "mean"),
                 "qscore": ("qscore", "mean")}


# --- lead correction: one line per winter, fitted on GB, the same for every LDZ ---------------------------------

def fit_lead_correction(scores: pd.DataFrame) -> pd.DataFrame:
    """A straight line through GB's P50 bias by lead day (scores_by_lead: bias = (p50 - actual) / actual), and the
    factor that removes it, 1 / (1 + line). Fitted on GB: each LDZ's own bias beyond the shared part did not
    carry from one winter to the next (2024/25 vs 2025/26), so one factor per lead applies to every LDZ, which
    keeps GB the sum of the LDZs."""
    gb = scores[scores["ldz"] == "GB"].sort_values("lead_days")
    slope, intercept = np.polyfit(gb["lead_days"], gb["bias"], 1)
    line = intercept + slope * gb["lead_days"]
    return pd.DataFrame({"lead_days": gb["lead_days"].to_numpy(), "bias": gb["bias"].to_numpy(),
                         "line": line.round(5).to_numpy(), "factor": (1 / (1 + line)).round(5).to_numpy(),
                         "intercept": round(intercept, 5), "slope": round(slope, 5)})


def apply_lead_correction(rows: pd.DataFrame, correction: pd.DataFrame) -> pd.DataFrame:
    """Forecast rows with every value scaled by its lead day's factor. Every statistic stored (mean, percentiles,
    weather P10/P90) scales with demand, so this equals scaling each member in the forecast. Period means span
    several leads and are left out."""
    rows = rows[~rows["statistic"].str.startswith("period_")]
    factor = rows["lead_days"].map(correction.set_index("lead_days")["factor"])
    if factor.isna().any():
        raise ValueError(f"No lead correction for lead days {sorted(rows.loc[factor.isna(), 'lead_days'].unique())}")
    return rows.assign(value=(rows["value"] * factor).round(2))


def leadcorr(season: Season, train: Season, store=None) -> int:
    """The season's base backtest rows scaled with the lead correction fitted on the train winter's base scores
    (its kept scores_by_lead.csv), written as model_id(season, leadcorr=train). Returns the rows written."""
    from ldz_demand.config import create_config
    from ldz_demand.data.store import get_store

    if train.name == season.name:
        raise SystemExit("Fit the lead correction on another winter than the one it is tested on")
    correction = fit_lead_correction(pd.read_csv(train.kept / "scores_by_lead.csv"))
    correction.to_csv(train.kept / "lead_correction.csv", index=False)
    logger.info(f"Lead correction from {train.name}: GB bias {correction['intercept'].iloc[0]:+.4f} "
                f"{correction['slope'].iloc[0]:+.4f} x lead; factor {correction['factor'].iloc[0]:.4f} at lead 0, "
                f"{correction['factor'].iloc[-1]:.4f} at lead {correction['lead_days'].iloc[-1]}")
    store = store or get_store(create_config())
    base = backtest_rows(store, season, model_id(season))
    if base.empty:
        raise SystemExit(f"No backtest rows for {model_id(season)}: run the rerun step first")
    model = model_id(season, leadcorr=train)
    out = apply_lead_correction(base, correction).assign(model=model, release=__version__)
    n = store.write(DEMAND_FORECAST_DAILY, out, on_conflict="replace")
    logger.info(f"{model}: {out['run_date'].nunique()} runs, {n} rows")
    return n


def score_rows(x: pd.DataFrame) -> pd.DataFrame:
    """Forecast rows (forecast.summary() with an actual column) with the per-row scores added."""
    a = x["actual"]
    x = x.copy()
    x["in80"] = (a >= x["p10"]) & (a <= x["p90"])
    x["below_p10"], x["above_p90"] = a < x["p10"], a > x["p90"]
    x["in90"] = (a >= x["p05"]) & (a <= x["p95"])
    x["w_in80"] = (a >= x["weather_p10"]) & (a <= x["weather_p90"])
    x["width_80"] = (x["p90"] - x["p10"]) / a
    x["weather_width_80"] = (x["weather_p90"] - x["weather_p10"]) / a
    x["bias"] = (x["p50"] - a) / a
    x["mae"] = (x["p50"] - a).abs() / a
    pinball = sum(np.maximum(q / 100 * (a - x[f"p{q:02d}"]), (q / 100 - 1) * (a - x[f"p{q:02d}"])) for q in QUANTILES)
    x["qscore"] = pinball / len(QUANTILES) / a
    return x


def scores_by_lead(x: pd.DataFrame) -> pd.DataFrame:
    """Scores by area (each LDZ, GB, and "LDZs": the 13 pooled) and lead day."""
    by_area = x.groupby(["ldz", "lead_days"]).agg(**SCORE_COLUMNS).reset_index()
    pooled = x[x["ldz"] != "GB"].groupby("lead_days").agg(**SCORE_COLUMNS).reset_index().assign(ldz="LDZs")
    return pd.concat([by_area, pooled], ignore_index=True).round(4)


def score(season: Season, model: str, actuals: pd.DataFrame | None = None, store=None) -> pd.DataFrame:
    """Scores of the model's backtest rows against closed-out (D+6) actuals; writes scored and score tables
    (suffix from the id: scores_by_lead.csv, scores_by_lead_offset.csv, scores_by_lead_leadcorr2526.csv, ...)."""
    from ldz_demand.config import create_config
    from ldz_demand.data.store import get_store

    suffix = model.removeprefix(model_id(season)).replace("-", "_")
    stats = backtest_rows(store or get_store(create_config()), season, model)
    if stats.empty:
        raise SystemExit(f"No backtest rows for {model}: run the rerun step first")
    stats["run_date"], stats["gas_day"] = pd.to_datetime(stats["run_date"]), pd.to_datetime(stats["gas_day"])
    fc = forecast.summary(stats[~stats["statistic"].str.startswith("period_")])
    act = forecast.actuals(since=season.start.date().isoformat()) if actuals is None else actuals
    act = act[~act["provisional"]][["gas_day", "ldz", "actual"]]
    x = fc.merge(act, on=["gas_day", "ldz"], how="inner")
    x.to_csv(season.work / f"scored{suffix}.csv.gz", index=False)
    scores = scores_by_lead(score_rows(x))
    scores.to_csv(season.work / f"scores_by_lead{suffix}.csv", index=False)
    season.kept.mkdir(parents=True, exist_ok=True)
    scores.to_csv(season.kept / f"scores_by_lead{suffix}.csv", index=False)
    show = ["lead_days", "n", *list(SCORE_COLUMNS)[1:]]
    for area in ("GB", "LDZs"):
        print(f"\n{area}  ({model}, winter {season.name}, {x['run_date'].nunique()} runs, closed-out actuals)")
        print(scores[scores["ldz"] == area][show].to_string(index=False))
    return scores


# --- 4. ensemble mean and spread; 5. bias ----------------------------------------------------------------------

def ensemble_means(season: Season, also_from=None) -> pd.DataFrame:
    """Ensemble mean and member sd per run, LDZ, gas day and lead (0-13), gas-weighted sampled members, for the
    season's runs and, with also_from, every run since then. One grouped query on the database."""
    import sqlalchemy as sa

    from ldz_demand.db.connection import DbSettings, create_engine

    period = "run_date BETWEEN :start AND :end" + (" OR run_date >= :also" if also_from else "")
    q = sa.text(f"""SELECT run_date, ldz, gas_day, lead_days, variable, AVG(value) ens_mean, STDDEV_SAMP(value) ens_sd
        FROM ens_ldz_daily WHERE ({period}) AND membership = 'sampled' AND weighting = 'gas'
        AND variable IN ('t2m_heat', 't2m', 'ws10') AND lead_days <= 13
        GROUP BY run_date, ldz, gas_day, lead_days, variable""")
    params = {"start": season.start.date(), "end": season.end.date(), "also": also_from}
    with create_engine(DbSettings.from_env()).connect() as conn:
        conn.execute(sa.text("SET SESSION TRANSACTION READ ONLY"))
        df = pd.read_sql(q, conn, params=params)
    season.work.mkdir(parents=True, exist_ok=True)
    df.to_csv(season.work / "ens_member_means.csv.gz", index=False)
    logger.info(f"Ensemble means: {len(df)} rows, {df['run_date'].nunique()} runs")
    return df


def ensemble_bias(season: Season, means: pd.DataFrame | None = None, frames: dict | None = None) -> pd.DataFrame:
    """Ensemble mean - ERA5 per row of ensemble_means(), with a period column (the season, or later runs)."""
    e = pd.read_csv(season.work / "ens_member_means.csv.gz", parse_dates=["run_date", "gas_day"]) if means is None else means
    frames = frames or fit.model_inputs()
    era = pd.concat({z: f[["t2m", "t2m_flat", "ws10"]] for z, f in frames.items()}, names=["ldz", "gas_day"]).reset_index()
    era = era.rename(columns={"t2m": "t2m_heat", "t2m_flat": "t2m"}).melt(["ldz", "gas_day"], var_name="variable",
                                                                          value_name="era5")
    era["gas_day"] = pd.to_datetime(era["gas_day"])
    x = e.merge(era, on=["ldz", "gas_day", "variable"]).dropna(subset=["era5"])
    x["bias"] = x["ens_mean"] - x["era5"]
    in_season = x["run_date"].between(season.start, season.end)
    x["period"] = np.where(in_season, f"winter {season.name}", "later runs")
    x.to_csv(season.work / "ens_bias_rows.csv.gz", index=False)
    return x


def offsets(x: pd.DataFrame, period: str) -> pd.DataFrame:
    """The offset per variable and LDZ: mean ensemble - ERA5 over leads 0-OFFSET_LEADS in the period."""
    near = x[(x["period"] == period) & (x["lead_days"] <= OFFSET_LEADS) & x["variable"].isin(["t2m_heat", "ws10"])]
    return near.groupby(["variable", "ldz"])["bias"].mean().round(2).rename("offset").reset_index()


def spread_skill(x: pd.DataFrame, offset: pd.Series) -> pd.DataFrame:
    """Per variable, period and lead: RMSE of the offset-corrected ensemble mean against ERA5, over the mean member
    sd. Above 1 the members are too close together; below 1, too far apart."""
    x = apply_offset(x.rename(columns={"ens_mean": "value"}), offset)
    x = x.assign(err2=(x["value"] - x["era5"]) ** 2)
    g = x.groupby(["variable", "period", "lead_days"]).agg(mse=("err2", "mean"), spread=("ens_sd", "mean"))
    return (np.sqrt(g["mse"]) / g["spread"]).round(2).rename("ratio").reset_index()


def bias_report(season: Season) -> None:
    """Prints the bias checks and writes the offsets and spread-skill for the season to season.work."""
    x = ensemble_bias(season)
    pd.set_option("display.width", 250)
    leads = [0, 2, 4, 6, 8, 10, 13]
    period = f"winter {season.name}"
    w = x[(x["period"] == period) & (x["variable"] == "t2m_heat") & x["lead_days"].isin(leads)]
    print(f"1. t2m_heat ensemble mean - ERA5 (C) by month of gas day, {period}")
    print(w.pivot_table(index=w["gas_day"].dt.strftime("%Y-%m"), columns="lead_days", values="bias").round(2).to_string())
    print(f"\n2. t2m_heat ensemble mean - ERA5 (C) by LDZ, {period}")
    print(w.pivot_table(index="ldz", columns="lead_days", values="bias").round(2).to_string())
    print(f"\n3. t2m_heat ensemble mean - ERA5 (C) by forecast temperature (ensemble mean), {period}")
    w = w.assign(fc_bin=pd.cut(w["ens_mean"], [-10, 2, 4, 6, 8, 10, 25]))
    print(w.pivot_table(index="fc_bin", columns="lead_days", values="bias", observed=True).round(2).to_string())
    print("\n4. ensemble mean - ERA5 by lead and period")
    t = x[x["lead_days"].isin(leads)].pivot_table(index=["variable", "period"], columns="lead_days", values="bias")
    print(t.round(2).to_string())
    off = offsets(x, period)
    off.to_csv(season.work / "ens_offset_by_ldz.csv", index=False)
    print(f"\n5. offset per LDZ (leads 0-{OFFSET_LEADS}, {period}); the one in use is {OFFSET_FILE.name}")
    print(off.pivot(index="ldz", columns="variable", values="offset").to_string())
    ss = spread_skill(x, off.set_index(["variable", "ldz"])["offset"])
    ss.to_csv(season.work / "spread_skill.csv", index=False)
    print(f"\n6. spread-skill (error of the corrected mean / member spread); the scales in use are {SPREAD_FILE.name}")
    print(ss[ss["variable"] != "t2m"].pivot_table(index=["variable", "period"], columns="lead_days",
                                                  values="ratio").to_string())


# --- command line ---------------------------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ldz_demand.models.backtest", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="step", required=True)
    for name in ("refit", "rerun", "leadcorr", "score", "ensemble", "bias"):
        p = sub.add_parser(name)
        p.add_argument("--season", default="2025/26", help="the test winter, e.g. 2025/26")
        if name == "rerun":
            p.add_argument("--start", help="first run date (default 1 Oct)")
            p.add_argument("--end", help="last run date (default 31 Mar)")
            p.add_argument("--offset", nargs="?", const=OFFSET_FILE, help=f"subtract offsets (default {OFFSET_FILE.name})")
            p.add_argument("--spread", nargs="?", const=SPREAD_FILE, help=f"scale member spread (default {SPREAD_FILE.name})")
        if name == "score":
            p.add_argument("--offset", action="store_true", help="the model with offsets (as rerun --offset)")
            p.add_argument("--spread", action="store_true", help="the model with the spread scaled (as rerun --spread)")
            p.add_argument("--leadcorr", metavar="WINTER", help="the model with the lead correction from this winter")
        if name == "leadcorr":
            p.add_argument("--from", dest="train", required=True, help="the winter the correction is fitted on")
        if name == "ensemble":
            p.add_argument("--also-from", help="also every run from this date (e.g. later live runs)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    season = Season(args.season)
    if args.step == "refit":
        frames = fit.model_inputs()
        fits = refit(season, frames)
        error_pool(season, fits)
        print(refit_check(season, fits, frames).to_string(index=False))
    elif args.step == "rerun":
        return 1 if rerun(season, args.start, args.end, read_offset(args.offset) if args.offset else None,
                          read_spread(args.spread) if args.spread else None) else 0
    elif args.step == "score":
        score(season, model_id(season, args.offset, args.spread, Season(args.leadcorr) if args.leadcorr else None))
    elif args.step == "leadcorr":
        leadcorr(season, Season(args.train))
    elif args.step == "ensemble":
        ensemble_means(season, args.also_from)
    else:
        bias_report(season)
    return 0


if __name__ == "__main__":
    sys.exit(main())
