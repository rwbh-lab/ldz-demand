from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from ldz_demand.data.ingest.ecmwf_ens import (ENSIngestor, IncompleteStep, archived_runs, check_step, crop, has_extremes, load_run,
                                             parse_steps)

AREA = [61, -8.5, 49.5, 2.0]
RUN = datetime(2026, 10, 12, 0)


def global_step(step: int, members=(1, 2, 3)) -> xr.Dataset:
    """A step shaped like the open-data fields: a wider grid than GB, latitudes north to south."""
    lat = np.arange(63.0, 47.75, -0.25)
    lon = np.arange(-12.0, 4.25, 0.25)
    shape = (len(members), len(lat), len(lon))
    dims = ("number", "latitude", "longitude")
    return xr.Dataset(
        {"t2m": (dims, np.full(shape, 280.15 + step / 10)),
         "u10": (dims, np.full(shape, 3.0)),
         "v10": (dims, np.full(shape, 4.0)),
         "ssrd": (dims, np.full(shape, 100.0 * 3600 * step)),          # 100 W m-2 all the time, accumulated
         "tp": (dims, np.full(shape, 0.0005 * step)),                    # 0.5 mm an hour, accumulated
         "tmin": (dims, np.full(shape, np.nan if step == 0 else 275.15)),
         "tmax": (dims, np.full(shape, np.nan if step == 0 else 285.15))},
        coords={"number": list(members), "latitude": lat, "longitude": lon,
                "step": np.timedelta64(step, "h"), "valid_time": np.datetime64(RUN) + np.timedelta64(step, "h")})


class FakeClient:
    def __init__(self, fail_at: int | None = None, latest: datetime = RUN):
        self.requests, self.fail_at, self._latest = [], fail_at, latest

    def retrieve(self, target, step, **request):
        if step == self.fail_at:
            raise ConnectionError("network dropped")
        self.requests.append((step, request))
        Path(target).write_text(str(step))  # stands in for the GRIB download

    def latest(self, **request):
        return self._latest


def read_fake(path: Path) -> xr.Dataset:
    return global_step(int(Path(path).read_text()))


def ingestor(tmp_path, client, steps=(0, 3, 360)):
    return ENSIngestor(tmp_path / "raw", AREA, steps=list(steps), client=client, reader=read_fake, members=3, pause=0, retry_wait=0)


def test_parse_steps():
    steps = parse_steps("0-144/3,150-360/6")
    assert len(steps) == 85 and steps[:3] == [0, 3, 6] and steps[48:51] == [144, 150, 156] and steps[-1] == 360
    assert parse_steps("0, 24-48/24") == [0, 24, 48]


def test_pull_crops_each_step_to_gb_and_keeps_no_global_files(tmp_path):
    client = FakeClient()
    path = ingestor(tmp_path, client).pull(RUN)

    assert path == tmp_path / "raw" / "ecmwf_ens" / "2026" / "ens_gb_20261012_00z.nc"
    ds = xr.open_dataset(path)
    assert dict(ds.sizes) == {"step": 3, "number": 3, "latitude": 47, "longitude": 43}
    assert float(ds["latitude"][0]) == 61.0 and float(ds["longitude"][0]) == -8.5
    assert ds["t2m"].dtype == np.float32 and ds.attrs["run"] == "2026-10-12T00:00Z"
    assert [s for s, _ in client.requests] == [0, 3, 360]
    assert client.requests[0][1]["type"] == "pf" and client.requests[0][1]["param"] == ["2t", "10u", "10v"]  # step 0
    assert client.requests[1][1]["param"] == ["2t", "10u", "10v", "ssrd", "tp", "mn2t3", "mx2t3"]
    assert client.requests[2][1]["param"] == ["2t", "10u", "10v", "ssrd", "tp", "mn2t6", "mx2t6"]
    assert not list((tmp_path / "raw").rglob("*.grib2")) and not (tmp_path / "raw" / "ecmwf_ens" / "partial" / "20261012_00z").exists()


def test_an_interrupted_run_resumes_from_its_saved_steps(tmp_path):
    with pytest.raises(ConnectionError):
        ingestor(tmp_path, FakeClient(fail_at=360)).pull(RUN)
    assert not archived_runs(tmp_path / "raw")  # no run file until every step is in
    saved = sorted(p.name for p in (tmp_path / "raw" / "ecmwf_ens" / "partial" / "20261012_00z").glob("*.nc"))
    assert saved == ["step_000.nc", "step_003.nc"]

    client = FakeClient()
    ingestor(tmp_path, client).pull(RUN)
    assert [s for s, _ in client.requests] == [360]  # only the missing step is downloaded again
    assert list(archived_runs(tmp_path / "raw")) == [RUN]


