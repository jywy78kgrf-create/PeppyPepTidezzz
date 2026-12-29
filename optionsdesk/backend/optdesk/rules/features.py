"""
Market measures for the rules, built the same way for the historical screen and
for live trading so the two can't drift apart:

* IV30 and its percentile — from the IV history (or a live chain's IV30 ranked
  against that history);
* price, 50/200-day averages and 10/20-day realized vol — from the equity store,
  using only closes strictly BEFORE the decision day (no lookahead).
"""
from __future__ import annotations

import math
from datetime import date
from typing import Optional

import numpy as np
import pandas as pd

from ..data.loader import EquityStore
from .ivhist import IvHistory
from .rules import Features

_EQ_COLS = ["close", "sma50", "sma200", "rv20", "rv10"]
_ANNUAL = math.sqrt(252)


def equity_frame(ticker: str, equity_store: Optional[EquityStore] = None) -> pd.DataFrame:
    """date-indexed [close, sma50, sma200, rv20, rv10]; row d uses closes through d.
    Empty when the ticker has no equity file."""
    store = equity_store if equity_store is not None else EquityStore()
    try:
        df = store.ohlcv(ticker)
    except FileNotFoundError:
        return pd.DataFrame(columns=_EQ_COLS)
    close = pd.to_numeric(df["close"], errors="coerce")
    with np.errstate(divide="ignore", invalid="ignore"):
        lr = np.log(close / close.shift(1))
    out = pd.DataFrame({
        "close": close.to_numpy(),
        "sma50": close.rolling(50, min_periods=50).mean().to_numpy(),
        "sma200": close.rolling(200, min_periods=200).mean().to_numpy(),
        "rv20": (lr.rolling(20, min_periods=20).std(ddof=0) * _ANNUAL).to_numpy(),
        "rv10": (lr.rolling(10, min_periods=10).std(ddof=0) * _ANNUAL).to_numpy(),
    }, index=list(df["date"]))
    return out


def _num(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def panel(ticker: str, ivh: IvHistory,
          equity_store: Optional[EquityStore] = None) -> pd.DataFrame:
    """One row per IV-history day: iv30, iv_pct (that day) + the equity measures
    as of the PRIOR session. The screen evaluates the rules row by row on this."""
    iv = ivh.frame(ticker)
    if iv.empty:
        return pd.DataFrame(columns=["iv30", "iv_pct", *_EQ_COLS])
    eq = equity_frame(ticker, equity_store)
    out = iv.copy()
    if eq.empty:
        for c in _EQ_COLS:
            out[c] = np.nan
        return out
    left = pd.DataFrame({"day": pd.to_datetime(list(iv.index))})
    right = eq.copy()
    right["day"] = pd.to_datetime(list(eq.index))
    m = pd.merge_asof(left, right.sort_values("day"), on="day",
                      direction="backward", allow_exact_matches=False)
    for c in _EQ_COLS:
        out[c] = m[c].to_numpy()
    return out


def features_from_row(ticker: str, day: date, row) -> Features:
    return Features(ticker=ticker.upper(), day=day,
                    iv30=_num(row.get("iv30")), iv_pct=_num(row.get("iv_pct")),
                    rv20=_num(row.get("rv20")), rv10=_num(row.get("rv10")),
                    close=_num(row.get("close")), sma50=_num(row.get("sma50")),
                    sma200=_num(row.get("sma200")))


def _prior_equity(ticker: str, day: date,
                  equity_store: Optional[EquityStore]) -> dict:
    eq = equity_frame(ticker, equity_store)
    if eq.empty:
        return {}
    prior = eq[[d < day for d in eq.index]]
    return {} if prior.empty else prior.iloc[-1].to_dict()


def live_features(ticker: str, today: date, live_iv30: Optional[float],
                  ivh: IvHistory, equity_store: Optional[EquityStore] = None) -> Features:
    """Today's measures with a LIVE IV30, ranked against the history before today."""
    e = _prior_equity(ticker, today, equity_store)
    pct = ivh.percentile(ticker, today, value=live_iv30) if live_iv30 else None
    return Features(ticker=ticker.upper(), day=today, iv30=_num(live_iv30), iv_pct=pct,
                    rv20=_num(e.get("rv20")), rv10=_num(e.get("rv10")),
                    close=_num(e.get("close")), sma50=_num(e.get("sma50")),
                    sma200=_num(e.get("sma200")))


def eod_features(ticker: str, ivh: IvHistory,
                 equity_store: Optional[EquityStore] = None) -> Optional[Features]:
    """Measures as of the latest stored session — the same inputs the screen
    uses for a signal on that day (it then fills on the next session)."""
    day = ivh.last_day(ticker)
    if day is None:
        return None
    e = _prior_equity(ticker, day, equity_store)
    return Features(ticker=ticker.upper(), day=day, iv30=_num(ivh.value(ticker, day)),
                    iv_pct=_num(ivh.percentile(ticker, day)), rv20=_num(e.get("rv20")),
                    rv10=_num(e.get("rv10")), close=_num(e.get("close")),
                    sma50=_num(e.get("sma50")), sma200=_num(e.get("sma200")))
