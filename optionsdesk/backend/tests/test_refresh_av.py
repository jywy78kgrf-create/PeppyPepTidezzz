"""
The Alpha Vantage refresh: append fresh dated chains + daily prices to the
stores research reads, without disturbing what's already there.

  * AV HISTORICAL_OPTIONS rows map onto the store's canonical columns, with the
    underlying close joined from TIME_SERIES_DAILY.
  * New days are APPENDED (old row groups kept intact, one row group per new
    day, same schema) and ChainStore reads them like imported data.
  * Equity is extended (never with today's forming bar); a stale 'delisted'
    stamp is cleared.
  * Re-running is a no-op (resumable); throttles retry, bad days skip, a dead
    key stops the run but keeps what was already fetched.

Run from optionsdesk/backend:  python -m pytest tests/test_refresh_av.py -q
No network: a fake client stands in for the API; httpx is monkeypatched.
"""
from __future__ import annotations

from datetime import date

import httpx
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from optdesk.contracts import OptionType
from optdesk.data import refresh_av as R
from optdesk.data.import_data import PARQUET_SCHEMA
from optdesk.data.loader import ChainStore
from optdesk.live.alpha_vantage import AlphaVantage

OLD_DAYS = ["2026-06-29", "2026-06-30", "2026-07-01"]
NEW_DAYS = ["2026-07-02", "2026-07-06", "2026-07-07"]  # 07-03 holiday, weekend
MORE_DAYS = NEW_DAYS + ["2026-07-08", "2026-07-09", "2026-07-10", "2026-07-13"]


def _old_rows(day: str) -> list[dict]:
    return [
        {"ticker": "IBM", "asof": day, "expiry": "2026-08-21", "strike": k,
         "option_type": t, "bid": 1.0, "ask": 1.2, "last": 1.1, "volume": 10.0,
         "open_interest": 100.0, "implied_volatility": 0.25, "delta": 0.5,
         "gamma": 0.01, "theta": -0.02, "vega": 0.1, "rho": 0.01,
         "underlying_close": 250.0}
        for k in (240.0, 250.0) for t in ("C", "P")
    ]


def _write_store(tmp_path):
    chains, equity, universe = (tmp_path / "chains", tmp_path / "equity",
                                tmp_path / "universe")
    for d in (chains, equity, universe):
        d.mkdir()
    # chain file exactly as import_data writes it: fixed schema, zstd, a day per group
    w = pq.ParquetWriter(chains / "IBM.parquet", PARQUET_SCHEMA, compression="zstd")
    for day in OLD_DAYS:
        w.write_table(pa.Table.from_pylist(_old_rows(day), schema=PARQUET_SCHEMA))
    w.close()
    pd.DataFrame({
        "date": OLD_DAYS, "open": [249.0] * 3, "high": [251.0] * 3,
        "low": [248.0] * 3, "close": [250.0] * 3, "adj_close": [250.0] * 3,
        "volume": [1e6] * 3,
    }).to_parquet(equity / "IBM.parquet", index=False)
    pd.DataFrame({"ticker": ["IBM", "XOM"], "listed": ["2024-01-02"] * 2,
                  "delisted": ["2026-07-01", ""], "sector": ["", ""]}
                 ).to_csv(universe / "universe.csv", index=False)
    return chains, equity, universe


def _av_row(day: str, strike: float, kind: str) -> dict:
    """One contract in AV's native HISTORICAL_OPTIONS JSON shape (all strings)."""
    return {"contractID": f"IBM260918{kind[0].upper()}{int(strike * 1000):08d}",
            "symbol": "IBM", "expiration": "2026-09-18", "strike": f"{strike:.2f}",
            "type": kind, "last": "4.10", "mark": "4.05", "bid": "4.00",
            "bid_size": "12", "ask": "4.10", "ask_size": "9", "volume": "37",
            "open_interest": "1450", "date": day, "implied_volatility": "0.27311",
            "delta": "0.51234", "gamma": "0.01822", "theta": "-0.08311",
            "vega": "0.42200", "rho": "0.15100"}


