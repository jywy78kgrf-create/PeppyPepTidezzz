"""
Refresh the desk's option-chain and equity stores from Alpha Vantage.

Why this exists: ``data/chains`` was imported once from a raw dump, so research
(a walk-forward search over a 540-day window ending at the store's latest date)
only ever sees markets up to the dump date and keeps re-promoting whatever
worked back then. This fills the missing range from Alpha Vantage:
``HISTORICAL_OPTIONS`` (premium; full dated EOD chains with IV and greeks) for
the chains, and ``TIME_SERIES_DAILY`` for the underlying close plus the equity
store that the trend/vol gates and the learning loop read.

It APPENDS. Existing history is kept and dates already stored are skipped, so a
re-run resumes where an interrupted one stopped. New days go in as ONE ROW
GROUP PER DAY behind the file's existing row groups (streamed through, never
loaded whole) — the layout ChainStore's fast path indexes — written to a temp
file and swapped in atomically, so a crash never leaves a half-written store.
A ticker the original import stamped "delisted" is re-activated when Alpha
Vantage shows it trading after that date (the backtester skips delisted names,
so it would otherwise ignore the new data).

Run it inside the backend container (the API key comes from its environment):

    # what would it fetch? (no API calls)
    docker compose exec -T backend python -m optdesk.data.refresh_av --dry-run

    # validate on one ticker, three days
    docker compose exec -T backend python -m optdesk.data.refresh_av \\
        --tickers IBM --max-days 3

    # everything, logging to data/refresh.log
    docker compose exec -T backend python -m optdesk.data.refresh_av \\
        > data/refresh.log 2>&1

Alpha Vantage occasionally answers a valid day with an empty chain. Such a day
(or one still erroring after backoff) is logged and retried after the rest of
that ticker; whatever is still missing is listed at the end. Any later run
with ``--fill-from DATE`` retries every day missing since DATE (only those),
and ``--recheck-days N`` does the same over a rolling window (the nightly
top-up uses 14). Restart the backend afterwards so the desk drops its cached
view of the old files.
"""
from __future__ import annotations

import argparse
import fcntl
import os
import sys
import time
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from ..config import CHAINS_DIR, EQUITY_DIR, UNIVERSE_DIR
from .import_data import ALIASES, CANON_ORDER, PARQUET_SCHEMA
from .loader import ChainStore, _as_date

Log = Callable[[str], None]
Sleeper = Callable[[float], None]

# quote/greek fields AV returns under the store's own column names
_AV_FIELDS = ("bid", "ask", "last", "volume", "open_interest",
              "implied_volatility", "delta", "gamma", "theta", "vega", "rho")
_DEDUP_KEY = ["asof", "expiry", "strike", "option_type"]
EQUITY_COLS = ["date", "open", "high", "low", "close", "adj_close", "volume"]


class FatalAVError(RuntimeError):
    """Alpha Vantage refused for a reason a retry can't fix (missing/invalid
    key, premium wall, daily cap) — stop instead of burning hours on it."""


def _log(msg: str) -> None:
    print(msg, flush=True)  # flush: a long run is tailed from a log file


def _short(msg: Any, n: int = 140) -> str:
    s = " ".join(str(msg).split())
    return s if len(s) <= n else s[: n - 3] + "..."


def classify(msg: Any) -> str:
    """Bucket an Alpha Vantage error: 'fatal' (stop) | 'retry' | 'hard' (skip).

    Order matters. AV's bad-symbol reply reads "Invalid API call. Please
    retry...", and its per-minute throttle for premium keys mentions
    premium@alphavantage.co — so those specific phrases are checked before the
    generic "please retry" / "premium" ones. Transport failures (timeouts,
    resets) are transient: retried, never fatal."""
    m = str(msg).lower()
    if "not configured" in m or "apikey" in m or ("invalid" in m and "api key" in m):
        return "fatal"
    if "invalid api call" in m:
        return "hard"
    if any(s in m for s in ("higher api call", "per minute", "please retry",
                            "frequency", "burst", "http error", "bad response",
                            "timed out", "timeout", "temporarily", "connection")):
        return "retry"
    if "premium" in m or "per day" in m:
        return "fatal"
    if "rate limit" in m or "thank you for using alpha vantage" in m:
        return "retry"
    return "hard"


def _num(v: Any) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0.0
    return f if f == f else 0.0  # NaN -> 0


