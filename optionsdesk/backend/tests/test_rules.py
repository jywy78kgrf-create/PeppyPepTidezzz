"""Live-rules sleeve: IV history, market measures, rule conditions and
structures, the safety screen's engine hooks, and the autopilot sleeve — all
offline (fake chains, fake broker, no Alpha Vantage)."""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from optdesk.auto.pilot import AutoConfig, AutoPilot
from optdesk.contracts import OptionQuote, OptionType, PaperPosition
from optdesk.rules import ivhist
from optdesk.rules.features import eod_features, equity_frame, live_features, panel
from optdesk.rules.ivhist import IvHistory, atm_iv30, iv30_from_quotes
from optdesk.rules.rules import RULES, Features, liquid_chain

ASOF = date(2026, 7, 1)
NOW = datetime(2026, 7, 1, 14, 0, 0)     # Wednesday 10:00 ET: market open
NEAR = date(2026, 8, 7)                  # 37 DTE
FAR = date(2026, 8, 21)                  # 51 DTE
P, C = OptionType.PUT, OptionType.CALL


def _q(tk, kind, strike, bid, ask, delta, expiry=NEAR, oi=500, iv=0.30,
       und=100.0, asof=ASOF):
    return OptionQuote(tk, asof, expiry, float(strike), kind, bid, ask,
                       round((bid + ask) / 2, 4), 100, oi, iv, delta,
                       0.02, -0.03, 0.10, 0.01, und)


def rules_chain(tk="AAA", asof=ASOF, expiries=(NEAR, FAR), oi=500):
    out = []
    for exp in expiries:
        out += [
            _q(tk, P, 95, 3.00, 3.20, -0.30, exp, oi, asof=asof),
            _q(tk, P, 92, 2.00, 2.10, -0.25, exp, oi, asof=asof),
            _q(tk, P, 88, 1.00, 1.08, -0.15, exp, oi, asof=asof),
            _q(tk, P, 85, 0.60, 0.65, -0.10, exp, oi, asof=asof),
            _q(tk, P, 100, 5.00, 5.20, -0.50, exp, oi, asof=asof),
            _q(tk, C, 100, 5.00, 5.20, 0.50, exp, oi, asof=asof),
            _q(tk, C, 105, 3.00, 3.20, 0.30, exp, oi, asof=asof),
            _q(tk, C, 108, 2.00, 2.10, 0.25, exp, oi, asof=asof),
            _q(tk, C, 112, 1.00, 1.08, 0.15, exp, oi, asof=asof),
            _q(tk, C, 115, 0.60, 0.65, 0.10, exp, oi, asof=asof),
        ]
    return out


def feats(tk="AAA", **kw) -> Features:
    base = dict(ticker=tk, day=ASOF, iv30=0.30, iv_pct=0.60, rv20=0.20,
                rv10=0.15, close=105.0, sma50=100.0, sma200=95.0)
    base.update(kw)
    return Features(**base)


# --------------------------------------------------------------------------- #
# IV30 estimator
# --------------------------------------------------------------------------- #
def test_iv30_flat_surface_is_that_vol():
    dte = np.array([20, 20, 40, 40])
    strike = np.array([95, 105, 95, 105])
    assert atm_iv30(dte, strike, np.full(4, 0.25), 100.0) == pytest.approx(0.25)


def test_iv30_reads_percent_quotes_as_decimals():
    dte = np.array([30, 30])
    strike = np.array([95, 105])
    assert atm_iv30(dte, strike, np.array([25.0, 25.0]), 100.0) == pytest.approx(0.25)


def test_iv30_interpolates_total_variance_across_expiries():
    dte = np.array([20, 20, 40, 40])
    strike = np.array([95, 105, 95, 105])
    iv = np.array([0.20, 0.20, 0.30, 0.30])
    w1, w2 = 0.20 ** 2 * 20, 0.30 ** 2 * 40
    expect = math.sqrt((w1 + (w2 - w1) * (30 - 20) / (40 - 20)) / 30)
    assert atm_iv30(dte, strike, iv, 100.0) == pytest.approx(expect)


def test_iv30_interpolates_to_the_spot_between_strikes():
    dte = np.array([30, 30])
    strike = np.array([100, 105])
    iv = np.array([0.20, 0.25])
    assert atm_iv30(dte, strike, iv, 102.0) == pytest.approx(0.22)