class FakeAV:
    """Stands in for AlphaVantage: a daily calendar + per-day raw API payloads."""

    def __init__(self, days=NEW_DAYS, errors=None, empty=(), empty_once=(),
                 relabel=None, note="success"):
        self.days = list(days)
        self.errors = {k: list(v) for k, v in (errors or {}).items()}
        self.empty = set(empty)            # always an empty chain
        self.empty_once = set(empty_once)  # empty the first time only (AV hiccup)
        self.relabel = dict(relabel or {})  # day asked -> date stamped on the rows
        self.note = note
        self.calls: list[tuple[str, str]] = []
        self.configured = True

    def quote(self, symbol):
        return {"symbol": symbol, "price": 600.0}

    def daily(self, symbol, outputsize="compact"):
        all_days = OLD_DAYS + self.days
        return pd.DataFrame({
            "date": [date.fromisoformat(d) for d in all_days],
            "open": 255.0, "high": 262.0, "low": 254.0,
            "close": [250.0] * len(OLD_DAYS) + [260.0 + i for i in range(len(self.days))],
            "volume": 2_000_000,
        })

    def _get(self, params):
        assert params["function"] == "HISTORICAL_OPTIONS"
        assert params["datatype"] == "json"
        day = params["date"]
        self.calls.append((params["symbol"], day))
        pending = self.errors.get(day)
        if pending:
            return {"error": pending.pop(0)}
        if day in self.empty or day in self.empty_once:
            self.empty_once.discard(day)
            return {"endpoint": "Historical Options", "message": self.note, "data": []}
        stamp = self.relabel.get(day, day)
        return {"endpoint": "Historical Options", "message": "success",
                "data": [_av_row(stamp, k, t) for k in (255.0, 260.0, 265.0)
                         for t in ("call", "put")]}


def _run(av, dirs, **kw):
    chains, equity, universe = dirs
    kw.setdefault("end", date(2026, 7, 7))
    return R.refresh(av, ["IBM"], chains_dir=chains, equity_dir=equity,
                     universe_dir=universe, sleep=0.0, sleeper=lambda s: None,
                     log=lambda m: None, **kw)


def _dates(dirs) -> list[str]:
    return [d.isoformat() for d in ChainStore(dirs[0], dirs[2]).trading_dates("IBM")]


# --------------------------------------------------------------------------- #
def test_chain_frame_maps_av_rows_to_store_columns():
    rows = [_av_row("2026-07-02", 260.0, "call"), _av_row("2026-07-02", 260.0, "put"),
            {"date": "2026-07-02", "expiration": "garbage", "strike": "1", "type": "call"},
            {"date": "2026-07-02", "expiration": "2026-09-18", "strike": "0", "type": "put"}]
    f = R.chain_frame("IBM", rows, {"2026-07-02": 261.5}, "2026-07-02")
    assert list(f.columns) == R.CANON_ORDER
    assert len(f) == 2                                  # unusable rows dropped
    assert sorted(f["option_type"]) == ["C", "P"]
    r = f.iloc[0]
    assert (r["ticker"], r["asof"], r["expiry"]) == ("IBM", "2026-07-02", "2026-09-18")
    assert r["strike"] == 260.0 and r["underlying_close"] == 261.5
    assert r["implied_volatility"] == pytest.approx(0.27311)
    assert r["delta"] == pytest.approx(0.51234) and r["open_interest"] == 1450
    # no underlying close for the day -> unpriceable -> nothing
    assert R.chain_frame("IBM", rows, {}, "2026-07-02").empty


def test_refresh_appends_new_days_and_store_reads_them(tmp_path):
    dirs = _write_store(tmp_path)
    chains = dirs[0]
    s = _run(FakeAV(), dirs)
    assert s["days"] == 3 and s["rows"] == 18 and s["updated"] == ["IBM"]

    pf = pq.ParquetFile(chains / "IBM.parquet")
    assert pf.schema_arrow == PARQUET_SCHEMA            # schema untouched
    assert pf.num_row_groups == 6                       # 3 old + 1 per new day
    assert str(pf.metadata.row_group(5).column(0).compression).lower() == "zstd"

    store = ChainStore(chains_dir=chains, universe_dir=dirs[2])
    assert [d.isoformat() for d in store.trading_dates("IBM")] == OLD_DAYS + NEW_DAYS
    old = store.chain("IBM", "2026-06-30")
    assert len(old) == 4 and {q.strike for q in old} == {240.0, 250.0}
    new = store.chain("IBM", "2026-07-06")
    assert len(new) == 6 and all(q.underlying == 261.0 for q in new)
    call = next(q for q in new if q.strike == 260.0 and q.kind == OptionType.CALL)
    assert call.expiry == date(2026, 9, 18)
    assert (call.bid, call.ask) == (4.0, 4.1)
    assert call.iv == pytest.approx(0.27311) and call.open_interest == 1450
    # the row-group fast path (one day per group) still applies to new days
    index, multi = store._row_group_index("IBM", store._parquet_file("IBM", chains / "IBM.parquet"))
    assert not multi and index[date(2026, 7, 7)] == [5]
    # delisted stamp from the original import is cleared -> backtests use it
    assert store.is_active("IBM", date(2026, 7, 7))