def test_refresh_fetches_missing_recent_runs_and_carries_on_past_failures(tmp_path):
    ing = ingestor(tmp_path, FakeClient(latest=datetime(2026, 10, 13)), steps=(0,))
    ing.pull(datetime(2026, 10, 12))  # already archived

    calls = []
    original = ing.pull

    def pull(run):
        calls.append(run)
        if run == datetime(2026, 10, 10):
            raise ValueError("no longer on the portal")
        return original(run)

    ing.pull = pull
    done = ing.refresh(days_back=3)
    assert calls == [datetime(2026, 10, 10), datetime(2026, 10, 11), datetime(2026, 10, 13)]
    assert len(done) == 2 and set(archived_runs(tmp_path / "raw")) == {datetime(2026, 10, d) for d in (11, 12, 13)}


def test_crop_handles_0_to_360_longitudes_and_refuses_a_short_grid():
    ds = global_step(0)
    shifted = ds.assign_coords(longitude=ds["longitude"] % 360).sortby("longitude")
    out = crop(shifted, AREA)
    assert out.sizes["longitude"] == 43 and float(out["longitude"].min()) == -8.5
    with pytest.raises(ValueError, match="expected"):
        crop(ds.sel(latitude=slice(60, 50)), AREA)


def test_load_run_gives_era5_conventions(tmp_path):
    ingestor(tmp_path, FakeClient()).pull(RUN)
    ds = load_run(tmp_path / "raw", RUN)
    assert set(ds.data_vars) == {"t2m", "u10", "v10", "ws10", "ssrd", "tp", "tmin", "tmax"} and "time" in ds.dims
    assert np.isnan(ds["ssrd"].isel(time=0)).all() and np.isnan(ds["tmin"].isel(time=0)).all()
    assert np.allclose(ds["ssrd"].isel(time=slice(1, None)), 100.0)        # mean W m-2 over each period
    assert np.allclose(ds["tp"].isel(time=1), 1.5) and np.allclose(ds["tp"].isel(time=2), 178.5)  # mm: 3 h, 357 h
    assert np.allclose(ds["tmin"].isel(time=1), 2.0) and np.allclose(ds["tmax"].isel(time=1), 12.0)
    assert pd.Timestamp(ds["time"].values[-1]) == pd.Timestamp("2026-10-27 00:00")  # 360 h after the run
    assert float(ds["t2m"].isel(time=0).mean()) == pytest.approx(7.0, abs=1e-4)  # 280.15 K
    assert np.allclose(ds["ws10"], 5.0)


def test_steps_download_in_parallel_and_still_archive_in_order(tmp_path):
    import threading
    import time

    class SlowClient(FakeClient):
        def __init__(self):
            super().__init__()
            self.lock, self.active, self.most = threading.Lock(), 0, 0

        def retrieve(self, target, step, **request):
            with self.lock:
                self.active += 1
                self.most = max(self.most, self.active)
            time.sleep(0.05)
            super().retrieve(target=target, step=step, **request)
            with self.lock:
                self.active -= 1

    client = SlowClient()
    ing = ENSIngestor(tmp_path / "raw", AREA, steps=[0, 3, 6, 9, 12, 15], client=client, reader=read_fake, members=3,
                      pause=0, downloads=3)
    ds = xr.open_dataset(ing.pull(RUN))
    assert client.most == 3                                   # three at once, never more
    assert ds["step"].values.astype("timedelta64[h]").astype(int).tolist() == [0, 3, 6, 9, 12, 15]
    assert not list((tmp_path / "raw").rglob("*.grib2"))


class FlakyClient(FakeClient):
    """Fails each step's first `failures` attempts, leaving a half-written file, then works."""

    def __init__(self, failures: int):
        super().__init__()
        self.failures, self.attempts = failures, {}

    def retrieve(self, target, step, **request):
        self.attempts[step] = self.attempts.get(step, 0) + 1
        if self.attempts[step] <= self.failures:
            Path(target).write_bytes(b"")                 # what a stalled download leaves behind
            raise TimeoutError("timed out")
        super().retrieve(target, step, **request)


def test_a_stalled_step_is_retried_and_the_run_completes(tmp_path):
    client = FlakyClient(failures=2)
    path = ingestor(tmp_path, client).pull(RUN)
    assert path.exists() and client.attempts == {0: 3, 3: 3, 360: 3}
    assert not list((tmp_path / "raw").rglob("*.grib2"))


def test_a_step_failing_every_attempt_stops_the_run_and_keeps_its_saved_steps(tmp_path):
    from ldz_demand.data.ingest import ecmwf_ens

    with pytest.raises(TimeoutError):
        ingestor(tmp_path, FlakyClient(failures=ecmwf_ens.STEP_ATTEMPTS), steps=(0,)).pull(RUN)
    assert not archived_runs(tmp_path / "raw")
    assert not list((tmp_path / "raw").rglob("*.grib2"))     # no half-written file left to resume from