def test_iv30_ignores_dead_quotes_and_expiring_contracts():
    dte = np.array([30, 30, 3, 3])
    strike = np.array([95, 105, 95, 105])
    iv = np.array([0.25, 0.25, 0.90, 0.90])
    bid = np.array([0.0, 0.0, 1.0, 1.0])     # the 30-day quotes have no bid
    assert atm_iv30(dte, strike, iv, 100.0, bid) is None
    assert atm_iv30(dte, strike, iv, 100.0) == pytest.approx(0.25)  # 3 DTE dropped


def test_iv30_from_a_live_chain():
    got = iv30_from_quotes(rules_chain())
    assert got is not None
    assert got[0] == pytest.approx(0.30) and got[1] == pytest.approx(100.0)


# Real Alpha Vantage rows (strike, type, bid, ask, IV) near the money. Before
# ~2010 AV's history has real prices but placeholder IVs (1.488%...), sometimes
# only near the money - IWM on 2009-12-01 is such a day; QQQ on 2011-04-01 is
# a normal one (its placeholder rows are deep in the money, unused).
_IWM_2009_12_01 = (59.08, 18, [
    (53, "C", 6.18, 6.28, 0.38560), (53, "P", 0.17, 0.19, 0.35633),
    (54, "C", 5.28, 5.38, 0.37584), (54, "P", 0.24, 0.25, 0.33682),
    (55, "C", 4.35, 4.45, 0.33682), (55, "P", 0.33, 0.34, 0.31731),
    (56, "C", 3.50, 3.58, 0.31731), (56, "P", 0.47, 0.50, 0.29780),
    (57, "C", 2.72, 2.77, 0.01488), (57, "P", 0.66, 0.68, 0.08317),
    (58, "C", 2.00, 2.04, 0.01488), (58, "P", 0.93, 0.96, 0.04415),
    (59, "C", 1.39, 1.42, 0.01488), (59, "P", 1.32, 1.34, 0.01488),
    (60, "C", 0.89, 0.90, 0.04415), (60, "P", 1.80, 1.84, 0.01488),
    (61, "C", 0.52, 0.55, 0.07341), (61, "P", 2.43, 2.48, 0.01488),
    (62, "C", 0.28, 0.30, 0.11244), (62, "P", 3.15, 3.25, 0.01488),
    (63, "C", 0.14, 0.16, 0.13195), (64, "C", 0.07, 0.09, 0.16122)])
_QQQ_2011_04_01 = (57.47, 15, [
    (44, "C", 13.36, 13.56, 0.01488), (48, "C", 9.34, 9.56, 0.01488),
    (52, "C", 5.50, 5.55, 0.29780), (52, "P", 0.04, 0.05, 0.26853),
    (53, "C", 4.52, 4.58, 0.26853), (53, "P", 0.07, 0.08, 0.25877),
    (54, "C", 3.55, 3.61, 0.22951), (54, "P", 0.11, 0.11, 0.22951),
    (55, "C", 2.64, 2.66, 0.21000), (55, "P", 0.17, 0.18, 0.20024),
    (56, "C", 1.77, 1.78, 0.18073), (56, "P", 0.30, 0.31, 0.18073),
    (57, "C", 1.02, 1.03, 0.16122), (57, "P", 0.55, 0.56, 0.17097),
    (58, "C", 0.46, 0.47, 0.15146), (58, "P", 0.98, 1.00, 0.15146),
    (59, "C", 0.14, 0.15, 0.14170), (59, "P", 1.67, 1.68, 0.13195),
    (60, "C", 0.03, 0.04, 0.13195), (60, "P", 2.56, 2.58, 0.13195)])


def _arrays(chain):
    spot, dte, rows = chain
    k = np.array([r[0] for r in rows], float)
    return (np.full(k.size, float(dte)), k, np.array([r[4] for r in rows]), spot,
            np.array([r[2] for r in rows]), np.array([r[3] for r in rows]),
            np.array([r[1] == "C" for r in rows]))


def test_price_check_rejects_placeholder_ivs():
    dte, k, iv, spot, bid, ask, call = _arrays(_IWM_2009_12_01)
    assert ivhist.iv_matches_prices(dte, k, iv, spot, bid, ask, call) is False
    assert atm_iv30(dte, k, iv, spot, bid, ask, call) is None
    assert atm_iv30(dte, k, iv, spot, bid) < 0.02      # what it would have stored


def test_price_check_passes_a_real_day():
    dte, k, iv, spot, bid, ask, call = _arrays(_QQQ_2011_04_01)
    assert ivhist.iv_matches_prices(dte, k, iv, spot, bid, ask, call) is True
    assert atm_iv30(dte, k, iv, spot, bid, ask, call) == pytest.approx(0.159, abs=0.002)


