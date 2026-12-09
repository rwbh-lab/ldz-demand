-- 008_demand_forecast_provenance.sql
-- demand_forecast_daily records model results from more than one source: the daily job's live forecasts and
-- backtests (past runs rerun with a model fitted before them). Each row says where it came from:
--   source   live | backtest
--   model    the full model id, e.g. cwv-2026-10-14 (the CWV model fitted on 14 Oct 2026); an adjusted
--            model is a new id, not a new column
--   release  the package version that wrote the row (NULL: written before this column existed)
-- source and model join the key, so one run can hold a live forecast and backtests of several models.

ALTER TABLE `demand_forecast_daily`
  ADD COLUMN `source` VARCHAR(16) NOT NULL DEFAULT 'live' AFTER `unit`,
  ADD COLUMN `release` VARCHAR(32) NULL AFTER `model`;

-- the model column held the fit date alone
UPDATE `demand_forecast_daily` SET `model` = CONCAT('cwv-', `model`) WHERE `model` REGEXP '^[0-9]{4}-[0-9]{2}-[0-9]{2}$';

ALTER TABLE `demand_forecast_daily`
  MODIFY COLUMN `model` VARCHAR(64) NOT NULL,
  DROP PRIMARY KEY,
  ADD PRIMARY KEY (`run_date`, `run_hour`, `gas_day`, `ldz`, `statistic`, `source`, `model`);
