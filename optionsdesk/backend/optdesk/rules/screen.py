"""
Historical safety screen for the live-rules sleeve — a VETO, not an optimizer.

Each rule version runs ONCE, with its frozen parameters and its live sizing and
exits, through the same backtest engine research uses (costs, next-day fills,
early assignment), over everything the store holds. It may trade live only if:

  1. enough trades       >= 30 trades in the period
  2. not a chronic loser total return after costs >= 0
  3. survivable drawdown max drawdown no deeper than 20% of the capital it traded
  4. sane fills          no single trade lost more than 3x its planned max loss

A rule that fails may be revised once, with a written reason, as a new version.
No tweaking until it passes — that would just be the overfitting this sleeve
exists to avoid.

    docker compose exec -T backend python -m optdesk.rules.screen [--rules R1,R2]

Needs the IV history first (``python -m optdesk.rules.ivhist``).
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from datetime import date
from typing import Callable, Optional

from ..backtest.engine import Backtester
from ..config import DATA_DIR
from ..data.loader import ChainStore, EquityStore
from .features import features_from_row, panel
from .ivhist import IV30_PATH, IvHistory
from .rules import RULES, Rule

MIN_TRADES = 30
MAX_DRAWDOWN = 0.20
WORST_TRADE_R = -3.0
CAPITAL = 100_000.0
RESULTS_PATH = DATA_DIR / "derived" / "rules_screen.json"

Log = Callable[[str], None]


def _log(msg: str) -> None:
    print(msg, flush=True)


def signals_for(rule: Rule, tickers: list[str], ivh: IvHistory,
                equity_store: Optional[EquityStore] = None) -> dict[date, dict[str, int]]:
    """day -> {ticker: direction} wherever the rule's condition holds."""
    out: dict[date, dict[str, int]] = {}
    for tk in tickers:
        if not rule.applies_to(tk):
            continue
        p = panel(tk, ivh, equity_store)
        for day, row in p.iterrows():
            d = rule.direction(features_from_row(tk, day, row))
            if d is not None:
                out.setdefault(day, {})[tk] = d
    return out


def screen_rule(rule: Rule, store: ChainStore, ivh: IvHistory,
                equity_store: Optional[EquityStore] = None,
                capital: float = CAPITAL, log: Log = _log) -> dict:
    """Run one rule through the engine and grade it against the four checks."""
    tickers = [t for t in store.tickers() if rule.applies_to(t)]
    started = time.time()
    sig = signals_for(rule, tickers, ivh, equity_store)
    days = sorted(sig)
    ranked = [d for tk in tickers for d in ivh.frame(tk).dropna().index]
    if not ranked:
        names = ", ".join(rule.universe) if rule.universe else "the store's tickers"
        return {"rule": rule.key, "title": rule.title, "passed": False,
                "error": f"no IV history for {names} (needs ~6 months of chains)"}
    start, end = min(ranked), max(ranked)
    log(f"{rule.key} {rule.title}: {len(tickers)} ticker(s), signals on {len(days)} "
        f"day(s), {start} -> {end}")
    budget = capital * rule.risk_per_trade
    built = {"specs": 0, "too_large": 0}

    def signal(tk: str, day: date, chain: list):
        d = sig.get(day, {}).get(tk)
        spec = None if d is None else rule.build(chain, d)
        if spec is not None:
            built["specs"] += 1
            if math.isfinite(spec.max_loss) and spec.max_loss > budget:
                built["too_large"] += 1    # one contract exceeds the per-trade risk
        return spec

    params = {
        "profit_target": rule.profit_target,
        "stop_mult": 1.0,                       # debit: only a total loss; credit: see below
        "stop_credit_mult": rule.stop_credit_mult,
        "close_dte": rule.close_dte,
        "max_concurrent": 2,                    # the live per-rule cap
        "min_dte_to_open": max(1, rule.min_dte_to_open - 4),  # fill is a day (or a weekend) later
        "use_signals": False,
    }
    res = Backtester(store).run(
        rule.key, params, tickers, start, end, capital=capital,
        risk={"risk_per_trade": rule.risk_per_trade},
        signal_fn=signal, candidates_fn=lambda d: sig.get(d, {}).keys())
    m, trades = res.metrics, res.trades
    rs = [t.pnl / t.capital_at_risk for t in trades if t.capital_at_risk > 0]
    years = max((end - start).days / 365.25, 1e-9)
    worst = min(rs) if rs else 0.0
    checks = {
        "enough trades": len(trades) >= MIN_TRADES,
        "not a chronic loser": m.total_return >= 0,
        "survivable drawdown": m.max_drawdown >= -MAX_DRAWDOWN,
        "sane fills": worst >= WORST_TRADE_R,
    }
    out = {
        "rule": rule.key, "title": rule.title,
        "period": [start.isoformat(), end.isoformat()], "years": round(years, 1),
        "tickers": len(tickers), "signal_days": len(days),
        "structures_built": built["specs"], "too_large_to_size": built["too_large"],
        "trades": len(trades), "trades_per_year": round(len(trades) / years, 1),
        "win_rate": round(m.win_rate, 3),
        "avg_r": round(sum(rs) / len(rs), 3) if rs else None,
        "worst_trade_r": round(worst, 2),
        "total_return": round(m.total_return, 4),
        "max_drawdown": round(m.max_drawdown, 4),
        "sharpe": round(m.sharpe, 2),
        "exits": dict(m.closed_reasons),
        "checks": checks,
        "passed": all(checks.values()),
        "seconds": round(time.time() - started, 1),
    }
    return out


def _fmt(r: dict) -> str:
    if r.get("error"):
        return f"{r['rule']}: {r['error']} -> FAIL"
    marks = " ".join(("ok " if v else "NO ") + k for k, v in r["checks"].items())
    big = (f", {r['too_large_to_size']} of {r['structures_built']} signals too large "
           f"for one contract" if r.get("too_large_to_size") else "")
    return (f"{r['rule']} {r['title']}: {r['trades']} trades ({r['trades_per_year']}/yr), "
            f"win {r['win_rate']:.0%}, avg R {r['avg_r']}, return {r['total_return']:+.1%}, "
            f"max DD {r['max_drawdown']:.1%}, worst trade {r['worst_trade_r']}R{big} "
            f"| {marks} -> {'PASS' if r['passed'] else 'FAIL'}")


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m optdesk.rules.screen",
                                 description="Veto-only historical screen for the "
                                             "live-rules sleeve.")
    ap.add_argument("--rules", help="comma-separated rule ids (default: all)")
    args = ap.parse_args(argv)
    ids = [r.strip().upper() for r in args.rules.split(",")] if args.rules else list(RULES)
    unknown = [i for i in ids if i not in RULES]
    if unknown:
        _log(f"unknown rule(s): {', '.join(unknown)}; known: {', '.join(RULES)}")
        return 2
    if not IV30_PATH.exists():
        _log("no IV history yet: run python -m optdesk.rules.ivhist first")
        return 2
    store, ivh, eq = ChainStore(), IvHistory(), EquityStore()
    results = []
    for i in ids:
        r = screen_rule(RULES[i], store, ivh, eq)
        results.append(r)
        _log(_fmt(r))
    RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    RESULTS_PATH.write_text(json.dumps(
        {"screened_at": date.today().isoformat(), "results": results}, indent=1, default=str))
    passed = [r["rule"] for r in results if r.get("passed")]
    _log(f"PASSED: {', '.join(passed) if passed else 'none'}"
         f"  (to trade them: AUTO_RULES={','.join(p.split('@')[0] for p in passed)} in .env)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