def test_downloads_time_out_instead_of_hanging(tmp_path):
    import socket

    from ldz_demand.data.ingest import ecmwf_ens

    ingestor(tmp_path, FakeClient(), steps=(0,)).pull(RUN)
    assert socket.getdefaulttimeout() == ecmwf_ens.SOCKET_TIMEOUT_S


def test_the_client_downloads_with_a_read_timeout():
    import ecmwf.opendata.client

    from ldz_demand.data.ingest import ecmwf_ens

    ENSIngestor(Path("/tmp"), AREA, source="ecmwf").client  # a real client: patches the download function
    assert ecmwf.opendata.client.download.keywords["timeout"] == ecmwf_ens.SOCKET_TIMEOUT_S


# --- past runs from a mirror ---------------------------------------------------------------------

class ThrottledClient(FakeClient):
    """Answers each step's first `throttles` attempts the way S3 does when requests come too fast."""

    def __init__(self, throttles: int):
        super().__init__()
        self.throttles, self.attempts = throttles, {}

    def retrieve(self, target, step, **request):
        self.attempts[step] = self.attempts.get(step, 0) + 1
        if self.attempts[step] <= self.throttles:
            raise RuntimeError("503 Server Error: Slow Down for url: https://ecmwf-forecasts.s3.amazonaws.com/x")
        super().retrieve(target, step, **request)


def throttled_ingestor(tmp_path, client, steps=(0, 3)):
    return ENSIngestor(tmp_path / "raw", AREA, steps=list(steps), client=client, reader=read_fake, members=3, pause=0,
                       retry_wait=0, throttle_wait=0)


def test_is_throttled_recognises_slow_down_answers_only():
    from ldz_demand.data.ingest.ecmwf_ens import is_throttled

    class HTTPError(Exception):
        def __init__(self, status):
            super().__init__("error")
            self.response = type("R", (), {"status_code": status})()

    assert is_throttled(HTTPError(503)) and is_throttled(HTTPError(429))
    assert is_throttled(RuntimeError("<Code>SlowDown</Code><Message>Please reduce your request rate.</Message>"))
    assert not is_throttled(HTTPError(404)) and not is_throttled(TimeoutError("timed out"))


def test_a_throttled_step_is_tried_past_the_ordinary_retry_limit(tmp_path):
    from ldz_demand.data.ingest import ecmwf_ens

    client = ThrottledClient(throttles=ecmwf_ens.STEP_ATTEMPTS + 1)  # more than an ordinary failure gets
    path = throttled_ingestor(tmp_path, client).pull(RUN)
    assert path.exists() and set(client.attempts.values()) == {ecmwf_ens.STEP_ATTEMPTS + 2}


def test_a_step_throttled_every_attempt_stops_the_run(tmp_path):
    from ldz_demand.data.ingest import ecmwf_ens

    client = ThrottledClient(throttles=ecmwf_ens.THROTTLE_ATTEMPTS)
    with pytest.raises(RuntimeError, match="Slow Down"):
        throttled_ingestor(tmp_path, client, steps=(0,)).pull(RUN)
    assert client.attempts == {0: ecmwf_ens.THROTTLE_ATTEMPTS} and not archived_runs(tmp_path / "raw")


def test_backfill_fetches_each_day_oldest_first_skips_archived_and_carries_on_past_failures(tmp_path):
    ing = ingestor(tmp_path, FakeClient(), steps=(0,))
    ing.pull(datetime(2025, 12, 2))  # already archived

    calls, dropped = [], set()
    original = ing.pull

    def pull(run):
        calls.append(run)
        if run == datetime(2025, 12, 3) and run not in dropped:  # fails the first time only
            dropped.add(run)
            raise ConnectionError("network dropped")
        return original(run)

    ing.pull = pull
    done, failed = ing.backfill(datetime(2025, 11, 30), datetime(2025, 12, 4))
    assert calls == [datetime(2025, 11, 30), datetime(2025, 12, 1), datetime(2025, 12, 3), datetime(2025, 12, 4)]
    assert failed == [datetime(2025, 12, 3)] and len(done) == 3
    assert set(archived_runs(tmp_path / "raw")) == {datetime(2025, 11, 30), datetime(2025, 12, 1),
                                                    datetime(2025, 12, 2), datetime(2025, 12, 4)}

    calls.clear()  # the same command again fetches only what is missing
    done, failed = ing.backfill(datetime(2025, 11, 30), datetime(2025, 12, 4))
    assert calls == [datetime(2025, 12, 3)] and not failed


