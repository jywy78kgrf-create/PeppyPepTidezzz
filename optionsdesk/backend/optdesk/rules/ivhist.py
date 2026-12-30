"""
30-day at-the-money implied volatility per ticker per day — the history the
live-rules sleeve ranks today's IV against ("IV%": where today's IV sits in
its own past year).

Built from the stored option chains, read column-wise one day (row group) at a
time — no per-contract objects — and saved to ``data/derived/iv30.parquet`` as
``(ticker, date, iv30, spot)``. Incremental: a run only computes days the file
doesn't have yet, so it is cheap enough for the nightly top-up.

    docker compose exec -T backend python -m optdesk.rules.ivhist [--rebuild]

IV30 method: for the two expiries bracketing 30 days (>= 7 DTE), take the ATM
IV (call/put IVs averaged per strike, interpolated in strike to the spot), then
interpolate in total variance (sigma^2 * T) to exactly 30 days. With only one
side available, that expiry's ATM IV is used as is.

Price check: Alpha Vantage's older history has real prices but placeholder IVs
and greeks (before about Dec 2009 IV sits at ~1.5% even in the 2008 crash). So
a day counts only if the quoted IVs reprice its near-the-money out-of-the-money
options (Black-Scholes, median of model/mid within 0.5x-2x); placeholder IVs
miss by an order of magnitude.
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import date
from pathlib import Path
from typing import Callable, Iterable, Optional

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from ..config import CHAINS_DIR, DATA_DIR

DERIVED_DIR = DATA_DIR / "derived"
IV30_PATH = DERIVED_DIR / "iv30.parquet"
TARGET_DAYS = 30
MIN_DTE = 7
COLUMNS = ["ticker", "date", "iv30", "spot"]
CHECK_RATIO = (0.5, 2.0)    # model price at the quoted IV / quoted mid (median)
CHECK_BAND = 0.10           # out-of-the-money quotes within 10% of the spot
CHECK_MIN_MID = 0.05        # ignore penny quotes (relative errors explode)
CHECK_RATE = 0.02

Log = Callable[[str], None]


def _log(msg: str) -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------- #
# The estimator (pure numpy, one day at a time)
# --------------------------------------------------------------------------- #
def _atm_at(strike: np.ndarray, iv: np.ndarray, spot: float) -> Optional[float]:
    """ATM IV for one expiry: per-strike mean IV (calls and puts), linearly
    interpolated between the strikes bracketing the spot."""
    if strike.size == 0:
        return None
    near = np.argsort(np.abs(strike - spot))[:12]   # a few strikes either side
    ks = np.unique(strike[near])
    ivk = np.array([iv[near][strike[near] == k].mean() for k in ks])
    below, above = ks[ks <= spot], ks[ks >= spot]
    if below.size and above.size:
        k1, k2 = below.max(), above.min()
        i1, i2 = ivk[ks == k1][0], ivk[ks == k2][0]
        return float(i1 if k2 == k1 else i1 + (i2 - i1) * (spot - k1) / (k2 - k1))
    return float(ivk[np.argmin(np.abs(ks - spot))])


def _bs_price(S: float, K: np.ndarray, T: np.ndarray, r: float, sigma: np.ndarray,
              is_call: np.ndarray) -> np.ndarray:
    """Black-Scholes price, vectorised (no dividends)."""
    from scipy.special import ndtr
    st = sigma * np.sqrt(T)
    with np.errstate(divide="ignore", invalid="ignore"):
        d1 = (np.log(S / K) + (r + 0.5 * sigma * sigma) * T) / st
    d2 = d1 - st
    disc = np.exp(-r * T)
    call = S * ndtr(d1) - K * disc * ndtr(d2)
    put = K * disc * ndtr(-d2) - S * ndtr(-d1)
    return np.where(is_call, call, put)


def iv_matches_prices(dte: np.ndarray, strike: np.ndarray, iv: np.ndarray,
                      spot: float, bid: np.ndarray, ask: np.ndarray,
                      is_call: np.ndarray) -> Optional[bool]:
    """Do the quoted IVs reprice the near-the-money OTM options? None when there
    are too few usable quotes to tell."""
    mid = 0.5 * (bid + ask)
    otm = np.where(is_call, strike >= spot, strike <= spot)
    m = (otm & (np.abs(strike / spot - 1.0) <= CHECK_BAND) & (bid > 0) & (ask > 0)
         & (mid >= CHECK_MIN_MID) & (dte > 0))
    if m.sum() < 2:
        return None
    model = _bs_price(spot, strike[m], dte[m] / 365.0, CHECK_RATE, iv[m], is_call[m])
    ratio = float(np.median(model / mid[m]))
    return CHECK_RATIO[0] <= ratio <= CHECK_RATIO[1]


def atm_iv30(dte: np.ndarray, strike: np.ndarray, iv: np.ndarray,
             spot: float, bid: Optional[np.ndarray] = None,
             ask: Optional[np.ndarray] = None,
             is_call: Optional[np.ndarray] = None) -> Optional[float]:
    """30-day ATM implied vol for one day from aligned per-contract arrays.

    ``iv`` may be decimal (0.25) or percent (25.0) — values above 3 are read as
    percent, the same rule the chain loader uses. With ``bid``/``ask``/
    ``is_call`` the day must also pass the price check (None if it fails)."""
    if not spot or spot <= 0 or not np.isfinite(spot):
        return None
    dte = np.asarray(dte, dtype=float)
    strike = np.asarray(strike, dtype=float)
    iv = np.asarray(iv, dtype=float)
    iv = np.where(iv > 3.0, iv / 100.0, iv)
    ok = (np.isfinite(iv) & (iv > 0.01) & (iv < 5.0) & (dte >= MIN_DTE)
          & np.isfinite(strike) & (strike > 0))
    if bid is not None:
        bid = np.asarray(bid, dtype=float)
        ok &= bid > 0                               # quotes with a real market
    if not ok.any():
        return None
    checkable = bid is not None and ask is not None and is_call is not None
    if checkable:
        ask_ok = np.asarray(ask, dtype=float)[ok]
        call_ok = np.asarray(is_call, dtype=bool)[ok]
    dte, strike, iv = dte[ok], strike[ok], iv[ok]
    days = np.unique(dte)
    lo, hi = days[days <= TARGET_DAYS], days[days > TARGET_DAYS]
    picks = ([lo.max()] if lo.size else []) + ([hi.min()] if hi.size else [])
    if checkable:
        pk = np.isin(dte, picks)
        if iv_matches_prices(dte[pk], strike[pk], iv[pk], spot, bid[ok][pk],
                             ask_ok[pk], call_ok[pk]) is False:
            return None                             # placeholder IVs: not a real day
    atm = {}
    for d in picks:
        m = dte == d
        v = _atm_at(strike[m], iv[m], spot)
        if v is not None and v > 0:
            atm[float(d)] = v
    if not atm:
        return None
    if len(atm) == 1:
        return float(next(iter(atm.values())))
    (t1, v1), (t2, v2) = sorted(atm.items())
    w1, w2 = v1 * v1 * t1, v2 * v2 * t2               # total variance
    w30 = w1 + (w2 - w1) * (TARGET_DAYS - t1) / (t2 - t1)
    return float(np.sqrt(max(w30, 0.0) / TARGET_DAYS)) if w30 > 0 else None


def iv30_from_quotes(quotes: Iterable) -> Optional[tuple[float, float]]:
    """(iv30, spot) from a list of OptionQuote — e.g. a LIVE chain."""
    qs = [q for q in quotes]
    if not qs:
        return None
    spot = float(np.median([q.underlying for q in qs if q.underlying > 0] or [0.0]))
    if spot <= 0:
        return None
    asof = qs[0].asof
    v = atm_iv30(np.array([(q.expiry - asof).days for q in qs]),
                 np.array([q.strike for q in qs]),
                 np.array([q.iv for q in qs]), spot,
                 np.array([q.bid for q in qs]),
                 np.array([q.ask for q in qs]),
                 np.array([str(getattr(q.kind, "value", q.kind)).upper().startswith("C")
                           for q in qs]))
    return (v, spot) if v is not None else None


# --------------------------------------------------------------------------- #
# Building the history from the chain store
# --------------------------------------------------------------------------- #
def _canon_map(names: list[str]) -> dict[str, str]:
    """canonical column -> the file's actual column name."""
    from ..data.refresh_av import _canon
    out: dict[str, str] = {}
    for n in names:
        out.setdefault(_canon(n), n)
    return out