def test_build_skips_days_whose_ivs_fail_the_price_check(tmp_path):
    from optdesk.quant.greeks import bs_price
    chains = tmp_path / "chains"
    chains.mkdir()
    rows = []
    for d, quoted_iv in ((date(2026, 6, 1), 0.25), (date(2026, 6, 2), 0.0149)):
        for exp_days in (20, 40):
            for k in (90.0, 95.0, 100.0, 105.0, 110.0):
                for kind in (OptionType.CALL, OptionType.PUT):
                    px = bs_price(100.0, k, exp_days / 365, 0.02, 0.25, kind)  # real prices
                    rows.append({"asof": pd.Timestamp(d),
                                 "expiry": pd.Timestamp(d + timedelta(days=exp_days)),
                                 "strike": k, "option_type": kind.value,
                                 "bid": round(px * 0.98, 2), "ask": round(px * 1.02 + 0.01, 2),
                                 "implied_volatility": quoted_iv, "underlying_close": 100.0})
    pd.DataFrame(rows).to_parquet(chains / "AAA.parquet", index=False)
    out = tmp_path / "iv30.parquet"
    assert ivhist.build(chains, out, log=lambda m: None)["added"] == 1
    df = pd.read_parquet(out)
    assert df["date"].tolist() == ["2026-06-01"]
    assert df["iv30"].iloc[0] == pytest.approx(0.25, abs=1e-6)


# --------------------------------------------------------------------------- #
# IV history: build from the chain store, read back without lookahead
# --------------------------------------------------------------------------- #
def _write_chain_file(path, days, iv=0.25, spot=100.0):
    rows = []
    for d in days:
        for exp_days, k in ((20, 95.0), (20, 105.0), (40, 95.0), (40, 105.0)):
            rows.append({"asof": pd.Timestamp(d), "expiry": pd.Timestamp(d + timedelta(days=exp_days)),
                         "strike": k, "option_type": "put", "bid": 1.0, "ask": 1.1,
                         "implied_volatility": iv, "underlying_close": spot})
    pd.DataFrame(rows).to_parquet(path, index=False)


def test_build_is_incremental(tmp_path):
    chains = tmp_path / "chains"
    chains.mkdir()
    days = [date(2026, 6, 1) + timedelta(days=i) for i in range(3)]
    _write_chain_file(chains / "AAA.parquet", days)
    out = tmp_path / "iv30.parquet"
    s1 = ivhist.build(chains, out, log=lambda m: None)
    assert s1["added"] == 3 and s1["total"] == 3
    df = pd.read_parquet(out)
    assert list(df.columns) == ivhist.COLUMNS
    assert df["iv30"].tolist() == pytest.approx([0.25] * 3)
    s2 = ivhist.build(chains, out, log=lambda m: None)
    assert s2["added"] == 0 and s2["total"] == 3
    _write_chain_file(chains / "AAA.parquet", days + [date(2026, 6, 4)])
    assert ivhist.build(chains, out, log=lambda m: None)["added"] == 1


def _ivh(values, start=date(2025, 1, 1), tk="AAA") -> IvHistory:
    days = [(start + timedelta(days=i)).isoformat() for i in range(len(values))]
    return IvHistory(frame=pd.DataFrame({"ticker": tk, "date": days, "iv30": values,
                                         "spot": 100.0}))


def test_percentile_uses_only_days_strictly_before():
    vals = list(np.linspace(0.10, 0.40, 150)) + [0.05]
    h = _ivh(vals)
    last = date(2025, 1, 1) + timedelta(days=150)
    assert h.last_day("AAA") == last
    assert h.percentile("AAA", last) == pytest.approx(0.0)   # lowest vs. its past
    assert h.percentile("AAA", last, value=1.0) == pytest.approx(1.0)
    # frame() ranks each day the same way
    assert h.frame("AAA")["iv_pct"].iloc[-1] == pytest.approx(0.0)


def test_percentile_needs_enough_history():
    h = _ivh(list(np.linspace(0.1, 0.4, 100)))
    assert h.percentile("AAA", date(2025, 1, 1) + timedelta(days=99)) is None
    assert h.percentile("ZZZ", date(2025, 1, 1)) is None