def _iso(v: Any) -> Optional[str]:
    """'YYYY-MM-DD...' -> 'YYYY-MM-DD', or None if it isn't a real date."""
    try:
        return date.fromisoformat(str(v or "")[:10]).isoformat()
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# Alpha Vantage
# --------------------------------------------------------------------------- #
def historical_options(av, symbol: str, day: str) -> list:
    """One day's full EOD chain via HISTORICAL_OPTIONS (premium): AV's native
    contract dicts (``date``, ``expiration``, ``strike``, ``type`` call/put,
    ``bid``/``ask``/``last``, ``volume``, ``open_interest``,
    ``implied_volatility`` + greeks), or ``[{"error": ...}]``. An empty chain
    comes back as ``[]``, or ``[{"note": <AV's message>}]`` when AV says why.
    ``datatype=json`` is explicit: the endpoint defaults to CSV. Uses the
    client's plain request (no built-in retry) — the caller owns retry/backoff
    for long runs."""
    try:
        data = av._get({"function": "HISTORICAL_OPTIONS", "symbol": symbol,
                        "date": day, "datatype": "json"})
    except Exception as exc:  # never let one odd failure kill an hours-long run
        return [{"error": f"http error: {exc!r}"}]
    if not isinstance(data, dict):
        return [{"error": "bad response: unexpected historical options payload"}]
    if "error" in data:
        return [data]
    rows = data.get("data")
    if not rows and isinstance(rows, (list, type(None))):
        msg = str(data.get("message") or "").strip()
        return [{"note": msg}] if msg and msg.lower() != "success" else []
    if not isinstance(rows, list):
        return [{"error": "bad response: unexpected historical options payload"}]
    return rows