def test_refresh_extends_equity_and_clears_delisted(tmp_path):
    dirs = _write_store(tmp_path)
    s = _run(FakeAV(), dirs)
    eq = pd.read_parquet(dirs[1] / "IBM.parquet")
    assert list(eq["date"]) == OLD_DAYS + NEW_DAYS
    assert list(eq["close"])[-3:] == [260.0, 261.0, 262.0]
    assert (eq["adj_close"] == eq["close"]).all()
    assert s["equity_rows"] == 3
    u = pd.read_csv(dirs[2] / "universe.csv", dtype=str, keep_default_na=False)
    assert u.set_index("ticker").loc["IBM", "delisted"] == ""
    assert u.set_index("ticker").loc["XOM", "delisted"] == ""   # untouched
    assert s["reactivated"] == ["IBM"]


def test_equity_never_goes_past_end(tmp_path):
    dirs = _write_store(tmp_path)
    _run(FakeAV(), dirs, end=date(2026, 7, 6))          # 07-07 is "today", still forming
    eq = pd.read_parquet(dirs[1] / "IBM.parquet")
    assert list(eq["date"])[-1] == "2026-07-06"
    assert _dates(dirs)[-1] == "2026-07-06"


def test_rerun_is_noop_and_resumes(tmp_path):
    dirs = _write_store(tmp_path)
    _run(FakeAV(), dirs, max_days=1)                    # interrupted after one day
    assert _dates(dirs)[-1] == "2026-07-02"
    av = FakeAV()
    s = _run(av, dirs)                                  # resumes after the last stored day
    assert [d for _, d in av.calls] == ["2026-07-06", "2026-07-07"]
    assert s["days"] == 2
    av2 = FakeAV()
    s2 = _run(av2, dirs)                                # fully current -> no API calls
    assert av2.calls == [] and s2["days"] == 0
    assert pq.ParquetFile(dirs[0] / "IBM.parquet").num_row_groups == 6


def test_every_samples_trading_days(tmp_path):
    dirs = _write_store(tmp_path)
    av = FakeAV()
    _run(av, dirs, every=2)
    # anchored on the full daily calendar (06-29=0 ... 07-02=3, 07-06=4, 07-07=5)
    assert [d for _, d in av.calls] == ["2026-07-06"]


BAD = "Invalid API call. Please retry or visit the documentation for HISTORICAL_OPTIONS."


def test_throttle_retries_and_hard_error_recovers_on_second_try(tmp_path):
    dirs = _write_store(tmp_path)
    throttle = ("Thank you for using Alpha Vantage! Please contact premium@alphavantage.co "
                "if you are targeting a higher API call volume.")
    av = FakeAV(errors={"2026-07-02": [throttle, "http error: ReadTimeout('x')"],
                        "2026-07-06": [BAD]})
    s = _run(av, dirs)
    days = [d for _, d in av.calls]
    assert days.count("2026-07-02") == 3                # 2 backoff retries, then data
    assert days.count("2026-07-06") == 2                # skipped, then retried at the end
    assert s["days"] == 3 and s["gaps"] == []
    assert _dates(dirs) == OLD_DAYS + NEW_DAYS


def test_persistent_hard_error_is_a_gap_that_fill_from_fills(tmp_path):
    dirs = _write_store(tmp_path)
    s = _run(FakeAV(errors={"2026-07-06": [BAD, BAD]}), dirs)
    assert s["days"] == 2 and s["gaps"] == ["IBM 2026-07-06"]  # not fatal
    assert "2026-07-06" not in _dates(dirs)
    av2 = FakeAV()
    _run(av2, dirs)                                     # default: appends only -> nothing
    assert av2.calls == []
    av3 = FakeAV()
    _run(av3, dirs, fill_from=date(2026, 7, 1))         # retries just the hole
    assert [d for _, d in av3.calls] == ["2026-07-06"]
    assert _dates(dirs) == OLD_DAYS + NEW_DAYS