# --------------------------------------------------------------------------- #
# Market measures (no lookahead)
# --------------------------------------------------------------------------- #
class FakeEquity:
    def __init__(self, closes: dict[str, list[tuple[date, float]]]):
        self._c = closes

    def ohlcv(self, ticker):
        if ticker.upper() not in self._c:
            raise FileNotFoundError(ticker)
        d, c = zip(*self._c[ticker.upper()])
        return pd.DataFrame({"date": list(d), "close": list(c)})


def _closes(n, start=date(2025, 1, 1), f=lambda i: 100.0 + i):
    return [(start + timedelta(days=i), f(i)) for i in range(n)]


def test_equity_frame_averages_and_realized_vol():
    eq = FakeEquity({"AAA": _closes(220)})
    fr = equity_frame("AAA", eq)
    closes = np.array([100.0 + i for i in range(220)])
    assert fr["sma50"].iloc[49] == pytest.approx(closes[:50].mean())
    assert math.isnan(fr["sma50"].iloc[48])
    assert fr["sma200"].iloc[-1] == pytest.approx(closes[-200:].mean())
    lr = np.diff(np.log(closes))[-20:]
    assert fr["rv20"].iloc[-1] == pytest.approx(lr.std() * math.sqrt(252))
    assert equity_frame("ZZZ", eq).empty


def test_panel_uses_the_prior_sessions_equity():
    start = date(2025, 1, 1)
    eq = FakeEquity({"AAA": _closes(300, start)})
    h = _ivh([0.2] * 300, start)
    p = panel("AAA", h, eq)
    d = start + timedelta(days=250)
    assert p.loc[d, "close"] == pytest.approx(100.0 + 249)   # the day BEFORE d


def test_live_features_rank_live_iv_against_the_past():
    start = date(2025, 1, 1)
    eq = FakeEquity({"AAA": _closes(300, start)})
    h = _ivh(list(np.linspace(0.10, 0.40, 300)), start)
    today = start + timedelta(days=300)
    f = live_features("AAA", today, 0.50, h, eq)
    assert f.iv_pct == pytest.approx(1.0) and f.iv30 == pytest.approx(0.50)
    assert f.close == pytest.approx(100.0 + 299)
    e = eod_features("AAA", h, eq)
    assert e.day == start + timedelta(days=299)
    assert e.close == pytest.approx(100.0 + 298)


# --------------------------------------------------------------------------- #
# Rule conditions
# --------------------------------------------------------------------------- #
def test_r1_rich_vol_direction_follows_the_trend():
    r1 = RULES["R1"]
    assert r1.direction(feats()) == +1                            # above sma50
    assert r1.direction(feats(close=95.0)) == -1                  # below sma50
    assert r1.direction(feats(iv_pct=0.40)) is None               # vol not rich
    assert r1.direction(feats(iv30=0.22)) is None                 # IV/RV 1.1 < 1.2
    assert r1.direction(feats(sma50=None)) is None                # missing input


def test_r2_only_trades_calm_index_etfs():
    r2 = RULES["R2"]
    calm = dict(iv_pct=0.50, iv30=0.26, rv20=0.20, rv10=0.15, close=101.0, sma50=100.0)
    assert r2.direction(feats("SPY", **calm)) == 0
    assert r2.direction(feats("AAPL", **calm)) is None             # not an index ETF
    assert r2.direction(feats("SPY", **{**calm, "close": 104.0})) is None  # 4% off trend
    assert r2.direction(feats("SPY", **{**calm, "rv10": 0.25})) is None    # vol rising


def test_r3_cheap_vol_needs_an_aligned_trend():
    r3 = RULES["R3"]
    cheap = dict(iv_pct=0.10, iv30=0.18, rv20=0.20)
    assert r3.direction(feats(close=110.0, sma50=105.0, sma200=100.0, **cheap)) == +1
    assert r3.direction(feats(close=90.0, sma50=95.0, sma200=100.0, **cheap)) == -1
    assert r3.direction(feats(close=110.0, sma50=100.0, sma200=105.0, **cheap)) is None
    assert r3.direction(feats(close=110.0, sma50=105.0, sma200=100.0,
                              **{**cheap, "iv_pct": 0.30})) is None


# --------------------------------------------------------------------------- #
# Structures
# --------------------------------------------------------------------------- #
def test_liquidity_rule():
    good = _q("AAA", P, 90, 1.00, 1.08, -0.2)
    cheap = _q("AAA", P, 80, 0.02, 0.06, -0.02)       # $0.04 wide: within $0.05
    thin = _q("AAA", P, 91, 1.00, 1.08, -0.2, oi=50)
    no_bid = _q("AAA", P, 92, 0.00, 0.10, -0.2)
    wide = _q("AAA", P, 93, 1.00, 1.30, -0.2)         # 26% of mid
    assert liquid_chain([good, cheap, thin, no_bid, wide]) == [good, cheap]