class Pacer:
    """Spaces API calls at least ``interval`` seconds apart (start to start),
    so request latency counts toward the gap instead of adding to it."""

    def __init__(self, interval: float, sleeper: Sleeper = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.interval = max(0.0, float(interval))
        self.sleeper, self.clock = sleeper, clock
        self.calls = 0
        self._next = 0.0

    def wait(self) -> None:
        now = self.clock()
        if now < self._next:
            self.sleeper(self._next - now)
        self._next = max(now, self._next) + self.interval
        self.calls += 1

    def backoff(self, seconds: float) -> None:
        self.sleeper(seconds)


def fetch_daily(av, ticker: str, *, pace: Pacer, attempts: int = 3) -> pd.DataFrame:
    """Full daily history (the trading calendar + underlying close). The client
    returns an empty frame on any error, so empties are retried with a backoff
    to ride through throttle bursts; still empty -> the caller skips it."""
    for i in range(attempts):
        pace.wait()
        try:
            df = av.daily(ticker, outputsize="full")
        except Exception:
            df = None
        if df is not None and not df.empty and {"date", "close"} <= set(df.columns):
            return df
        if i < attempts - 1:
            pace.backoff(10.0 * (i + 1))
    return pd.DataFrame()


def fetch_chain(av, ticker: str, day: str, *, pace: Pacer, log: Log,
                attempts: int = 4) -> Optional[list]:
    """One day's chain. Throttles/transport errors back off and retry; a hard
    error skips just this day (None); a fatal one stops the run."""
    err: Any = None
    for i in range(attempts):
        pace.wait()
        rows = historical_options(av, ticker, day)
        err = next((r["error"] for r in rows if isinstance(r, dict) and "error" in r), None)
        if err is None:
            return rows
        kind = classify(err)
        if kind == "fatal":
            raise FatalAVError(f"{ticker} {day}: {_short(err)}")
        if kind == "hard":
            log(f"    ! {ticker} {day}: {_short(err)}")
            return None
        if i < attempts - 1:
            wait = 15.0 * (i + 1)
            log(f"    ~ {ticker} {day}: {_short(err, 80)} -> retry in {wait:.0f}s")
            pace.backoff(wait)
    log(f"    ! {ticker} {day}: gave up after {attempts} tries ({_short(err, 80)})")
    return None


# --------------------------------------------------------------------------- #
# Alpha Vantage rows -> store rows
# --------------------------------------------------------------------------- #
def chain_frame(ticker: str, rows: list, close_by_day: dict[str, float],
                day: str) -> pd.DataFrame:
    """HISTORICAL_OPTIONS rows -> the store's canonical columns.

    Quotes and greeks come straight from AV (same field names); date /
    expiration / type map to asof / expiry / option_type. The one thing the
    endpoint doesn't carry is the underlying close, joined from
    TIME_SERIES_DAILY (raw close, not split-adjusted — strikes aren't either).
    Rows with no usable expiry/type/strike are dropped (unmatchable), and so is
    a day with no underlying close (unpriceable)."""
    recs = []
    for r in rows:
        if not isinstance(r, dict) or "error" in r:
            continue
        asof = _iso(r.get("date")) or day
        exp = _iso(r.get("expiration") or r.get("expiry"))
        kind = str(r.get("type") or r.get("option_type") or "").strip().upper()[:1]
        strike = _num(r.get("strike"))
        close = close_by_day.get(asof, 0.0)
        if exp is None or kind not in ("C", "P") or strike <= 0 or close <= 0:
            continue
        rec = {"ticker": ticker, "asof": asof, "expiry": exp, "strike": strike,
               "option_type": kind, "underlying_close": close}
        for c in _AV_FIELDS:
            rec[c] = _num(r.get(c))
        recs.append(rec)
    return pd.DataFrame(recs, columns=CANON_ORDER)


# --------------------------------------------------------------------------- #
# Parquet append (schema-faithful, streamed)
# --------------------------------------------------------------------------- #
def _canon(name: str) -> str:
    n = name.lower().strip()
    if n in ALIASES:
        return n
    for canon, aliases in ALIASES.items():
        if n in aliases:
            return canon
    return n


def _coerce(values: pd.Series, typ: pa.DataType) -> pa.Array:
    """Cast a column to the existing file's arrow type (the importer writes
    strings + float64; older sample stores use dates / ints)."""
    if pa.types.is_dictionary(typ):
        return pa.array(values.astype(str), type=typ.value_type).dictionary_encode().cast(typ)
    if pa.types.is_string(typ) or pa.types.is_large_string(typ):
        return pa.array(values.astype(str), type=typ)
    if pa.types.is_date(typ):
        return pa.array(pd.to_datetime(values).dt.date, type=typ)
    if pa.types.is_timestamp(typ):
        ts = pd.to_datetime(values, utc=typ.tz is not None)
        return pa.array(ts).cast(typ, safe=False)
    if pa.types.is_integer(typ):
        ints = pd.to_numeric(values, errors="coerce").fillna(0).astype("int64")
        return pa.array(ints).cast(typ)
    if pa.types.is_floating(typ):
        return pa.array(pd.to_numeric(values, errors="coerce").astype("float64")).cast(typ)
    return pa.array(values).cast(typ)


def _table_for(df: pd.DataFrame, schema: pa.Schema) -> pa.Table:
    """Build a table in exactly the file's schema: columns matched by name,
    then by the importer's alias table; a column we don't produce is null."""
    df = df.reset_index(drop=True)
    arrays = []
    for field in schema:
        src = field.name if field.name in df.columns else _canon(field.name)
        if src in df.columns:
            arrays.append(_coerce(df[src], field.type))
        else:
            arrays.append(pa.nulls(len(df), type=field.type))
    return pa.Table.from_arrays(arrays, schema=schema)


def existing_days(path: Path) -> set[str]:
    """ISO dates already in a ticker's chain file. Read from row-group
    statistics (instant on the importer's one-day-per-group layout), falling
    back to reading just the date column."""
    if not path.exists():
        return set()
    pf = pq.ParquetFile(path)
    names = pf.schema_arrow.names
    name = next((n for n in names if _canon(n) == "asof"), None)
    if name is None:
        return set()
    pos = names.index(name)
    out: set[str] = set()
    try:
        md = pf.metadata
        for i in range(md.num_row_groups):
            st = md.row_group(i).column(pos).statistics
            if st is None or not st.has_min_max:
                raise ValueError("no stats")
            lo, hi = _as_date(st.min), _as_date(st.max)
            if lo is None or hi is None or lo != hi:
                raise ValueError("multi-day group")
            out.add(lo.isoformat())
        return out
    except (ValueError, TypeError, OverflowError):
        out = set()
    for v in pq.read_table(path, columns=[name])[name].unique().to_pylist():
        d = _as_date(v)
        if d is not None and d == d:  # NaT-safe
            out.add(d.isoformat())
    return out


def append_chain(path: Path, new: pd.DataFrame) -> int:
    """Append new days to one ticker's chain file; returns days written.

    The existing row groups are streamed through untouched (memory stays at one
    row group, not the whole file), then one row group per new day goes in
    behind them. Written to a temp file and swapped in atomically — a crash
    mid-write leaves the original intact."""
    days = sorted(new["asof"].unique())
    if not days:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.refresh-tmp")
    pf = pq.ParquetFile(path) if path.exists() else None
    schema = pf.schema_arrow if pf is not None else PARQUET_SCHEMA
    codec = "zstd"
    if pf is not None and pf.metadata.num_row_groups:
        c = str(pf.metadata.row_group(0).column(0).compression).lower()
        codec = "none" if c == "uncompressed" else c
    try:
        writer = pq.ParquetWriter(tmp, schema, compression=codec)
    except (ValueError, pa.ArrowException):
        writer = pq.ParquetWriter(tmp, schema, compression="zstd")
    try:
        if pf is not None:
            for i in range(pf.num_row_groups):
                writer.write_table(pf.read_row_group(i))
        for d in days:
            writer.write_table(_table_for(new[new["asof"] == d], schema))
    except BaseException:
        writer.close()
        tmp.unlink(missing_ok=True)
        raise
    writer.close()
    os.replace(tmp, path)
    return len(days)


def append_equity(path: Path, daily: pd.DataFrame, end: Optional[date] = None,
                  backfill_from: Optional[date] = None) -> int:
    """Extend a ticker's equity OHLCV file with the daily bars after its last
    date, up to ``end`` (never today's still-forming bar); returns rows added.
    With ``backfill_from``, also add the bars from that date up to the file's
    FIRST date (a history backfill needs the earlier prices too). Equity files
    are small, so a plain rewrite. ``adj_close`` mirrors ``close`` on new rows
    (nothing in the desk reads it)."""
    new = pd.DataFrame({
        "date": pd.to_datetime(daily["date"]),
        "open": pd.to_numeric(daily.get("open"), errors="coerce"),
        "high": pd.to_numeric(daily.get("high"), errors="coerce"),
        "low": pd.to_numeric(daily.get("low"), errors="coerce"),
        "close": pd.to_numeric(daily["close"], errors="coerce"),
        "volume": pd.to_numeric(daily.get("volume"), errors="coerce"),
    }).dropna(subset=["date", "close"])
    if end is not None:
        new = new[new["date"] <= pd.Timestamp(end)]
    new["adj_close"] = new["close"]
    old = pd.read_parquet(path) if path.exists() else None
    if old is not None and not old.empty:
        od = pd.to_datetime(old["date"], errors="coerce")
        if pd.notna(od.max()):
            keep = new["date"] > od.max()
            if backfill_from is not None:
                keep |= ((new["date"] >= pd.Timestamp(backfill_from))
                         & (new["date"] < od.min()))
            new = new[keep]
    if new.empty:
        return 0
    new = new.assign(date=new["date"].dt.strftime("%Y-%m-%d")).reindex(columns=EQUITY_COLS)
    if old is not None and not old.empty:
        old = old.assign(date=pd.to_datetime(old["date"], errors="coerce").dt.strftime("%Y-%m-%d"))
        out = (pd.concat([old, new], ignore_index=True)
               .sort_values("date", kind="stable").reset_index(drop=True))
    else:
        out = new.reset_index(drop=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.refresh-tmp")
    out.to_parquet(tmp, index=False)
    os.replace(tmp, path)
    return len(new)


def reactivate(universe_dir: Path, latest: dict[str, str], log: Log = _log) -> list[str]:
    """Clear a 'delisted' stamp for tickers whose stored data now runs past it.

    The original import stamped delisted = last date for any ticker whose data
    stopped early; the backtester skips delisted names on later days, so new
    data for a still-trading ticker would be silently ignored."""
    f = Path(universe_dir) / "universe.csv"
    if not f.exists() or not latest:
        return []
    u = pd.read_csv(f, dtype=str, keep_default_na=False)
    cols = {c.lower(): c for c in u.columns}
    tcol, dcol = cols.get("ticker"), cols.get("delisted")
    if tcol is None or dcol is None:
        return []
    changed = []
    for i, row in u.iterrows():
        tk = str(row[tcol]).strip().upper()
        raw = str(row[dcol]).strip()
        stamp = _as_date(raw) if raw else None
        last = _as_date(latest[tk]) if tk in latest else None
        if stamp is None or last is None or stamp != stamp:
            continue
        if last > stamp:
            u.at[i, dcol] = ""
            changed.append(tk)
    if changed:
        tmp = f.with_name(f".{f.name}.refresh-tmp")
        u.to_csv(tmp, index=False)
        os.replace(tmp, f)
        log(f"universe: cleared stale 'delisted' on {', '.join(changed)} "
            f"(Alpha Vantage shows them trading)")
    return changed


# --------------------------------------------------------------------------- #
# Driver
# --------------------------------------------------------------------------- #
def store_tickers(chains_dir: Path = CHAINS_DIR) -> list[str]:
    return sorted(p.stem.upper() for p in Path(chains_dir).glob("*.parquet")
                  if not p.name.startswith("."))


def _first_day(have: set[str], start: Optional[date],
               fill_from: Optional[date] = None) -> Optional[date]:
    """First date to consider: ``start`` if given; else the day after the last
    stored date, pulled back to ``fill_from`` so holes after it are retried."""
    if start is not None:
        return start
    if not have:
        return None
    nxt = date.fromisoformat(max(have)) + timedelta(days=1)
    return min(nxt, fill_from) if fill_from is not None else nxt


def plan(tickers: list[str], *, start: Optional[date], end: date, every: int,
         max_days: Optional[int], fill_from: Optional[date] = None,
         chains_dir: Path = CHAINS_DIR) -> list[tuple[str, int, str]]:
    """(ticker, estimated chain days to fetch, last stored date) — business
    days not yet stored; no API calls."""
    out = []
    for tk in tickers:
        have = existing_days(Path(chains_dir) / f"{tk}.parquet")
        last = max(have) if have else ""
        first = _first_day(have, start, fill_from)
        if first is None or first > end:
            out.append((tk, 0, last))
            continue
        todo = [d for d in pd.bdate_range(first, end).date if d.isoformat() not in have]
        n = -(-len(todo) // max(1, every))
        out.append((tk, min(n, max_days) if max_days else n, last))
    return out


def _fill_days(av, tk: str, tag: str, path: Path, targets: list[date],
               have: set[str], close_by_day: dict[str, float], *, pace: Pacer,
               log: Log, flush_every: int, streak: dict, max_failed_days: int,
               latest: dict) -> dict:
    """Fetch and append one ticker's target days.

    A day that comes back empty (or still failing after its own retries) is
    logged and tried once more after the rest of the ticker, which rides
    through AV's occasional empty responses. Only rows dated the day asked
    for are kept. A ticker that returns nothing for 5 days straight before
    yielding anything is abandoned (no option coverage)."""
    out: dict[str, Any] = {"days": 0, "rows": 0, "missed": [], "abandoned": False}
    pending: list[pd.DataFrame] = []

    def flush() -> None:
        if not pending:
            return
        new = pd.concat(pending, ignore_index=True)
        pending.clear()
        new = new[~new["asof"].isin(have)].drop_duplicates(_DEDUP_KEY, keep="last")
        if new.empty:
            return
        out["days"] += append_chain(path, new)
        out["rows"] += len(new)
        have.update(new["asof"])
        latest[tk] = max(have)

    def attempt(d: date, again: bool = False) -> bool:
        day = d.isoformat()
        rows = fetch_chain(av, tk, day, pace=pace, log=log)
        if rows is None:  # still erroring after fetch_chain's own retries
            streak["failed"] += 1
            if streak["failed"] >= max_failed_days:
                raise FatalAVError(f"{streak['failed']} days in a row failed "
                                   f"(last: {tk} {day}); stopping")
            return False
        streak["failed"] = 0
        frame = chain_frame(tk, rows, close_by_day, day)
        frame = frame[frame["asof"] == day]  # keep only the day that was asked for
        if frame.empty:
            note = next((str(r["note"]) for r in rows
                         if isinstance(r, dict) and r.get("note")), "")
            log(f"    . {tk} {day}: {'still ' if again else ''}no data returned"
                + (f" ({_short(note, 60)})" if note else ""))
            return False
        pending.append(frame)
        if len(pending) >= flush_every:
            flush()
        return True

    if targets:
        log(f"{tag}: fetching {len(targets)} day(s) {targets[0]} -> {targets[-1]}")
    missed: list[date] = []
    empty_run = 0
    try:
        for j, d in enumerate(targets):
            if j and j % 25 == 0:
                log(f"    ... {tk} {j}/{len(targets)}")
            if attempt(d):
                empty_run = 0
                continue
            missed.append(d)
            empty_run += 1
            if empty_run >= 5 and not out["days"] and not pending:
                out["abandoned"] = True
                log(f"{tag}: no option data from Alpha Vantage for {empty_run} days "
                    f"straight; skipping it")
                break
        if missed and not out["abandoned"]:
            log(f"    {tk}: retrying {len(missed)} missed day(s)")
            missed = [d for d in missed if not attempt(d, again=True)]
    except (FatalAVError, KeyboardInterrupt):
        flush()  # keep what was already fetched
        raise
    flush()
    out["missed"] = [] if out["abandoned"] else missed
    return out


def refresh(av, tickers: list[str], *, start: Optional[date] = None,
            end: Optional[date] = None, fill_from: Optional[date] = None,
            every: int = 1, max_days: Optional[int] = None, sleep: float = 1.0,
            flush_every: int = 50, chains_dir: Path = CHAINS_DIR,
            equity_dir: Path = EQUITY_DIR, universe_dir: Path = UNIVERSE_DIR,
            equity: bool = True, log: Log = _log, sleeper: Sleeper = time.sleep,
            max_failed_days: int = 20, max_dead_tickers: int = 5,
            max_empty_tickers: int = 5, existing_only: bool = False) -> dict:
    """Fill each ticker's chain store through ``end`` (default: yesterday, the
    last complete session) and extend its equity file.

    Days fetched: every trading day not yet stored from ``start`` (default: the
    day after the ticker's last stored date, or ``fill_from`` if earlier — so
    holes after ``fill_from`` are retried). ``every`` samples every N-th
    trading day on a calendar anchor that doesn't move between runs. Writes are
    flushed every ``flush_every`` days (and on a stop), so an interruption
    loses at most that many. Stops early (FatalAVError) on a dead key/plan or
    an outage: ``max_failed_days`` chain days failing in a row,
    ``max_dead_tickers`` tickers in a row with no daily prices, or
    ``max_empty_tickers`` tickers in a row with no option data at all.

    A ``start`` before a ticker's stored history is a backfill: its equity
    file also gets the daily bars from a year before ``start`` (so 200-day
    averages exist from ``start`` on). ``existing_only`` never seeds a ticker
    that has no chain file yet."""
    every = max(1, int(every))
    end = end or (date.today() - timedelta(days=1))
    pace = Pacer(sleep, sleeper)
    t0 = time.monotonic()
    summary: dict[str, Any] = {"tickers_updated": 0, "days": 0, "rows": 0,
                               "equity_rows": 0, "targeted": 0, "skipped": [],
                               "gaps": [], "updated": [], "latest": {},
                               "reactivated": [], "calls": 0}
    streak = {"failed": 0, "dead": 0, "empty": 0}
    total = len(tickers)
    log(f"refresh: {total} ticker(s) through {end}"
        + (f", re-checking from {fill_from}" if fill_from and not start else "")
        + f", >= {sleep:g}s between calls")
    try:
        for n, raw in enumerate(tickers, 1):
            tk = raw.upper()
            tag = f"[{n}/{total}] {tk}"
            path = Path(chains_dir) / f"{tk}.parquet"
            have = existing_days(path)
            if have:
                summary["latest"][tk] = max(have)
            if existing_only and not have:
                log(f"{tag}: not in the chain store (--existing-only). skipped")
                summary["skipped"].append(tk)
                continue
            first = _first_day(have, start, fill_from)
            if first is None:
                log(f"{tag}: no chain file yet; pass --start to seed it. skipped")
                summary["skipped"].append(tk)
                continue
            if first > end:
                log(f"{tag}: already current ({max(have)})")
                continue

            daily = fetch_daily(av, tk, pace=pace)
            if daily.empty:
                streak["dead"] += 1
                summary["skipped"].append(tk)
                log(f"{tag}: no daily prices from Alpha Vantage (delisted/renamed?). skipped")
                if streak["dead"] >= max_dead_tickers:
                    raise FatalAVError(f"{streak['dead']} tickers in a row returned no "
                                       f"daily prices; check the API key / plan")
                continue
            streak["dead"] = 0
            close_by_day: dict[str, float] = {}
            for v, c in zip(daily["date"], daily["close"]):
                d, px = _as_date(v), _num(c)
                if d is not None and px > 0:
                    close_by_day[d.isoformat()] = px
            cal = sorted(date.fromisoformat(s) for s in close_by_day)
            pos = {d: i for i, d in enumerate(cal)}
            targets = [d for d in cal if first <= d <= end
                       and d.isoformat() not in have and pos[d] % every == 0]
            if max_days:
                targets = targets[:max_days]
            summary["targeted"] += len(targets)

            res = _fill_days(av, tk, tag, path, targets, have, close_by_day,
                             pace=pace, log=log, flush_every=flush_every,
                             streak=streak, max_failed_days=max_failed_days,
                             latest=summary["latest"])
            if res["abandoned"]:
                summary["skipped"].append(tk)
                streak["empty"] += 1
                if streak["empty"] >= max_empty_tickers:
                    raise FatalAVError(f"no option data at all for {streak['empty']} "
                                       f"tickers in a row; check Alpha Vantage")
            elif res["days"]:
                streak["empty"] = 0
            summary["gaps"] += [f"{tk} {d}" for d in res["missed"]]

            eq_rows = (append_equity(Path(equity_dir) / f"{tk}.parquet", daily, end,
                                     backfill_from=(start - timedelta(days=366)
                                                    if start is not None else None))
                       if equity else 0)
            summary["days"] += res["days"]
            summary["rows"] += res["rows"]
            summary["equity_rows"] += eq_rows
            if res["days"] or eq_rows:
                summary["tickers_updated"] += 1
            if res["days"]:
                summary["updated"].append(tk)
            log(f"{tag}: +{res['days']} chain day(s), +{res['rows']:,} rows"
                + (f", {len(res['missed'])} still missing" if res["missed"] else "")
                + f"; equity +{eq_rows} | {pace.calls:,} calls, "
                f"{(time.monotonic() - t0) / 60:.0f} min")
    finally:
        summary["calls"] = pace.calls
        try:
            summary["reactivated"] = reactivate(Path(universe_dir), summary["latest"], log)
        except Exception as exc:  # never mask the run's own outcome
            log(f"universe update failed: {exc!r}")
    return summary


def readback(ticker: str, chains_dir: Path = CHAINS_DIR,
             universe_dir: Path = UNIVERSE_DIR) -> str:
    """One-line end-to-end check: the newest day read back through the desk's
    own ChainStore (the path research uses), with a near-the-money call."""
    store = ChainStore(chains_dir=chains_dir, universe_dir=universe_dir)
    day = store.trading_dates(ticker)[-1]
    quotes = store.chain(ticker, day)
    if not quotes:
        return f"check: {ticker} {day}: NO QUOTES READ BACK"
    spot = quotes[0].underlying
    calls = [q for q in quotes if q.kind.name == "CALL"] or quotes
    expiries = sorted({q.expiry for q in calls if q.expiry > day})
    pick = expiries[min(1, len(expiries) - 1)] if expiries else None
    near = [q for q in calls if q.expiry == pick] or calls
    q = min(near, key=lambda q: abs(q.strike - spot))
    return (f"check: {ticker} {day} read back {len(quotes):,} quotes; "
            f"spot {spot:.2f}; {q.expiry} {q.strike:g}C bid {q.bid:.2f} "
            f"ask {q.ask:.2f} iv {q.iv:.2f} delta {q.delta:.2f}; "
            f"active={store.is_active(ticker, day)}")


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m optdesk.data.refresh_av",
        description="Append fresh option chains + daily prices from Alpha Vantage "
                    "to the desk's stores, so research sees current markets.")
    ap.add_argument("--tickers", help="comma-separated (default: every ticker in the chain store)")
    ap.add_argument("--start", type=date.fromisoformat,
                    help="first date to fill (default: day after each ticker's last stored date)")
    ap.add_argument("--end", type=date.fromisoformat,
                    help="last date to fill (default: yesterday)")
    ap.add_argument("--fill-from", type=date.fromisoformat,
                    help="also retry every day still missing on/after this date (fills holes)")
    ap.add_argument("--recheck-days", type=int,
                    help="rolling --fill-from: retry missing days within N days of --end")
    ap.add_argument("--every", type=int, default=1,
                    help="fetch every Nth trading day (1 = daily, 5 ~ weekly)")
    ap.add_argument("--max-days", type=int, help="cap days per ticker (quick validation run)")
    ap.add_argument("--sleep", type=float, default=1.0,
                    help="min seconds between API calls (1.0 = at most 60/min)")
    ap.add_argument("--no-equity", action="store_true", help="don't extend the equity store")
    ap.add_argument("--existing-only", action="store_true",
                    help="only tickers already in the chain store (never seed a new one)")
    ap.add_argument("--dry-run", action="store_true", help="print the plan; no API calls")
    args = ap.parse_args(argv)

    # store locations resolved at call time (tests point these at a temp dir)
    dirs = dict(chains_dir=CHAINS_DIR, equity_dir=EQUITY_DIR, universe_dir=UNIVERSE_DIR)
    tickers = ([t.strip().upper() for t in args.tickers.split(",") if t.strip()]
               if args.tickers else store_tickers(CHAINS_DIR))
    end = args.end or (date.today() - timedelta(days=1))
    fill_from = args.fill_from or (end - timedelta(days=args.recheck_days)
                                   if args.recheck_days else None)

    if args.existing_only:
        stored = set(store_tickers(CHAINS_DIR))
        dropped = [t for t in tickers if t not in stored]
        if dropped:
            _log(f"not in the chain store (--existing-only): {', '.join(dropped)}")
        tickers = [t for t in tickers if t in stored]

    if args.dry_run:
        p = plan(tickers, start=args.start, end=end, every=args.every,
                 max_days=args.max_days, fill_from=fill_from, chains_dir=CHAINS_DIR)
        need = [x for x in p if x[1]]
        days = sum(x[1] for x in need)
        calls = days + len(need)
        ends = Counter(x[2] or "none" for x in p).most_common(3)
        _log("store now ends: " + ", ".join(f"{d} ({c} tickers)" for d, c in ends))
        _log(f"{len(need)}/{len(p)} ticker(s) need data through {end}: ~{days:,} chain "
             f"day(s), ~{calls:,} API calls, >= {calls * args.sleep / 3600:.1f} h "
             f"at --sleep {args.sleep:g}")
        return 0

    # one writer at a time: a nightly top-up must never race a long manual run
    # over the same files (both would rewrite them via the same temp names)
    Path(CHAINS_DIR).mkdir(parents=True, exist_ok=True)
    lock = open(Path(CHAINS_DIR) / ".refresh_av.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        _log("another refresh is already running; exiting without changes")
        lock.close()
        return 3

    from ..live.alpha_vantage import AlphaVantage
    av = AlphaVantage(timeout=60.0)  # big chains (SPY/QQQ) are multi-MB responses
    if not av.configured:
        _log("ALPHAVANTAGE_API_KEY is not set in this environment.")
        return 2
    probe = av.quote("SPY")
    if "error" in probe and classify(probe["error"]) == "fatal":
        _log(f"Alpha Vantage refused the key: {_short(probe['error'])}")
        return 2

    started = time.time()
    code = 0
    try:
        s = refresh(av, tickers, start=args.start, end=end, fill_from=fill_from,
                    every=args.every, max_days=args.max_days, sleep=args.sleep,
                    equity=not args.no_equity, existing_only=args.existing_only, **dirs)
    except FatalAVError as exc:
        _log(f"STOPPED: {exc}  (everything fetched so far is saved; re-run to resume)")
        return 2
    except KeyboardInterrupt:
        _log("interrupted (everything fetched so far is saved; re-run to resume)")
        return 130
    _log(f"DONE in {(time.time() - started) / 60:.1f} min: {s['tickers_updated']} "
         f"ticker(s) updated, {s['days']:,} chain day(s), {s['rows']:,} rows, "
         f"{s['equity_rows']:,} equity row(s), {s['calls']:,} API calls")
    if s["skipped"]:
        _log(f"skipped: {', '.join(s['skipped'])}")
    if s["gaps"]:
        g = s["gaps"]
        _log(f"{len(g)} day(s) still missing after a retry; any later run with "
             f"--fill-from {min(x.split()[1] for x in g)} retries just those: "
             f"{', '.join(g[:8])}{' ...' if len(g) > 8 else ''}")
    if s["updated"]:
        try:
            _log(readback(s["updated"][0], CHAINS_DIR, UNIVERSE_DIR))
        except Exception as exc:
            _log(f"check: read-back failed: {exc!r}")
            code = 1
    if s["targeted"] and not s["days"]:
        _log("NOTHING WAS WRITTEN although days were due — see the errors above.")
        code = 1
    _log("Restart the backend so the desk re-reads the store.")
    return code


if __name__ == "__main__":
    sys.exit(main())
