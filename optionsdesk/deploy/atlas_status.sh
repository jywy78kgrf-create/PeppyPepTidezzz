#!/bin/sh
# ATLAS at a glance: data refresh, research, promoted strategies, the
# live-rules sleeve, paper book.
# From your machine:  ssh root@<SERVER_IP> "sh ~/optionsdesk/deploy/atlas_status.sh"
cd /root/optionsdesk || exit 1
echo "== DATA"
if [ -f data/refresh.log ]; then
  grep -E '^DONE|RESET_DONE|REFRESH STOPPED|still missing after|^skipped' data/refresh.log | tail -5 | cut -c1-200 | sed 's/^/  /'
else
  echo "  no refresh log"
fi
echo "  nightly top-up cron installed: $(crontab -l 2>/dev/null | grep -c optdesk.data.refresh_av)"
if [ -f data/refresh-nightly.log ]; then
  echo "  last nightly run: $(date -u -r data/refresh-nightly.log '+%F %H:%M UTC')"
  grep -E '^DONE|still missing after|STOPPED|already running' data/refresh-nightly.log | tail -3 | cut -c1-200 | sed 's/^/    /'
fi
docker compose exec -T backend python - <<'PY'
import json
import os
import urllib.request
from collections import Counter, defaultdict

BASE = os.environ.get("ATLAS_API", "http://localhost:8000")


def get(path):
    try:
        with urllib.request.urlopen(BASE + path, timeout=90) as r:
            return json.load(r)
    except Exception as exc:  # report it, never crash the summary
        return {"_error": f"{type(exc).__name__}: {exc}"}


def money(x):
    if not isinstance(x, (int, float)):
        return "n/a"
    return f"-${-x:,.0f}" if x < 0 else f"${x:,.0f}"


def pct(x):
    return f"{x * 100:+.1f}%" if isinstance(x, (int, float)) else "n/a"


def t16(x):
    return str(x or "never")[:16].replace("T", " ")


def screen_results():
    """The live-rules safety screen's last results file, or None."""
    try:
        from optdesk.rules.screen import RESULTS_PATH
        path = str(RESULTS_PATH)
    except Exception:  # an older build without the rules package
        path = "/app/data/derived/rules_screen.json"
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return None


def iv_history():
    """(tickers, rows, latest day) of the IV30 history, or None."""
    try:
        import pandas as pd
        from optdesk.rules.ivhist import IV30_PATH
        df = pd.read_parquet(IV30_PATH, columns=["ticker", "date"])
        return df["ticker"].nunique(), len(df), str(df["date"].max())[:10]
    except Exception:
        return None


def rules_section(st, tr, out, screen=screen_results, ivh=iv_history):
    out("== RULES SLEEVE")
    rl = None if "_error" in st else st.get("rules")
    if rl is None:
        out("  not in this build")
        return
    en = rl.get("enabled") or []
    if en:
        out(f"  ON: {', '.join(en)} | {rl.get('max_open')} slots of its own, "
            f"max {rl.get('max_per_rule')} per rule")
    else:
        out("  OFF (AUTO_RULES not set): nothing trades until a rule passes the screen")
    if rl.get("unknown"):
        out(f"  unknown rule ids in AUTO_RULES (ignored): {', '.join(rl['unknown'])}")
    h = ivh()
    out(f"  IV history: {h[0]} tickers, {h[1]:,} days, latest {h[2]}" if h
        else "  IV history: not built yet (python -m optdesk.rules.ivhist)")
    sc = screen()
    if not sc:
        out("  safety screen: not run yet (python -m optdesk.rules.screen)")
    else:
        out(f"  safety screen ({sc.get('screened_at')}):")
        for r in sc.get("results") or []:
            if r.get("error"):
                out(f"    {r.get('rule')} FAIL: {r['error']}")
                continue
            failed = [k for k, v in (r.get("checks") or {}).items() if not v]
            wr = r.get("win_rate")
            out(f"    {r.get('rule')} {'PASS' if r.get('passed') else 'FAIL'}: "
                f"{r.get('trades')} trades ({r.get('trades_per_year')}/yr), win "
                + (f"{wr:.0%}" if isinstance(wr, (int, float)) else "n/a")
                + f", avg R {r.get('avg_r')}, return {pct(r.get('total_return'))}, "
                f"max DD {pct(r.get('max_drawdown'))}"
                + (f" | failed: {', '.join(failed)}" if failed else ""))
    if rl.get("watch_date"):
        out(f"  watchlist {rl['watch_date']}: {rl.get('watch_candidates')} candidate(s)")
    for key, s in sorted((rl.get("stats") or {}).items()):
        n = s.get("closed") or 0
        avg = f", avg R {(s.get('sum_r') or 0) / n:+.2f}" if n else ""
        out(f"  {key}: {n} closed{avg}, net {money(s.get('pnl'))} | "
            + ("trading" if s.get("active", True) else f"benched ({s.get('benched_reason')})"))
    mine = [t for t in tr if str(t.get("config_id") or "").startswith("rule:")]
    if mine:
        pnl = [float(t.get("pnl") or 0) for t in mine]
        wins = sum(1 for x in pnl if x > 0)
        out(f"  closed rule trades: {len(mine)}, {wins} winners "
            f"({wins / len(mine):.0%}), net {money(sum(pnl))}")