def test_r1_builds_the_spread_for_the_direction():
    bull = RULES["R1"].build(rules_chain(), +1)
    assert bull.name == "bull_put_spread"
    assert sorted(l.strike for l in bull.legs) == [88.0, 92.0]
    assert bull.legs[0].expiry == NEAR
    assert bull.meta["rule"] == "R1@v1"
    assert bull.max_profit == pytest.approx(101.0)
    assert bull.max_loss == pytest.approx(299.0)
    bear = RULES["R1"].build(rules_chain(), -1)
    assert bear.name == "bear_call_spread"
    assert sorted(l.strike for l in bear.legs) == [108.0, 112.0]


def test_r2_condor_and_r3_long_option():
    ic = RULES["R2"].build(rules_chain("SPY"), 0)
    assert ic.name == "iron_condor"
    assert sorted(l.strike for l in ic.legs) == [85.0, 88.0, 112.0, 115.0]
    call = RULES["R3"].build(rules_chain(), +1)
    assert call.name == "long_call" and call.legs[0].expiry == FAR
    assert call.legs[0].strike == 100.0
    assert RULES["R3"].build(rules_chain(), -1).name == "long_put"


def test_build_refuses_short_dated_or_illiquid_chains():
    soon = date(2026, 7, 21)                            # 20 DTE < R1's 25
    assert RULES["R1"].build(rules_chain(expiries=(soon,)), +1) is None
    assert RULES["R3"].build(rules_chain(expiries=(NEAR,)), +1) is None  # 37 < 40
    assert RULES["R1"].build(rules_chain(oi=20), +1) is None


# --------------------------------------------------------------------------- #
# Backtest hooks used by the safety screen
# --------------------------------------------------------------------------- #
def test_credit_stop_at_a_multiple_of_the_credit():
    from optdesk.backtest.engine import CostModel
    from optdesk.backtest.portfolio import Portfolio
    chain = rules_chain()
    spec = RULES["R1"].build(chain, +1)
    pf = Portfolio(100_000.0, CostModel(), 0.04)
    pos = pf.open(spec, chain, ASOF, profit_target=0.5, stop_mult=1.0, stop_credit_mult=2.0)
    entry = pf._net_mark(spec, chain, ASOF)
    assert entry < 0                                     # short premium
    assert pos.stop_value == pytest.approx(entry * 3.0)  # lose 2x the credit
    plain = Portfolio(100_000.0, CostModel(), 0.04).open(spec, chain, ASOF, 0.5, 1.0)
    assert plain.stop_value == pytest.approx(entry - plain.capital_at_risk)


class TinyStore:
    """Two tickers, ten sessions, the same liquid chain every day."""

    def __init__(self):
        self.days = [date(2026, 6, 1) + timedelta(days=i) for i in range(10)]
        self.reads: list[str] = []

    def tickers(self):
        return ["AAA", "BBB"]

    def trading_dates(self, tk):
        return list(self.days)

    def chain(self, tk, day):
        self.reads.append(tk)
        return rules_chain(tk, asof=day, expiries=(date(2026, 7, 17), date(2026, 8, 21)))

    def is_active(self, tk, day):
        return True

    def delisted_tickers(self):
        return []

    @property
    def universe(self):
        return pd.DataFrame({"ticker": ["AAA", "BBB"], "sector": ["Tech", "Energy"]})


def test_engine_rule_mode_reads_only_candidate_chains():
    from optdesk.backtest.engine import Backtester
    store = TinyStore()
    first = store.days[0]

    def signal(tk, day, chain):
        return RULES["R1"].build(chain, +1)

    res = Backtester(store).run(
        "R1@v1", {"stop_credit_mult": 2.0, "min_dte_to_open": 21, "use_signals": False,
                  "max_concurrent": 2},
        ["AAA", "BBB"], first, store.days[-1], capital=100_000.0,
        risk={"risk_per_trade": 0.02}, signal_fn=signal,
        candidates_fn=lambda d: {"AAA"} if d == first else set())
    assert "BBB" not in store.reads                     # never a candidate: never read
    assert len(res.trades) == 1 and res.trades[0].ticker == "AAA"
    t = res.trades[0]
    assert t.capital_at_risk > 0                       # the screen's R denominator
    assert t.capital_at_risk == pytest.approx(299.0 * 6, rel=0.05)