def _group_days(pf: pq.ParquetFile, asof_col: str) -> list[tuple[int, Optional[str]]]:
    """(row group, its single ISO day) — day None when the group spans days or
    has no usable statistics (it is then read and split)."""
    from ..data.loader import _as_date
    pos = pf.schema_arrow.names.index(asof_col)
    out = []
    md = pf.metadata
    for i in range(md.num_row_groups):
        day = None
        st = md.row_group(i).column(pos).statistics
        if st is not None and st.has_min_max:
            lo, hi = _as_date(st.min), _as_date(st.max)
            if lo is not None and lo == hi and lo == lo:
                day = lo.isoformat()
        out.append((i, day))
    return out


def ticker_rows(path: Path, ticker: str, have: set[str]) -> list[dict]:
    """IV30 rows for every stored day of one ticker not already in ``have``."""
    pf = pq.ParquetFile(path)
    cmap = _canon_map(pf.schema_arrow.names)
    need = ["asof", "expiry", "strike", "implied_volatility", "underlying_close"]
    if any(c not in cmap for c in need):
        return []
    extra = [c for c in ("bid", "ask", "option_type") if c in cmap]
    cols = [cmap[c] for c in need] + [cmap[c] for c in extra]
    rows: list[dict] = []
    for i, day in _group_days(pf, cmap["asof"]):
        if day is not None and day in have:
            continue
        df = pf.read_row_group(i, columns=cols).to_pandas()
        df = df.rename(columns={v: k for k, v in cmap.items()})   # -> canonical names
        df["asof"] = pd.to_datetime(df["asof"], errors="coerce")
        df["expiry"] = pd.to_datetime(df["expiry"], errors="coerce")
        for ts, g in df.dropna(subset=["asof", "expiry"]).groupby("asof"):
            d = ts.date().isoformat()
            if d in have:
                continue
            spot_vals = pd.to_numeric(g["underlying_close"], errors="coerce")
            spot = float(spot_vals[spot_vals > 0].median()) if (spot_vals > 0).any() else 0.0
            v = atm_iv30((g["expiry"] - ts).dt.days.to_numpy(),
                         pd.to_numeric(g["strike"], errors="coerce").to_numpy(),
                         pd.to_numeric(g["implied_volatility"], errors="coerce").to_numpy(),
                         spot,
                         pd.to_numeric(g["bid"], errors="coerce").to_numpy()
                         if "bid" in g else None,
                         pd.to_numeric(g["ask"], errors="coerce").to_numpy()
                         if "ask" in g else None,
                         g["option_type"].astype(str).str.upper().str.startswith("C").to_numpy()
                         if "option_type" in g else None)
            if v is not None:
                rows.append({"ticker": ticker, "date": d, "iv30": round(v, 6),
                             "spot": round(spot, 4)})
                have.add(d)
    return rows