def test_empty_day_is_logged_retried_and_recovered(tmp_path):
    dirs = _write_store(tmp_path)
    logs: list[str] = []
    av = FakeAV(empty_once={"2026-07-06"})              # the 07-01-style hiccup
    s = R.refresh(av, ["IBM"], chains_dir=dirs[0], equity_dir=dirs[1],
                  universe_dir=dirs[2], sleep=0.0, sleeper=lambda s: None,
                  log=logs.append, end=date(2026, 7, 7))
    assert [d for _, d in av.calls] == ["2026-07-02", "2026-07-06", "2026-07-07",
                                        "2026-07-06"]
    assert s["days"] == 3 and s["gaps"] == []
    assert any("IBM 2026-07-06: no data returned" in m for m in logs)
    assert any("retrying 1 missed day" in m for m in logs)


def test_persistently_empty_day_is_reported_with_avs_reason(tmp_path):
    dirs = _write_store(tmp_path)
    logs: list[str] = []
    av = FakeAV(empty={"2026-07-06"}, note="No data for symbol IBM on 2026-07-06")
    s = R.refresh(av, ["IBM"], chains_dir=dirs[0], equity_dir=dirs[1],
                  universe_dir=dirs[2], sleep=0.0, sleeper=lambda s: None,
                  log=logs.append, end=date(2026, 7, 7))
    assert s["days"] == 2 and s["gaps"] == ["IBM 2026-07-06"]
    assert any("still no data returned (No data for symbol IBM" in m for m in logs)
    assert any("1 still missing" in m for m in logs)


def test_rows_stamped_with_another_date_are_discarded(tmp_path):
    dirs = _write_store(tmp_path)
    av = FakeAV(relabel={"2026-07-06": "2026-07-02"})  # asked 07-06, got 07-02's rows
    s = _run(av, dirs)
    assert s["gaps"] == ["IBM 2026-07-06"] and s["days"] == 2
    assert "2026-07-06" not in _dates(dirs)
    assert len(ChainStore(dirs[0], dirs[2]).chain("IBM", "2026-07-02")) == 6


def test_fatal_error_on_first_call_leaves_store_untouched(tmp_path):
    dirs = _write_store(tmp_path)
    before = (dirs[0] / "IBM.parquet").read_bytes()
    av = FakeAV(errors={"2026-07-02": [
        "the parameter apikey is invalid or missing. Please claim your free API key."]})
    with pytest.raises(R.FatalAVError):
        _run(av, dirs)
    assert (dirs[0] / "IBM.parquet").read_bytes() == before
    assert not list(dirs[0].glob(".*refresh-tmp"))


def test_fatal_error_mid_run_keeps_what_was_fetched(tmp_path):
    dirs = _write_store(tmp_path)
    cap = ("Thank you for using Alpha Vantage! Our standard API rate limit is 25 "
           "requests per day. Please subscribe to any of the premium plans.")
    with pytest.raises(R.FatalAVError):
        _run(FakeAV(errors={"2026-07-06": [cap]}), dirs)
    assert _dates(dirs) == OLD_DAYS + ["2026-07-02"]   # flushed before stopping
    u = pd.read_csv(dirs[2] / "universe.csv", dtype=str, keep_default_na=False)
    assert u.set_index("ticker").loc["IBM", "delisted"] == ""   # still reactivated


def test_ticker_without_option_coverage_is_abandoned_quickly(tmp_path):
    dirs = _write_store(tmp_path)
    av = FakeAV(days=MORE_DAYS, empty=MORE_DAYS)
    s = _run(av, dirs, end=date(2026, 7, 13))
    assert len(av.calls) == 5 and s["targeted"] == 7 and s["days"] == 0
    assert s["skipped"] == ["IBM"] and s["gaps"] == []  # no pointless retries