def test_screen_grades_a_rule(monkeypatch):
    from optdesk.rules import screen
    store = TinyStore()
    days = [store.days[0] - timedelta(days=200 - i) for i in range(200)] + store.days
    ivh = IvHistory(frame=pd.DataFrame(
        {"ticker": "AAA", "date": [d.isoformat() for d in days],
         "iv30": list(np.linspace(0.10, 0.20, 200)) + [0.40] * 10, "spot": 100.0}))
    # IV jumps to 0.40 vs. a ~0.09 realized vol; price chops around its average
    eq = FakeEquity({"AAA": [(d, 105.0 + (0.3 if i % 2 else -0.3))
                             for i, d in enumerate(days)]})
    res = screen.screen_rule(RULES["R1"], store, ivh, eq, log=lambda m: None)
    assert res["signal_days"] > 0 and res["trades"] >= 1
    assert res["checks"]["enough trades"] is False       # 30+ needed
    assert res["passed"] is False
    assert set(res) >= {"win_rate", "avg_r", "worst_trade_r", "max_drawdown",
                        "too_large_to_size", "exits"}
    missing = screen.screen_rule(RULES["R2"], store, ivh, eq, log=lambda m: None)
    assert missing["passed"] is False and "SPY" in missing["error"]


# --------------------------------------------------------------------------- #
# The autopilot's rules sleeve
# --------------------------------------------------------------------------- #
class Broker:
    def __init__(self, total=100_000.0):
        self._positions: list[PaperPosition] = []
        self.total = total
        self.opened: list = []
        self._n = 0

    def mark_live(self, av, store=None):
        return {"live": False}

    def snapshot(self, live=False, force=False):
        return None

    def positions(self):
        return list(self._positions)

    def equity(self):
        return {"total": self.total, "cash": self.total, "upnl": 0.0}

    def open(self, spec, chain, qty=1):
        self._n += 1
        pos = PaperPosition(ticker=spec.ticker, spec_name=spec.name,
                            opened=datetime(2026, 7, 1, 12, 0, self._n), legs=[],
                            cost_basis=100.0 * qty, current_value=100.0 * qty,
                            upnl=0.0, status="OPEN")
        self._positions.append(pos)
        self.opened.append((spec, qty))
        return pos

    def close(self, idx, reason=None):
        pos = self._positions[idx]
        pos.status = "CLOSED"
        return pos

    def add_user_position(self, tk):
        self._positions.append(PaperPosition(
            ticker=tk, spec_name="long_call", opened=datetime(2026, 6, 1, 15, 0),
            legs=[], cost_basis=100.0, current_value=100.0, upnl=0.0, status="OPEN"))


class SleeveStore:
    def __init__(self, tickers=("AAA", "BBB", "CCC", "DDD", "EEE", "SPY")):
        self._t = list(tickers)

    def tickers(self):
        return list(self._t)

    def trading_dates(self, tk):
        return [ASOF - timedelta(days=1)]

    def chain(self, tk, asof):
        return rules_chain(tk)

    @property
    def universe(self):
        return pd.DataFrame({"ticker": self._t, "sector": ["S%d" % i for i in range(len(self._t))]})


def _cfg(**kw) -> AutoConfig:
    base = dict(research_interval_hr=0, trade_interval_min=0,
                avoid_earnings_short_premium=False, require_vrp_for_short_premium=False,
                rules_enabled=("R1", "R2", "R3"))
    base.update(kw)
    return AutoConfig(**base)


def _pilot(tmp_path, broker, cands, cfg=None, confirm=None, clock=None, fetched=None):
    store = SleeveStore()
    calls = {"watch": 0}

    def watch(now, rules):
        calls["watch"] += 1
        return list(cands)

    def chain_fn(tk):
        if fetched is not None:
            fetched.append(tk)
        return rules_chain(tk)

    p = AutoPilot(store=store, config=cfg or _cfg(), state_path=tmp_path / "auto.json",
                  broker_factory=lambda: broker, av_factory=lambda: None,
                  learn_fn=lambda *a: {"best_params": {}, "holdout": {"score": 0.0}},
                  live_chain_fn=chain_fn, now_fn=clock or (lambda: NOW),
                  rules_watch_fn=watch,
                  rules_confirm_fn=confirm or (lambda rule, tk, chain, now, d: True))
    p._watch_calls = calls
    p.enable()
    return p