def build(chains_dir: Path = CHAINS_DIR, out_path: Path = IV30_PATH,
          tickers: Optional[list[str]] = None, rebuild: bool = False,
          log: Log = _log) -> dict:
    """Add every missing (ticker, day) to the IV30 history; returns a summary."""
    out_path = Path(out_path)
    old = (pd.read_parquet(out_path) if out_path.exists() and not rebuild
           else pd.DataFrame(columns=COLUMNS))
    have: dict[str, set[str]] = {tk: set(g["date"]) for tk, g in old.groupby("ticker")}
    files = sorted(p for p in Path(chains_dir).glob("*.parquet") if not p.name.startswith("."))
    if tickers:
        want = {t.upper() for t in tickers}
        files = [p for p in files if p.stem.upper() in want]
    new: list[dict] = []
    for n, f in enumerate(files, 1):
        tk = f.stem.upper()
        rows = ticker_rows(f, tk, have.setdefault(tk, set()))
        new.extend(rows)
        if rows:
            log(f"[{n}/{len(files)}] {tk}: +{len(rows)} day(s)")
    if new:
        out = pd.concat([old, pd.DataFrame(new, columns=COLUMNS)], ignore_index=True)
        out = (out.drop_duplicates(["ticker", "date"], keep="last")
               .sort_values(["ticker", "date"]).reset_index(drop=True))
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_name(f".{out_path.name}.tmp")
        out.to_parquet(tmp, index=False)
        os.replace(tmp, out_path)
        total = len(out)
    else:
        total = len(old)
    return {"tickers": len(files), "added": len(new), "total": total}