def test_backfill_command_defaults_to_the_aws_mirror_and_takes_downloads(monkeypatch):
    from ldz_demand.data.ingest import ecmwf_ens

    seen = {}

    def backfill(self, start, end):
        seen.update(source=self.source, downloads=self.downloads, start=start, end=end)
        return [], [start]

    monkeypatch.setattr(ecmwf_ens.ENSIngestor, "backfill", backfill)
    assert ecmwf_ens.main(["backfill", "2025-10-01", "2026-03-31", "--downloads", "2"]) == 1  # a failure -> 1
    assert seen == {"source": "aws", "downloads": 2, "start": datetime(2025, 10, 1), "end": datetime(2026, 3, 31)}


def test_check_step_catches_missing_and_all_nan_members_but_not_step_0_extremes():
    check_step(global_step(0), 0, members=3)                   # tmin/tmax NaN at step 0 is expected
    check_step(global_step(3), 3, members=3)
    with pytest.raises(IncompleteStep, match="2 of 3 members"):
        check_step(global_step(3, members=(1, 3)), 3, members=3)
    ds = global_step(3)
    ds["tp"][1] = np.nan                                       # what a skipped GRIB message leaves
    with pytest.raises(IncompleteStep, match=r"tp members \[2\]"):
        check_step(ds, 3, members=3)


def test_a_step_decoded_incomplete_is_downloaded_again(tmp_path):
    reads = {}

    def read_once_short(path):
        step = int(Path(path).read_text())
        reads[step] = reads.get(step, 0) + 1
        return global_step(step, members=(1, 2) if step == 3 and reads[step] == 1 else (1, 2, 3))

    client = FakeClient()
    ing = ENSIngestor(tmp_path / "raw", AREA, steps=[0, 3, 360], client=client, reader=read_once_short,
                      members=3, pause=0, retry_wait=0)
    path = ing.pull(RUN)
    assert path.exists() and [s for s, _ in client.requests].count(3) == 2 and reads == {0: 1, 3: 2, 360: 1}
    assert xr.open_dataset(path).sizes["number"] == 3


def test_a_step_always_decoding_incomplete_stops_the_run_and_keeps_the_good_steps(tmp_path):
    from ldz_demand.data.ingest import ecmwf_ens

    def read_short(path):
        step = int(Path(path).read_text())
        return global_step(step, members=(1, 2) if step == 3 else (1, 2, 3))

    client = FakeClient()
    ing = ENSIngestor(tmp_path / "raw", AREA, steps=[0, 3, 6, 9], client=client, reader=read_short,
                      members=3, pause=0, retry_wait=0, downloads=1)
    with pytest.raises(IncompleteStep):
        ing.pull(RUN)
    assert [s for s, _ in client.requests].count(3) == ecmwf_ens.STEP_ATTEMPTS
    assert not archived_runs(tmp_path / "raw") and (ing.partial_dir(RUN) / "step_000.nc").exists()
    assert not list((tmp_path / "raw").rglob("*.grib2"))


def test_with_a_scratch_folder_the_global_files_never_touch_the_archive(tmp_path):
    seen = []

    class Recording(FakeClient):
        def retrieve(self, target, step, **request):
            seen.append(Path(target).parent)
            super().retrieve(target, step, **request)

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    ing = ENSIngestor(tmp_path / "raw", AREA, steps=[0, 3], client=Recording(), reader=read_fake, members=3,
                      pause=0, retry_wait=0, scratch=scratch)
    assert ing.pull(RUN).exists()
    assert seen and all(p.parent == scratch for p in seen)
    assert not list(scratch.iterdir())                         # its temporary folder is removed


def test_a_run_before_the_extremes_were_published_is_archived_without_them(tmp_path):
    early = datetime(2024, 10, 1)

    def read_early(path):  # what read_step gives when the extremes aren't in the download: NaN throughout
        ds = global_step(int(Path(path).read_text()))
        return ds.assign(tmin=ds["tmin"] * np.nan, tmax=ds["tmax"] * np.nan)

    client = FakeClient()
    ing = ENSIngestor(tmp_path / "raw", AREA, steps=[0, 3, 360], client=client, reader=read_early, members=3, pause=0,
                      retry_wait=0)
    path = ing.pull(early)
    assert [r["param"] for _, r in client.requests][1:] == [["2t", "10u", "10v", "ssrd", "tp"]] * 2  # not asked for
    assert "tmin" not in xr.open_dataset(path) and "mn2t" not in xr.open_dataset(path).attrs["params"]
    ds = load_run(tmp_path / "raw", early)
    assert {"t2m", "ssrd", "tp"} <= set(ds.data_vars) and "tmin" not in ds


def test_extremes_are_checked_only_for_runs_that_have_them():
    ds = global_step(3)
    ds["tmin"][:], ds["tmax"][:] = np.nan, np.nan
    check_step(ds, 3, members=3, extremes=False)
    with pytest.raises(IncompleteStep, match="tmin"):
        check_step(ds, 3, members=3)
    assert has_extremes(datetime(2024, 11, 13)) and not has_extremes(datetime(2024, 11, 12))
    assert has_extremes(None)