def test_sleeve_is_off_unless_rules_are_listed(tmp_path):
    broker = Broker()
    p = _pilot(tmp_path, broker, [("AAA", "R1@v1", +1)], cfg=_cfg(rules_enabled=()))
    p.run_trade_cycle()
    assert broker.opened == [] and p._watch_calls["watch"] == 0
    assert p.status()["rules"]["enabled"] == []


def test_status_flags_unknown_rule_ids(tmp_path):
    p = _pilot(tmp_path, Broker(), [], cfg=_cfg(rules_enabled=("R1", "R4")))
    rs = p.status()["rules"]
    assert rs["enabled"] == ["R1", "R4"] and rs["unknown"] == ["R4"]


def test_rule_open_is_sized_attributed_and_managed(tmp_path):
    broker = Broker()
    p = _pilot(tmp_path, broker, [("AAA", "R1@v1", +1)], cfg=_cfg(max_open_positions=0))
    p.run_trade_cycle()
    assert len(broker.opened) == 1
    spec, qty = broker.opened[0]
    assert spec.name == "bull_put_spread"
    assert spec.meta["config_id"] == "rule:R1@v1" and spec.meta["rule"] == "R1@v1"
    assert qty == 6                                    # floor(2% x 100k / $299)
    m = next(iter(p._state["managed"].values()))
    assert m["rule"] == "R1@v1" and m["config_id"] == "rule:R1@v1"
    assert m["target_upnl"] == pytest.approx(0.5 * 101.0 * 6)
    assert m["stop_upnl"] == pytest.approx(-2.0 * 101.0 * 6)
    assert m["close_by"] == (NEAR - timedelta(days=21)).isoformat()
    assert m["risk"] == pytest.approx(299.0 * 6)
    assert any("rule R1@v1" in a["detail"] for a in p.activity())


def test_sleeve_has_its_own_slots(tmp_path):
    broker = Broker()
    for tk in ("U1", "U2", "U3", "U4", "U5"):          # research's 5 slots: full
        broker.add_user_position(tk)
    cands = [("AAA", "R1@v1", +1), ("BBB", "R3@v1", +1), ("CCC", "R1@v1", -1)]
    p = _pilot(tmp_path, broker, cands)
    p.run_trade_cycle()
    assert len(broker.opened) == 2                     # 2 opens per cycle
    assert {s.ticker for s, _ in broker.opened} == {"AAA", "BBB"}
    # and the sleeve's positions don't eat research's slots
    research_open = [x for x in broker.positions()
                     if x.status == "OPEN" and not p._is_rule_pos(x)]
    assert len(research_open) == 5


def test_research_still_opens_beside_rule_positions(tmp_path):
    broker = Broker()
    p = _pilot(tmp_path, broker, [("CCC", "R1@v1", +1), ("DDD", "R1@v1", -1)],
               cfg=_cfg(max_open_positions=1))
    p.run_trade_cycle()                                # rules open CCC + DDD
    assert len(broker.opened) == 2
    p._state["promoted"].append({
        "id": "c1", "strategy": "long_call", "tickers": ["AAA"], "params": {},
        "holdout_score": 1.0, "holdout_return": 0.05,
        "promoted_at": "2026-07-01T00:00:00", "realized_pnl": 0.0, "closed_trades": 0,
        "consecutive_losses": 0, "peak_realized": 0.0, "active": True})
    p.run_trade_cycle(NOW + timedelta(minutes=5))
    research = [s for s, _ in broker.opened if s.meta.get("config_id") == "c1"]
    assert len(research) == 1 and research[0].ticker == "AAA"


def test_two_per_rule_and_four_in_the_sleeve(tmp_path):
    broker = Broker()
    cands = [("AAA", "R1@v1", +1), ("BBB", "R1@v1", +1), ("CCC", "R1@v1", +1),
             ("DDD", "R3@v1", +1), ("EEE", "R3@v1", -1), ("SPY", "R2@v1", 0)]
    p = _pilot(tmp_path, broker, cands, cfg=_cfg(max_open_positions=0,
                                                 max_opens_per_cycle=10))
    p.run_trade_cycle()
    by_rule = {}
    for s, _ in broker.opened:
        by_rule[s.meta["rule"]] = by_rule.get(s.meta["rule"], 0) + 1
    assert sum(by_rule.values()) == 4
    assert max(by_rule.values()) <= 2
    assert set(by_rule) == {"R1@v1", "R2@v1", "R3@v1"}  # rules take turns