# --------------------------------------------------------------------------- #
# Reading it back
# --------------------------------------------------------------------------- #
class IvHistory:
    """Per-ticker IV30 series with a no-lookahead percentile."""

    def __init__(self, path: Path = IV30_PATH, frame: Optional[pd.DataFrame] = None):
        df = frame if frame is not None else (
            pd.read_parquet(path) if Path(path).exists() else pd.DataFrame(columns=COLUMNS))
        self._by: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        for tk, g in df.groupby("ticker"):
            g = g.sort_values("date")
            days = np.array([date.fromisoformat(str(x)[:10]).toordinal() for x in g["date"]])
            self._by[str(tk).upper()] = (days, g["iv30"].to_numpy(dtype=float))

    def tickers(self) -> list[str]:
        return sorted(self._by)

    def last_day(self, ticker: str) -> Optional[date]:
        s = self._by.get(ticker.upper())
        return date.fromordinal(int(s[0][-1])) if s is not None and s[0].size else None

    def value(self, ticker: str, day: date) -> Optional[float]:
        s = self._by.get(ticker.upper())
        if s is None:
            return None
        i = np.searchsorted(s[0], day.toordinal())
        return float(s[1][i]) if i < len(s[0]) and s[0][i] == day.toordinal() else None

    def percentile(self, ticker: str, day: date, value: Optional[float] = None,
                   window: int = 252, min_obs: int = 120) -> Optional[float]:
        """Mid-rank percentile of ``value`` (default: that day's IV30) among the
        up-to-``window`` observations strictly BEFORE ``day``."""
        s = self._by.get(ticker.upper())
        if s is None:
            return None
        v = self.value(ticker, day) if value is None else value
        if v is None or not np.isfinite(v):
            return None
        i = np.searchsorted(s[0], day.toordinal())      # first index >= day
        past = s[1][max(0, i - window):i]
        if past.size < min_obs:
            return None
        return float(((past < v).sum() + 0.5 * (past == v).sum()) / past.size)

    def frame(self, ticker: str, window: int = 252, min_obs: int = 120) -> pd.DataFrame:
        """date-indexed DataFrame[iv30, iv_pct] for one ticker (each day ranked
        against the window before it) — the screen's vectorised path."""
        s = self._by.get(ticker.upper())
        if s is None:
            return pd.DataFrame(columns=["iv30", "iv_pct"])
        days, iv = s
        pct = np.full(iv.size, np.nan)
        for i in range(iv.size):
            past = iv[max(0, i - window):i]
            if past.size >= min_obs:
                pct[i] = ((past < iv[i]).sum() + 0.5 * (past == iv[i]).sum()) / past.size
        idx = [date.fromordinal(int(d)) for d in days]
        return pd.DataFrame({"iv30": iv, "iv_pct": pct}, index=idx)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m optdesk.rules.ivhist",
                                 description="Build/extend the 30-day ATM IV history "
                                             "from the stored option chains.")
    ap.add_argument("--tickers", help="comma-separated (default: every chain file)")
    ap.add_argument("--rebuild", action="store_true", help="recompute everything")
    args = ap.parse_args(argv)
    tickers = [t.strip() for t in args.tickers.split(",")] if args.tickers else None
    s = build(CHAINS_DIR, IV30_PATH, tickers=tickers, rebuild=args.rebuild)
    _log(f"IV30 history: {s['tickers']} ticker(s) scanned, +{s['added']:,} day(s), "
         f"{s['total']:,} total -> {IV30_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