def test_empty_chains_across_tickers_stop_the_run(tmp_path):
    dirs = _write_store(tmp_path)
    chains, equity, universe = dirs
    av = FakeAV(days=MORE_DAYS, empty=MORE_DAYS)        # an outage: nothing anywhere
    with pytest.raises(R.FatalAVError):
        R.refresh(av, ["IBM"] * 6, chains_dir=chains, equity_dir=equity,
                  universe_dir=universe, sleep=0.0, sleeper=lambda s: None,
                  log=lambda m: None, end=date(2026, 7, 13))
    assert len(av.calls) == 25                          # 5 tickers x 5 days, then stop


def test_dead_key_on_daily_stops_after_streak(tmp_path):
    dirs = _write_store(tmp_path)

    class NoDaily(FakeAV):
        def daily(self, symbol, outputsize="compact"):
            return pd.DataFrame()

    chains, equity, universe = dirs
    with pytest.raises(R.FatalAVError):
        R.refresh(NoDaily(), ["IBM"] * 5, chains_dir=chains, equity_dir=equity,
                  universe_dir=universe, sleep=0.0, sleeper=lambda s: None,
                  log=lambda m: None, end=date(2026, 7, 7))


@pytest.mark.parametrize("msg, kind", [
    ("Thank you for using Alpha Vantage! Please contact premium@alphavantage.co if you "
     "are targeting a higher API call volume.", "retry"),
    ("Invalid API call. Please retry or visit the documentation.", "hard"),
    ("the parameter apikey is invalid or missing.", "fatal"),
    ("alpha_vantage_key not configured", "fatal"),
    ("Invalid API key. Please retry or visit the documentation.", "fatal"),
    ("Thank you for using Alpha Vantage! Our standard API rate limit is 25 requests per "
     "day. Please subscribe to any of the premium plans.", "fatal"),
    ("Thank you for using Alpha Vantage! This is a premium endpoint.", "fatal"),
    ("We have detected your API key as X and our standard API rate limit is 75 "
     "requests per minute.", "retry"),
    ("http error: ReadTimeout('timed out')", "retry"),
    ("something unexpected", "hard"),
])
def test_classify(msg, kind):
    assert R.classify(msg) == kind


def test_new_ticker_needs_explicit_start(tmp_path):
    dirs = _write_store(tmp_path)
    chains, equity, universe = dirs
    common = dict(chains_dir=chains, equity_dir=equity, universe_dir=universe,
                  sleep=0.0, sleeper=lambda s: None, log=lambda m: None,
                  end=date(2026, 7, 7))
    s = R.refresh(FakeAV(), ["NEW"], **common)
    assert s["skipped"] == ["NEW"] and not (chains / "NEW.parquet").exists()
    s = R.refresh(FakeAV(), ["NEW"], start=date(2026, 7, 6), **common)
    assert s["days"] == 2
    pf = pq.ParquetFile(chains / "NEW.parquet")
    assert pf.schema_arrow == PARQUET_SCHEMA and pf.num_row_groups == 2


def test_existing_days_falls_back_when_groups_span_days(tmp_path):
    f = tmp_path / "X.parquet"
    rows = [r for d in OLD_DAYS for r in _old_rows(d)]
    pq.write_table(pa.Table.from_pylist(rows, schema=PARQUET_SCHEMA), f)  # one group
    assert R.existing_days(f) == set(OLD_DAYS)


def test_plan_estimates_without_api(tmp_path):
    dirs = _write_store(tmp_path)
    p = {tk: (n, last) for tk, n, last in R.plan(
        ["IBM"], start=None, end=date(2026, 7, 10), every=1, max_days=None,
        chains_dir=dirs[0])}
    assert p["IBM"] == (7, "2026-07-01")                # 07-02 .. 07-10 business days


def test_pacer_spaces_calls_start_to_start():
    t, slept = [100.0], []

    def sleeper(s):
        slept.append(round(s, 3))
        t[0] += s

    p = R.Pacer(1.0, sleeper=sleeper, clock=lambda: t[0])
    p.wait()          # first call: immediate
    t[0] += 0.4       # request took 0.4s
    p.wait()          # waits only the remaining 0.6s
    t[0] += 1.5       # slow request
    p.wait()          # already past the interval: no wait
    assert slept == [0.6] and p.calls == 3


class _Resp:
    def __init__(self, p):
        self._p = p

    def raise_for_status(self):
        return None

    def json(self):
        return self._p