def test_live_check_failures_are_retried_hourly_and_capped(tmp_path):
    broker = Broker()
    fetched: list[str] = []
    cands = [(tk, "R1@v1", +1) for tk in ("AAA", "BBB", "CCC", "DDD", "EEE")]
    p = _pilot(tmp_path, broker, cands, cfg=_cfg(rules_fetch_per_cycle=3),
               confirm=lambda *a: False, fetched=fetched)
    p.run_trade_cycle()
    assert fetched == ["AAA", "BBB", "CCC"] and broker.opened == []
    p.run_trade_cycle(NOW + timedelta(minutes=5))
    assert fetched[3:] == ["DDD", "EEE"]               # the rest; AAA-CCC wait
    p.run_trade_cycle(NOW + timedelta(minutes=10))
    assert len(fetched) == 5
    p.run_trade_cycle(NOW + timedelta(minutes=65))
    assert fetched[5:] == ["AAA", "BBB", "CCC"]


def test_watchlist_is_computed_once_a_day(tmp_path):
    broker = Broker()
    p = _pilot(tmp_path, broker, [], cfg=_cfg())
    p.run_trade_cycle()
    p.run_trade_cycle(NOW + timedelta(minutes=5))
    assert p._watch_calls["watch"] == 1
    p.run_trade_cycle(NOW + timedelta(days=1))
    assert p._watch_calls["watch"] == 2


def test_close_feeds_the_rules_record_and_benches_losers(tmp_path):
    broker = Broker()
    p = _pilot(tmp_path, broker, [("AAA", "R1@v1", +1)], cfg=_cfg(max_open_positions=0))
    p.run_trade_cycle()
    pos = broker.positions()[0]
    pos.upnl = 400.0                                   # past the +303 target
    p.run_trade_cycle(NOW + timedelta(minutes=5))
    st = p.status()["rules"]["stats"]["R1@v1"]
    assert st["closed"] == 1 and st["sum_r"] == pytest.approx(400.0 / 1794.0, abs=1e-4)
    m = {"rule": "R1@v1", "risk": 1000.0}
    for _ in range(6):
        p._settle_rule(m, -1000.0)                     # -1R each
    st = p.status()["rules"]["stats"]["R1@v1"]
    assert st["active"] is False and "average R" in st["benched_reason"]
    before = len(broker.opened)
    p.run_trade_cycle(NOW + timedelta(days=2))
    assert len(broker.opened) == before        # benched: no new opens


def test_rule_bench_on_giving_back_half_the_peak(tmp_path):
    p = _pilot(tmp_path, Broker(), [], cfg=_cfg())
    m = {"rule": "R1@v1", "risk": 1000.0}
    for pnl in (500.0, 500.0, 500.0, 500.0, -600.0, -600.0):  # peak 2000 -> 800
        p._settle_rule(m, pnl)
    st = p._state["rules"]["R1@v1"]
    assert st["active"] is False and "gave back" in st["benched_reason"]


def test_r3_positions_keep_their_no_stop_exit(tmp_path):
    broker = Broker()
    p = _pilot(tmp_path, broker, [("AAA", "R3@v1", +1)],
               cfg=_cfg(max_open_positions=0, long_stop_frac=0.5))
    p.run_trade_cycle()
    spec, qty = broker.opened[0]
    assert spec.name == "long_call" and qty == 1      # $510 premium vs a $1,000 budget
    pos = broker.positions()[0]
    pos.upnl = -400.0                                  # -78%: research's 50% stop would fire
    p.run_trade_cycle(NOW + timedelta(minutes=5))
    assert pos.status == "OPEN"
    pos.upnl = 520.0                                   # +100% of the premium
    p.run_trade_cycle(NOW + timedelta(minutes=10))
    assert pos.status == "CLOSED"


def test_sleeve_risk_cap_limits_size(tmp_path):
    broker = Broker()
    p = _pilot(tmp_path, broker, [("AAA", "R1@v1", +1)],
               cfg=_cfg(max_open_positions=0, rules_risk_frac=0.01))
    p.run_trade_cycle()
    assert broker.opened[0][1] == 3                    # floor($1,000 / $299)


def test_env_lists_the_rules(monkeypatch):
    from optdesk.auto.pilot import _env_config
    monkeypatch.setenv("AUTO_RULES", " r1, R3 ,")
    monkeypatch.setenv("AUTO_RULES_MAX_OPEN", "3")
    cfg = _env_config()
    assert cfg.rules_enabled == ("R1", "R3") and cfg.rules_max_open == 3
    monkeypatch.delenv("AUTO_RULES")
    assert _env_config().rules_enabled == ()