def report(get=get, out=print):
    st = get("/api/auto/status")
    rs = get("/api/auto/research")
    ev = get("/api/ledger/events?limit=10000").get("events") or []
    alltr = get("/api/ledger/trades?limit=10000").get("trades") or []
    tr = [t for t in alltr if t.get("closed")]
    owner = {(t.get("ticker"), str(t.get("opened"))[:19]): t.get("config_id") for t in alltr}
    bk = get("/api/paper/positions")

    out("== AUTOPILOT")
    if "_error" in st:
        out(f"  status unavailable: {st['_error']}")
    else:
        br = st.get("breaker") or {}
        brk = f"TRIPPED ({br.get('reason')})" if br.get("tripped") else "clear"
        out(f"  enabled {st.get('enabled')} | breaker {brk} | "
            f"fresh start {t16(st.get('activated_at'))} UTC")
        out(f"  last research {t16(st.get('last_research'))} | "
            f"last trade cycle {t16(st.get('last_trade_cycle'))}")
        c = st.get("config") or {}
        dd = c.get("max_holdout_drawdown")
        out(f"  research every {c.get('research_interval_hr')}h; promotion bar: holdout "
            f"score >= {c.get('min_holdout_score')}, return > 0, "
            f">= {c.get('min_holdout_trades')} trades, drawdown <= "
            + (f"{dd * 100:.0f}%" if isinstance(dd, (int, float)) else "n/a"))
        if "max_open_per_strategy" in c:
            out(f"  guardrails: max {c.get('max_open_per_strategy')} open per strategy | "
                f"must profit before test window: {c.get('require_positive_oos_return')} | "
                f"re-test every {c.get('retest_days')} days")

    out("== RESEARCH")
    if "_error" in rs:
        out(f"  unavailable: {rs['_error']}")
    else:
        out(f"  sweep #{rs.get('sweep_number')}: {rs.get('sweep_done')}/"
            f"{rs.get('sweep_total')} batches ({rs.get('batches_done')} since the fresh start)")
        cur = rs.get("current") or {}
        if cur.get("active"):
            out(f"  running now: {cur.get('strategy')} on {','.join(cur.get('tickers') or [])}, "
                f"window {cur.get('start')} -> {cur.get('end')}")
    learn = [e for e in ev if e.get("kind") == "research"
             and str(e.get("detail", "")).startswith("learning ")]
    rej = [e for e in ev if e.get("kind") == "research"
           and "NOT promoted" in str(e.get("detail", ""))]
    pro = [e for e in ev if e.get("kind") == "promote"]
    out(f"  tested {len(learn)} -> promoted {len(pro)}, rejected {len(rej)}")
    rt = [str(e.get("detail", "")) for e in ev if e.get("kind") == "research"]
    rt_pass = sum(1 for d in rt if ": re-test passed" in d)
    rt_fail = sum(1 for d in rt if ": re-test FAILED" in d)
    if rt_pass or rt_fail:
        out(f"  weekly re-tests: {rt_pass} passed, {rt_fail} failed (benched)")
    if learn:
        newest = str(learn[0].get("detail"))  # the ledger lists newest first
        out(f"  newest test window: {newest[newest.rfind('(') + 1:].rstrip(')')}")
        tested = Counter(str(e.get("detail")).split()[1] for e in learn)
        out("  tested per strategy: " + ", ".join(f"{k} {v}" for k, v in sorted(tested.items())))
    reasons, close = Counter(), []
    for e in rej:
        d = str(e.get("detail"))
        strat = d.split(":")[0]
        for part in d[d.find("(") + 1:d.rfind(")")].split(", "):
            key = part.split("=")[0]
            reasons[key] += 1
            if key == "score":
                try:
                    close.append((float(part.split("=")[1]), strat))
                except (ValueError, IndexError):
                    pass
    if reasons:
        names = {"score": "score under bar", "return": "lost money in holdout",
                 "trades": "too few trades", "maxdd": "drawdown too deep",
                 "oos_return": "lost money before test window"}
        out("  why rejected: " + ", ".join(f"{names.get(k, k)} {v}"
                                          for k, v in reasons.most_common()))
    if close:
        close.sort(reverse=True)
        out("  best scores that missed: " + ", ".join(f"{s} {v:.2f}" for v, s in close[:4]))

    out("== PROMOTED STRATEGIES")
    prom = [] if "_error" in st else (st.get("promoted") or [])
    if not prom:
        out("  none yet")
    for p in prom:
        out(f"  {p.get('strategy')} on {','.join(p.get('tickers') or [])}: holdout score "
            f"{p.get('holdout_score')}, return {pct(p.get('holdout_return'))}, promoted "
            f"{str(p.get('promoted_at'))[:10]} | {p.get('closed_trades')} closed trades, "
            f"realized {money(p.get('realized_pnl'))} | "
            + ("trading" if p.get("active") else "benched")
            + (f", last re-test {str(p.get('last_retest'))[:10]}" if p.get("last_retest") else ""))

    rules_section(st, tr, out)

    out("== PAPER BOOK")
    eq = bk.get("equity") or {}
    if "_error" in bk or not eq:
        out(f"  unavailable: {bk.get('_error', 'no equity data')}")
    else:
        start, tot = eq.get("starting_cash") or 0, eq.get("total") or 0
        chg = f" ({(tot / start - 1) * 100:+.2f}%)" if start else ""
        live = "live" if bk.get("live") else f"not live: {bk.get('mark_reason') or 'n/a'}"
        out(f"  equity {money(tot)} vs {money(start)} start{chg} | realized "
            f"{money(eq.get('realized'))} | open P&L {money(eq.get('upnl'))} | marks {live}")
        opens = [p for p in bk.get("positions") or [] if p.get("status") == "OPEN"]
        out(f"  open positions: {len(opens)}")
        for p in opens[:10]:
            cid = str(owner.get((p.get("ticker"), str(p.get("opened"))[:19])) or "")
            tag = f" [{cid[5:]}]" if cid.startswith("rule:") else ""
            out(f"    {p.get('ticker')} {p.get('spec_name')}{tag}: cost "
                f"{money(p.get('cost_basis'))}, now {money(p.get('current_value'))}, "
                f"P&L {money(p.get('upnl'))}")
    if tr:
        pnl = [float(t.get("pnl") or 0) for t in tr]
        wins = sum(1 for x in pnl if x > 0)
        by = defaultdict(float)
        for t, x in zip(tr, pnl):
            by[t.get("strategy") or "?"] += x
        out(f"  closed trades since reset: {len(tr)}, {wins} winners "
            f"({wins / len(tr):.0%}), net {money(sum(pnl))}")
        out("  by strategy: " + ", ".join(f"{k} {money(v)}"
                                         for k, v in sorted(by.items(), key=lambda kv: kv[1])))
    else:
        out("  closed trades since reset: 0")


report()
PY