def test_historical_options_through_real_client(monkeypatch):
    seen = {}

    def get(url, params=None, timeout=None, **kw):
        seen.update(params or {})
        return _Resp({"endpoint": "Historical Options", "message": "success",
                      "data": [_av_row("2026-07-02", 260.0, "call")]})

    monkeypatch.setattr(httpx, "get", get)
    av = AlphaVantage(key="k")
    rows = R.historical_options(av, "IBM", "2026-07-02")
    assert seen["function"] == "HISTORICAL_OPTIONS" and seen["datatype"] == "json"
    assert seen["date"] == "2026-07-02" and seen["apikey"] == "k"
    assert rows[0]["strike"] == "260.00"

    monkeypatch.setattr(httpx, "get", lambda *a, **k: _Resp(
        {"Error Message": "Invalid API call. Please retry or visit the documentation."}))
    err = R.historical_options(av, "ZZZZ", "2026-07-02")
    assert R.classify(err[0]["error"]) == "hard"

    monkeypatch.setattr(httpx, "get", lambda *a, **k: _Resp(
        {"endpoint": "Historical Options", "message": "No data for symbol IBM"}))
    assert R.historical_options(av, "IBM", "2026-07-03") == [{"note": "No data for symbol IBM"}]
    monkeypatch.setattr(httpx, "get", lambda *a, **k: _Resp(
        {"endpoint": "Historical Options", "message": "success", "data": []}))
    assert R.historical_options(av, "IBM", "2026-07-03") == []

    def boom(*a, **k):
        raise httpx.ConnectError("connection reset")

    monkeypatch.setattr(httpx, "get", boom)
    err = R.historical_options(av, "IBM", "2026-07-02")
    assert R.classify(err[0]["error"]) == "retry"       # transient, never raises


def test_main_end_to_end(tmp_path, monkeypatch, capsys):
    chains, equity, universe = _write_store(tmp_path)
    monkeypatch.setattr(R, "CHAINS_DIR", chains)
    monkeypatch.setattr(R, "EQUITY_DIR", equity)
    monkeypatch.setattr(R, "UNIVERSE_DIR", universe)

    assert R.main(["--dry-run", "--end", "2026-07-10"]) == 0
    out = capsys.readouterr().out
    assert "store now ends: 2026-07-01 (1 tickers)" in out
    assert "1/1 ticker(s) need data through 2026-07-10: ~7 chain day(s), ~8 API calls" in out

    fake = FakeAV()
    monkeypatch.setattr("optdesk.live.alpha_vantage.AlphaVantage", lambda **kw: fake)
    assert R.main(["--end", "2026-07-07", "--sleep", "0"]) == 0
    out = capsys.readouterr().out
    assert "DONE" in out and "3 chain day(s)" in out
    assert ("check: IBM 2026-07-07 read back 6 quotes; spot 262.00; 2026-09-18 260C "
            "bid 4.00 ask 4.10 iv 0.27 delta 0.51; active=True") in out

    # nothing due any more -> clean no-op exit
    assert R.main(["--end", "2026-07-07", "--sleep", "0"]) == 0


def test_main_recheck_days_plans_the_holes(tmp_path, monkeypatch, capsys):
    chains, equity, universe = _write_store(tmp_path)
    _run(FakeAV(errors={"2026-07-06": [BAD, BAD]}), (chains, equity, universe))
    monkeypatch.setattr(R, "CHAINS_DIR", chains)
    monkeypatch.setattr(R, "EQUITY_DIR", equity)
    monkeypatch.setattr(R, "UNIVERSE_DIR", universe)
    capsys.readouterr()
    assert R.main(["--dry-run", "--end", "2026-07-07"]) == 0
    assert "0/1 ticker(s) need data" in capsys.readouterr().out   # appends only
    assert R.main(["--dry-run", "--end", "2026-07-07", "--recheck-days", "5"]) == 0
    # 07-03 (a holiday the estimate can't know) + the real hole 07-06
    assert "1/1 ticker(s) need data through 2026-07-07: ~2 chain day(s)" in capsys.readouterr().out
    fake = FakeAV()
    monkeypatch.setattr("optdesk.live.alpha_vantage.AlphaVantage", lambda **kw: fake)
    assert R.main(["--end", "2026-07-07", "--sleep", "0", "--recheck-days", "5"]) == 0
    assert [d for _, d in fake.calls] == ["2026-07-06"]


