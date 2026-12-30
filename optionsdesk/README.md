# ATLAS — Automated Options Trading & Learning Desk

An agentic options desk that **suggests** strategies, **backtests** them with
honest cost accounting (spread, commissions, slippage, cost-of-carry,
survivorship), **learns** from results in a recursive walk-forward loop, then
graduates winners into **paper trading** — wired to step up to **IBKR live**.
Live market data via **Alpha Vantage** (premium tier).

```
                 ┌─────────────────────────────────────────────┐
   your data ──▶ │  data layer (survivorship-aware ChainStore)  │
  112 tickers    └───────────────┬─────────────────────────────┘
  4.5y greeks                    │
                 ┌───────────────▼───────────┐   ┌──────────────────┐
                 │  strategy library +       │   │ quant: BS greeks │
                 │  suggester (ranked specs) │◀──│ pricing / payoff │
                 └───────────────┬───────────┘   └──────────────────┘
                 ┌───────────────▼───────────┐
                 │  event-driven backtester  │  spread • commission •
                 │  (real cost model)        │  slippage • carry • survivorship
                 └───────────────┬───────────┘
                 ┌───────────────▼───────────┐   recursive self-improvement
                 │  learning loop            │   walk-forward IS/OOS, accept
                 │  (walk-forward search)    │   only if OOS objective improves
                 └───────────────┬───────────┘
        ┌────────────────────────┼────────────────────────┐
        ▼                        ▼                         ▼
 ┌─────────────┐        ┌────────────────┐        ┌────────────────┐
 │ paper desk  │        │ Alpha Vantage  │        │ IBKR seam      │
 │ (live uPnL) │        │ live quotes    │        │ (ib_insync)    │
 └─────────────┘        └────────────────┘        └────────────────┘
        ▲
        └────────────  FastAPI  ◀──  React/Three.js desk UI
```

## Layout

```
optionsdesk/
  backend/optdesk/
    contracts.py        shared domain types (the spine)
    config.py           settings (env-overridable)
    data/               ChainStore loader + synthetic sample generator
    quant/              Black-Scholes greeks, pricing, payoff
    strategies/         strategy library + ranked suggester
    backtest/           event-driven engine + portfolio accounting
    risk/               position sizing + portfolio risk budgeting
    learn/              recursive walk-forward learning loop
    rules/              live-rules sleeve: fixed rules, IV history, safety screen
    paper/              paper-trading broker (persisted)
    brokers/            broker base + IBKR live seam
    live/               Alpha Vantage premium client
    api/                FastAPI app (frontend talks to this)
  frontend/             Vite + React + Three.js animated desk UI
  data/                 your option chains + universe (see docs/DATA_CONTRACT.md)
  docs/                 DATA_CONTRACT.md, ARCHITECTURE.md
```

## Quick start — Docker (recommended)

