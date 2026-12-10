import numpy as np
import pandas as pd
import pytest

from ldz_demand.models import backtest as bt


def test_season_dates_and_folders():
    s = bt.Season("2025/26")
    assert (s.start, s.end) == (pd.Timestamp("2025-10-01"), pd.Timestamp("2026-03-31"))
    assert s.label == "winter_2526" and s.fit_file.name == "fit_pre2526.csv"
    assert s.work.parts[-3:] == ("data", "results", "winter_2526")


def test_fill_one_gap_fills_only_days_missing_one_ldz():
    rng = np.random.default_rng(0)
    base = rng.normal(0, 0.03, 200)
    real = pd.DataFrame({k: base + rng.normal(0, 0.005, 200) for k in "ABCD"},
                        index=pd.date_range("2024-01-01", periods=200))
    real.iloc[:5, 0] = np.nan          # five days missing A only: filled
    real.iloc[5:7, [1, 2]] = np.nan    # two days missing two LDZs: left out
    clean, filled, one_gap = bt.fill_one_gap(real, seed=1)
    assert len(clean) == 193 and len(filled) == 5 and not filled.isna().any().any()
    assert one_gap["A"].isna().all()
    # filled from the others, which move with A: close to the common part
    assert np.abs(filled["A"] - base[:5]).max() < 0.03
    same, _, _ = bt.fill_one_gap(real, seed=1)
    pd.testing.assert_frame_equal(same, clean)


def _ensemble():
    rows = [{"run_date": "2025-12-01", "ldz": ldz, "gas_day": "2025-12-03", "lead_days": 2, "variable": v,
             "membership": "sampled", "weighting": "gas", "method": "daily", "member": m, "value": value}
            for ldz in ("SC", "SE") for v in ("t2m_heat", "ssrd") for m, value in enumerate([1.0, 2.0, 6.0], 1)]
    return pd.DataFrame(rows)


def test_offset_subtracts_per_variable_and_ldz():
    rows = _ensemble()
    out = bt.apply_offset(rows, pd.Series({("t2m_heat", "SC"): -0.5}).rename_axis(["variable", "ldz"]))
    moved = (rows["variable"] == "t2m_heat") & (rows["ldz"] == "SC")
    assert np.allclose(out.loc[moved, "value"], rows.loc[moved, "value"] + 0.5)
    assert np.allclose(out.loc[~moved, "value"], rows.loc[~moved, "value"])


def test_spread_scales_distance_from_the_mean_and_keeps_the_mean():
    rows = _ensemble()
    out = bt.apply_spread(rows, pd.Series({("t2m_heat", 2): 0.5}).rename_axis(["variable", "lead_days"]))
    t = out[(out["variable"] == "t2m_heat") & (out["ldz"] == "SC")]["value"].to_numpy()
    assert np.allclose(t, [2.0, 2.5, 4.5])  # mean 3, distances halved
    other = out["variable"] == "ssrd"
    assert np.allclose(out.loc[other, "value"], rows.loc[other, "value"])


def test_scores_count_coverage_misses_and_pool_the_ldzs():
    q = {f"p{p:02d}": [90.0, 90.0, 900.0] for p in bt.QUANTILES}
    for p, v in ((10, 95.0), (50, 100.0), (90, 105.0), (95, 110.0)):
        q[f"p{p:02d}"] = [v, v, v * 10]
    x = pd.DataFrame({"ldz": ["SC", "SE", "GB"], "lead_days": 0, "actual": [100.0, 120.0, 1000.0],
                      "weather_p10": [98.0, 98.0, 990.0], "weather_p90": [102.0, 102.0, 1010.0], **q})
    s = bt.scores_by_lead(bt.score_rows(x)).set_index("ldz")
    assert s.loc["SC", "cover_80"] == 1 and s.loc["SE", "above_p90"] == 1 and s.loc["GB", "cover_80"] == 1
    assert s.loc["LDZs", "n"] == 2 and s.loc["LDZs", "cover_80"] == 0.5
    assert s.loc["SC", "bias"] == 0 and s.loc["SE", "bias"] == pytest.approx(round(-20 / 120, 4))


def test_model_ids_name_the_fit_and_the_adjustments():
    s = bt.Season("2025/26")
    assert bt.model_id(s) == "cwv-pre-winter-2526"
    assert bt.model_id(s, offset=True) == "cwv-pre-winter-2526-offset"
    assert bt.model_id(s, offset=True, spread=True) == "cwv-pre-winter-2526-offset-spread"


class _Store:
    """read() filters canned demand_forecast_daily rows like the database (run_date range, equality filters)."""

    def __init__(self, rows):
        self.rows = rows

    def read(self, dataset, start=None, end=None, **filters):
        df = self.rows
        df = df[(df["run_date"] >= pd.Timestamp(start)) & (df["run_date"] <= pd.Timestamp(end))]
        for k, v in filters.items():
            df = df[df[k] == v]
        return df.copy()


def test_score_reads_only_the_models_backtest_rows(tmp_path):
    s = bt.Season("2025/26")
    s.work, s.kept = tmp_path / "work", tmp_path / "kept"
    s.work.mkdir()
    stats = [f"p{p:02d}" for p in bt.QUANTILES] + ["weather_p10", "weather_p90"]

    def rows(source, model, value):
        return [{"run_date": pd.Timestamp("2025-12-01"), "gas_day": pd.Timestamp("2025-12-01"), "lead_days": 0,
                 "ldz": "SC", "statistic": st, "value": value, "source": source, "model": model} for st in stats]
    store = _Store(pd.DataFrame(rows("backtest", "cwv-pre-winter-2526-offset", 100.0)
                                + rows("backtest", "cwv-pre-winter-2526", 50.0) + rows("live", "cwv-2026-10-14", 70.0)))
    actuals = pd.DataFrame({"gas_day": [pd.Timestamp("2025-12-01")], "ldz": ["SC"], "actual": [100.0],
                            "provisional": [False]})
    scores = bt.score(s, "cwv-pre-winter-2526-offset", actuals, store).set_index("ldz")
    assert scores.loc["SC", "n"] == 1 and scores.loc["SC", "bias"] == 0   # only the offset model's rows (100)
    assert (s.kept / "scores_by_lead_offset.csv").exists()
    with pytest.raises(SystemExit):
        bt.score(s, "cwv-pre-winter-2526-spread", actuals, store)   # nothing rerun for it