def test_main_refuses_to_run_twice_at_once(tmp_path, monkeypatch, capsys):
    import fcntl
    chains, equity, universe = _write_store(tmp_path)
    monkeypatch.setattr(R, "CHAINS_DIR", chains)
    monkeypatch.setattr(R, "EQUITY_DIR", equity)
    monkeypatch.setattr(R, "UNIVERSE_DIR", universe)
    fake = FakeAV()
    monkeypatch.setattr("optdesk.live.alpha_vantage.AlphaVantage", lambda **kw: fake)
    with open(chains / ".refresh_av.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)  # a run already in progress
        assert R.main(["--end", "2026-07-07", "--sleep", "0"]) == 3
    assert fake.calls == [] and "already running" in capsys.readouterr().out
    assert R.main(["--end", "2026-07-07", "--sleep", "0"]) == 0  # lock released


def test_main_flags_a_run_that_writes_nothing(tmp_path, monkeypatch, capsys):
    chains, equity, universe = _write_store(tmp_path)
    monkeypatch.setattr(R, "CHAINS_DIR", chains)
    monkeypatch.setattr(R, "EQUITY_DIR", equity)
    monkeypatch.setattr(R, "UNIVERSE_DIR", universe)
    fake = FakeAV(empty=NEW_DAYS)
    monkeypatch.setattr("optdesk.live.alpha_vantage.AlphaVantage", lambda **kw: fake)
    assert R.main(["--end", "2026-07-07", "--sleep", "0"]) == 1
    assert "NOTHING WAS WRITTEN" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# History backfill (the live-rules screen's 2019-2020 SPY/IWM/QQQ run)
# --------------------------------------------------------------------------- #
EARLY_DAYS = ["2026-06-24", "2026-06-25", "2026-06-26"]
PRE_START = ["2025-08-04", "2025-08-05"]          # within a year before the start


class BackfillAV(FakeAV):
    """Daily prices reach back before the stored history."""

    def daily(self, symbol, outputsize="compact"):
        all_days = PRE_START + EARLY_DAYS + OLD_DAYS + self.days
        return pd.DataFrame({
            "date": [date.fromisoformat(d) for d in all_days],
            "open": 255.0, "high": 262.0, "low": 254.0,
            "close": [240.0 + i for i in range(len(all_days))],
            "volume": 2_000_000,
        })


def test_backfill_adds_earlier_chain_days_and_prices(tmp_path):
    dirs = _write_store(tmp_path)
    av = BackfillAV()
    s = _run(av, dirs, start=date(2026, 6, 24))
    assert [d for _, d in av.calls] == EARLY_DAYS + NEW_DAYS   # stored days skipped
    assert _dates(dirs) == EARLY_DAYS + OLD_DAYS + NEW_DAYS
    eq = pd.read_parquet(dirs[1] / "IBM.parquet")
    # a year of earlier bars (for the 200-day average) + the new ones, in order
    assert list(eq["date"]) == PRE_START + EARLY_DAYS + OLD_DAYS + NEW_DAYS
    assert s["equity_rows"] == len(PRE_START) + len(EARLY_DAYS) + len(NEW_DAYS)
    old = eq.set_index("date").loc[OLD_DAYS, "close"].tolist()
    assert old == [250.0] * 3                                   # stored rows untouched


def test_nightly_top_up_never_backfills_prices(tmp_path):
    dirs = _write_store(tmp_path)
    _run(BackfillAV(), dirs)                                    # no --start
    eq = pd.read_parquet(dirs[1] / "IBM.parquet")
    assert list(eq["date"]) == OLD_DAYS + NEW_DAYS


def test_existing_only_never_seeds_a_new_ticker(tmp_path):
    chains, equity, universe = _write_store(tmp_path)
    av = BackfillAV()
    s = R.refresh(av, ["IBM", "QQQ"], start=date(2026, 6, 24), existing_only=True,
                  end=date(2026, 7, 7), chains_dir=chains, equity_dir=equity,
                  universe_dir=universe, sleep=0.0, sleeper=lambda s: None,
                  log=lambda m: None)
    assert "QQQ" in s["skipped"] and not (chains / "QQQ.parquet").exists()
    assert {sym for sym, _ in av.calls} == {"IBM"}