One command brings up the API and the desk UI (nginx serves the SPA and
reverse-proxies `/api` to the backend, so it's a single origin):

```bash
cd optionsdesk
cp .env.example .env          # optional: add ALPHAVANTAGE_API_KEY etc.
docker compose up --build
# open http://localhost:8080   (API also exposed on :8000)
```

The backend seeds a synthetic store on first boot so the desk works immediately.
`./data` is bind-mounted — drop your real chains in and restart, no rebuild. The
paper-trading book persists in the `paperstate` volume.

## Quick start — local (no Docker)

```bash
# 1. backend
cd optionsdesk/backend
pip install -r requirements.txt
python -m optdesk.data.make_sample        # synthetic store so it runs now
python smoke_test.py                       # backtest + 2-iter learn, exits 0
bash run_api.sh                            # FastAPI on :8000

# 2. frontend (separate shell)
cd optionsdesk/frontend
npm install && npm run dev                 # desk UI on :5173
```

## Position sizing & risk budgeting

Every backtested/paper position is sized to a **risk budget**, not a flat lot.
`optdesk/risk/` provides:

- **Sizing rules** (`PositionSizer`): `fixed`, `fixed_fraction` (risk N% of equity
  per trade), `kelly` (fractional Kelly from POP × reward:risk — refuses
  negative-edge trades), and `risk_parity` (equal risk per slot).
- **Portfolio caps** (`RiskBudget`): total capital-at-risk, single-position,
  per-ticker, and per-sector concentration limits, plus a concurrency cap. A
  new position is trimmed to fit every live cap; the binding cap is reported.

Pass a `risk` block to a backtest, or preview sizing directly:

```bash
curl -s localhost:8000/api/risk/config
curl -s -X POST localhost:8000/api/risk/size \
  -H 'content-type: application/json' \
  -d '{"strategy":"iron_condor","ticker":"AAPL","equity":100000,
       "risk":{"method":"fixed_fraction","risk_per_trade":0.02,"per_ticker_frac":0.12}}'
# -> {"sizing":{"contracts":4,"unit_risk":474.5,"position_risk":1898.0,"reason":"ok",...}}
```

## Bringing your own data

Format your 112 tickers per **`docs/DATA_CONTRACT.md`** and drop them in
`data/chains/<TICKER>.parquet` + `data/universe/universe.csv`. Nothing else
changes — keep delisted names in place so the backtest stays survivorship-honest.

**Keeping it current.** Research only ever sees markets up to the store's last
date, so a one-time import goes stale. `python -m optdesk.data.refresh_av`
appends Alpha Vantage `HISTORICAL_OPTIONS` chains + `TIME_SERIES_DAILY` prices
(premium key) to the same files — schema-faithful, one row group per day,
resumable, and it retries days AV answers empty. See `deploy/README.md` for the
one-time backfill and the nightly top-up.

## Going live (later)

`pip install ib_insync`, run IB Gateway/TWS, set `OPTDESK_LIVE=1` and IBKR_* env
vars. The `brokers/ibkr.py` seam maps strategy legs to IB option combos. Paper
trading uses the identical fill/cost accounting as the backtester, so promotion
is apples-to-apples.

## AutoPilot — the autonomous loop

The desk can drive itself (**paper only**): on a schedule it re-runs the
learner across the universe, **promotes** configs whose *holdout* clears the
bar, **auto-opens** paper positions for the winners (sized by the risk budget,
gated by the equity signals), **manages** them with the same target/stop/DTE
exits as the backtester, and **feeds realized results back** — configs that
keep losing live get demoted. Controls, all in the Paper panel:

- **ENGAGE / KILL** — the kill switch. Off by default; one click stops all
  action before the next tick.
- **Circuit breaker** — a −3% day on the paper book trips the pilot and
  disables it until a human re-engages.
- Guardrails: max 5 open positions, ≤2 opens/cycle, 24h per-ticker cooldown,
  and it never touches positions you opened manually. Plus three added after
  the Dec 2026 forward test (long puts promoted at the bottom of a correction
  filled every slot, then lost in the rally):
  - **≤2 open positions per strategy** (`AUTO_MAX_PER_STRATEGY`), across all of
    that strategy's configs — one bet can't take every slot.
  - **Profitable before the holdout, too** (`AUTO_REQUIRE_OOS_RETURN`): the
    best params must also have made money in the search's own out-of-sample
    fold, so a config that only wins in the latest regime isn't promoted.
  - **Weekly re-test** (`AUTO_RETEST_DAYS`): each promoted config is re-run on
    its own tickers with fresh data; one that no longer clears the bar is
    benched (no new opens; open positions still run to their exits).

### Live-rules sleeve (off until screened)

Beside research, a second sleeve trades **three fixed, pre-registered rules**
from today's data — no parameter search, so there is nothing to overfit:

| Rule | When | Trade | Exits | Risk |
|---|---|---|---|---|
| R1 rich-vol spread | IV30 percentile ≥ 50% and IV/RV20 ≥ 1.2 | bull put spread above the 50-day average, bear call spread below (0.25Δ short, 0.15Δ wing, ~37 DTE) | +50% of credit, loss of 2× credit, 21 DTE | 2% |
| R2 index condor (SPY/IWM/QQQ) | IV pct ≥ 40%, IV/RV ≥ 1.25, RV10 < RV20, price within 3% of its 50-day average | iron condor, 0.16Δ shorts, 0.10Δ wings | same as R1 | 2% |
| R3 cheap-vol trend (experimental) | IV pct ≤ 20%, IV/RV ≤ 1.0, price > 50d > 200d (or the mirror) | 0.50Δ call (put), ~52 DTE | +100% of premium, 21 DTE, no stop | 1% |

Only liquid quotes are used (bid > 0, OI ≥ 100, spread ≤ max(10% of mid,
$0.05)). Each trading day starts from a watchlist of yesterday's closing
measures — the same inputs the screen tested — and every candidate is
re-checked against the **live** chain's IV before it opens.

- **Safety screen, veto only** (`python -m optdesk.rules.screen`): each rule
  runs through the backtester on the stored chains (from 2010 for SPY/IWM and
  April 2011 for QQQ) and must show ≥ 30 trades, a non-negative return, max
  drawdown no worse than −20%, and no trade worse than −3R. Results:
  `data/derived/rules_screen.json`.
- **Off by default**: list the rules that passed in `AUTO_RULES` (e.g. `R1,R3`).
- **Its own book**: 4 slots (`AUTO_RULES_MAX_OPEN`), at most 2 per rule, 8% of
  equity at risk in total; rules take turns until each has a live record, then
  the better live average R goes first. A rule is benched when its average R
  is below −0.25 after 6 closes, or it gives back half its peak profit.
- **Frozen**: parameters never auto-tune; a change is a new version (`R1@v2`)
  that must pass the screen again.

The IV history (`data/derived/iv30.parquet`) is built by
`python -m optdesk.rules.ivhist` and extended by the nightly top-up. A day
counts only if its quoted IVs reprice its near-the-money options: Alpha
Vantage's history before about 2010 has real prices but placeholder IVs.

API: `GET /api/auto/status` (includes the sleeve under `rules`),
`POST /api/auto/enable|disable`, `GET /api/auto/activity`. The pilot only ever
talks to the paper broker — the IBKR adapter is untouched by design.

## Trusting the numbers

Every modeling assumption (execution, assignment, carry, survivorship, the
learning loop's optimism) is documented in **`docs/ASSUMPTIONS.md`** with the
direction it biases results. The backend ships a pytest suite (`backend/tests/`)
covering greeks parity, cost-accounting identity, exit-trigger direction,
survivorship force-close, and risk-cap enforcement:

```bash
cd optionsdesk/backend && python -m pytest tests -q
```

> Research / educational tooling. Options trading carries substantial risk;
> backtested performance is not indicative of future results. Review every
> model and cost assumption before risking capital.
