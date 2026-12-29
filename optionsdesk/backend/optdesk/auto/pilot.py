"""
AutoPilot — the autonomous loop: research -> promote -> paper-trade -> manage
-> learn from results. PAPER TRADING ONLY: this module drives PaperBroker and
never imports or touches the IBKR adapter.

Safety model (all persisted in STATE_DIR/autopilot.json):
  * KILL SWITCH: ``enabled`` defaults to False; every tick checks it first.
    Disabling takes effect before the next action.
  * CIRCUIT BREAKER: if book equity falls more than ``daily_loss_limit_frac``
    below the day's anchor, the pilot trips, disables itself, and stays off
    until a human re-enables it.
  * BOUNDED ACTIONS: max open positions, max opens per cycle, per-ticker
    cooldown, and the desk's PositionSizer/RiskBudget caps on every open.
  * DEMOTION: a promoted config that keeps losing live (consecutive losing
    closes) is demoted — realized results feed back into what gets traded.

Decisions are made on the latest end-of-day chain (the same semantics the
backtester is validated under); live Alpha Vantage quotes are used to mark and
manage open positions.
"""
from __future__ import annotations

import json
import math
import threading
import traceback
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

from ..config import SETTINGS, STATE_DIR
from ..contracts import StrategySpec
from ..data.loader import ChainStore
from ..risk import PositionSizer, RiskBudget, RiskConfig, unit_risk_for

ACTIVITY_CAP = 200


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class AutoConfig:
    """Autopilot knobs. Conservative by default — this is a probe, not a bot
    trying to look busy."""
    trade_interval_min: int = 5          # manage/open cadence
    research_enabled: bool = True        # master switch: False hard-parks research
    research_interval_hr: float = 6.0    # how often a research batch runs
    research_batch_tickers: int = 6      # tickers per research batch
    learn_iters: int = 6                 # learning-loop iterations per batch
    lookback_days: int = 540             # history window for research

    # promotion bar
    min_holdout_score: float = 0.30      # objective (sortino) on the holdout
    require_positive_holdout_return: bool = True
    min_holdout_trades: int = 8          # fewer trades = promotion on noise
    max_holdout_drawdown: float = 0.15   # reject configs that cratered in holdout
    max_promoted: int = 5
    # The best params must ALSO have made money in the search's own
    # out-of-sample fold — the stretch just BEFORE the holdout. A config that
    # only wins in the holdout is a bet that the latest regime continues, not
    # an edge (Dec 2026: long puts promoted at the bottom of a correction, then
    # a 7.5% rally). Skipped only if the learner reports no pre-holdout result.
    require_positive_oos_return: bool = True
    # Re-validate each promoted config on ITS OWN tickers this often (days); a
    # config that fails is benched: no new opens, open positions still managed
    # to their exits. The sweep can't do this — its ticker groups shift between
    # sweeps whenever the universe isn't a multiple of the batch size.
    retest_days: float = 7.0

    # entry edge: short premium only when implied > realized vol (VRP > 0)
    require_vrp_for_short_premium: bool = True

    # never sell premium through an earnings report (the classic blowup).
    # Fail-open: if the calendar can't be fetched, entries are NOT blocked.
    avoid_earnings_short_premium: bool = True
    earnings_buffer_days: int = 1        # also avoid reports just past expiry

    # trading guardrails
    max_open_positions: int = 5
    # one strategy can't fill every slot: open positions of the same strategy
    # (across all its promoted configs) are capped here. 0 = no cap.
    max_open_per_strategy: int = 2
    max_opens_per_cycle: int = 2
    ticker_cooldown_hr: float = 24.0
    profit_target: float = 0.50          # fraction of max profit to capture
    stop_mult: float = 1.0               # stop at 1x total position risk
    # Long/debit stop as a fraction of premium. DEFAULT 2.0 = effectively OFF
    # (>100% of premium can't happen, so it never fires — long options ride to
    # their exit, loss bounded at premium). A tight fraction-of-premium stop
    # SEEMS prudent ("cut the losers") but a 2021-2026 backtest showed it makes
    # long calls WORSE across regimes (-62% vs -52%): long options are already
    # bounded-risk and convex, so an early stop just books recoverable losses
    # plus round-trip costs and forfeits the occasional big winner. Left as a
    # tunable knob (AUTO_LONG_STOP_FRAC) but off by default. Credit/defined-risk
    # structures are unaffected — they use the stop_mult rule.
    long_stop_frac: float = 2.0
    close_dte: int = 7

    # self-protection
    daily_loss_limit_frac: float = 0.03  # trip breaker at -3% on the day
    # Demotion benches a promoted strategy on GENUINE underperformance, not a
    # normal cold streak. A high win-rate, positive-expectancy strategy strings
    # a few losses together by chance — demoting on raw loss-count benches your
    # winners for variance. So judge on P&L health first, with a long
    # consecutive-loss run only as a backstop.
    demote_after_losses: int = 6         # consecutive-loss BACKSTOP (was 3)
    demote_drawdown_frac: float = 0.5    # give back > this fraction of peak realized -> demote
    demote_min_trades: int = 4           # don't judge a config until this many closes

    # Live-rules sleeve (optdesk.rules): fixed rules, live allocation. OFF
    # until rules pass the historical safety screen — list the ones that did in
    # AUTO_RULES (e.g. "R1,R3"). It has its OWN slots; research keeps its own.
    rules_enabled: tuple = ()            # rule ids, e.g. ("R1", "R3")
    rules_max_open: int = 4              # the sleeve's slots (separate from research's)
    rules_max_per_rule: int = 2
    rules_risk_frac: float = 0.08        # sleeve's total risk cap (fraction of equity)
    rules_bench_min_trades: int = 6      # judge a rule only after this many closes
    rules_bench_avg_r: float = -0.25     # bench below this (shrunk) average R
    rules_fetch_per_cycle: int = 6       # live chains a cycle may pull for candidates


def _env_config() -> AutoConfig:
    """Default AutoConfig with .env overrides for the knobs people actually
    tune, so cadence/limits changes don't require a code edit + rebuild."""
    import os
    cfg = AutoConfig()

    def _num(name: str, current, cast):
        raw = os.getenv(name)
        if raw:
            try:
                return cast(raw)
            except ValueError:
                pass
        return current

    def _flag(name: str, current: bool) -> bool:
        raw = os.getenv(name)
        if raw is None or raw == "":
            return current
        return raw.strip().lower() not in {"0", "false", "off", "no", "n"}

    # AUTO_RESEARCH=0 hard-parks research: the batch never runs regardless of
    # interval or last-run clock, so it can't re-arm itself after a restart.
    cfg.research_enabled = _flag("AUTO_RESEARCH", cfg.research_enabled)
    cfg.research_interval_hr = _num("AUTO_RESEARCH_HR", cfg.research_interval_hr, float)
    cfg.long_stop_frac = _num("AUTO_LONG_STOP_FRAC", cfg.long_stop_frac, float)
    cfg.demote_after_losses = _num("AUTO_DEMOTE_LOSSES", cfg.demote_after_losses, int)
    cfg.demote_drawdown_frac = _num("AUTO_DEMOTE_DD_FRAC", cfg.demote_drawdown_frac, float)
    cfg.trade_interval_min = _num("AUTO_TRADE_MIN", cfg.trade_interval_min, int)
    cfg.daily_loss_limit_frac = _num("AUTO_DAY_LOSS_FRAC", cfg.daily_loss_limit_frac, float)
    cfg.min_holdout_score = _num("AUTO_MIN_HOLDOUT", cfg.min_holdout_score, float)
    cfg.max_open_positions = _num("AUTO_MAX_OPEN", cfg.max_open_positions, int)
    cfg.max_open_per_strategy = _num("AUTO_MAX_PER_STRATEGY", cfg.max_open_per_strategy, int)
    cfg.require_positive_oos_return = _flag("AUTO_REQUIRE_OOS_RETURN",
                                            cfg.require_positive_oos_return)
    cfg.retest_days = _num("AUTO_RETEST_DAYS", cfg.retest_days, float)
    raw_rules = os.getenv("AUTO_RULES")
    if raw_rules is not None:
        cfg.rules_enabled = tuple(r.strip().upper() for r in raw_rules.split(",") if r.strip())
    cfg.rules_max_open = _num("AUTO_RULES_MAX_OPEN", cfg.rules_max_open, int)
    return cfg


# --------------------------------------------------------------------------- #
# AutoPilot
# --------------------------------------------------------------------------- #
class AutoPilot:
    """One instance per process; drive it with ``tick(now)`` (the scheduler
    thread does this every ~30s) or call the phases directly in tests."""

    def __init__(
        self,
        store: Optional[ChainStore] = None,
        settings=SETTINGS,
        config: Optional[AutoConfig] = None,
        state_path: Optional[Path] = None,
        broker_factory: Optional[Callable] = None,
        av_factory: Optional[Callable] = None,
        learn_fn: Optional[Callable] = None,
        live_chain_fn: Optional[Callable] = None,
        now_fn: Callable[[], datetime] = datetime.utcnow,
        rules_watch_fn: Optional[Callable] = None,
        rules_confirm_fn: Optional[Callable] = None,
    ) -> None:
        self.settings = settings
        self.cfg = config or _env_config()
        self.now_fn = now_fn
        # _lock guards STATE mutations only and is never held across a long
        # operation (a research batch runs for minutes) — the kill switch must
        # respond instantly. _tick_gate serializes tick bodies instead (the
        # heartbeat thread and an enable-kicked thread must not overlap).
        self._lock = threading.RLock()
        # trading and research run on SEPARATE heartbeats/threads so a long
        # research batch never starves the trade cycle (the reason trades were
        # delayed under continuous research). Each gate makes its own loop
        # non-reentrant; the short state lock keeps them consistent.
        self._tick_gate = threading.Lock()      # guards the trade cycle
        self._research_gate = threading.Lock()  # guards research batches
        self._store = store
        self._state_path = Path(state_path or STATE_DIR / "autopilot.json")
        self._broker_factory = broker_factory or self._default_broker_factory
        self._av_factory = av_factory or self._default_av_factory
        self._learn_fn = learn_fn  # (strategy, tickers, start, end) -> result dict
        self._live_chain_fn = live_chain_fn  # (ticker) -> list[OptionQuote]
        self._market_was_open = True  # for the "market closed" transition log
        self._state = self._load()
        # earnings calendar cache: (fetch_date, {SYMBOL: [iso dates]} | None)
        self._earnings_cache: tuple[Optional[date], Optional[dict]] = (None, None)
        # live research telemetry — ephemeral (never persisted), read by the
        # UI's engine view. Guarded by _lock; writes are all short.
        self._research_live: dict = {"active": False}
        self._research_last: Optional[dict] = None
        # live-rules sleeve: today's watchlist (from the last close's measures),
        # recent live re-checks, and test seams (None = the real computations)
        self._rules_watch: dict = {}
        self._rules_tried: dict[tuple[str, str], datetime] = {}
        self._rules_ivh = None
        self._rules_watch_fn = rules_watch_fn      # (now, rules) -> [(ticker, rule_key, dir)]
        self._rules_confirm_fn = rules_confirm_fn  # (rule, ticker, chain, now, dir) -> bool

    # ------------------------------------------------------------------ #
    # Lazy default dependencies (kept out of __init__ so tests never touch them)
    # ------------------------------------------------------------------ #
    def _default_broker_factory(self):
        from ..paper.broker import PaperBroker
        return PaperBroker(starting_cash=self.settings.starting_capital)

    def _default_av_factory(self):
        from ..live.alpha_vantage import AlphaVantage
        return AlphaVantage()

    @property
    def store(self) -> ChainStore:
        if self._store is None:
            self._store = ChainStore()
        return self._store

    def reset_trading_state(self) -> None:
        """Clear per-position trading state for a fresh forward test: managed
        positions, day anchor, cooldowns, and any tripped breaker. KEEPS the
        promoted configs and research progress — the strategies were validated
        on holdout data and remain valid; only the (phantom) trade history is
        wiped."""
        with self._lock:
            self._state["managed"] = {}
            self._state["day_anchor"] = None
            self._state["last_opened"] = {}
            self._state["breaker"] = {"tripped": False, "reason": None, "at": None}
            self._market_was_open = True
            self._log("enable", "account reset — book cleared, promoted kept")
            self._save()

    def _fetch_live_chain(self, ticker: str) -> list:
        """A LIVE option chain for opening — the same source marks use, so an
        opened position never shows a stale-vs-live vintage gap. Returns [] on
        any failure; callers must treat [] as 'do not open'."""
        if self._live_chain_fn is not None:
            try:
                return list(self._live_chain_fn(ticker) or [])
            except Exception:  # noqa: BLE001
                return []
        try:
            from ..live.alpha_vantage import live_chain
            return list(live_chain(self._av_factory(), ticker) or [])
        except Exception:  # noqa: BLE001 - a bad fetch must never crash a cycle
            return []

    def _learn(self, strategy: str, tickers: list[str], start: date, end: date,
               on_iter: Optional[Callable] = None) -> dict:
        if self._learn_fn is not None:
            # injected stubs (tests) keep the plain 4-arg signature
            return self._learn_fn(strategy, tickers, start, end)
        from ..learn.loop import LearningLoop
        return LearningLoop(self.store, self.settings).run(
            strategy, tickers, start, end,
            n_iter=self.cfg.learn_iters, objective="sortino", seed=11,
            on_iter=on_iter,
        )

    def _on_research_iter(self, it) -> None:
        """LearningLoop callback: append one iteration to live telemetry."""
        metrics = getattr(it, "metrics", None) or {}
        rec = {
            "iteration": getattr(it, "iteration", None),
            "oos_score": getattr(it, "oos_score", None),
            "is_score": getattr(it, "is_score", None),
            "accepted": bool(getattr(it, "accepted", False)),
            "n_trades": metrics.get("n_trades"),
            "at": self.now_fn().isoformat(),
        }
        with self._lock:
            if self._research_live.get("active"):
                self._research_live.setdefault("iterations", []).append(rec)

    def research_status(self) -> dict:
        """Snapshot of what the research engine is doing right now — the
        UI's window into the number-crunching. Cheap; lock held briefly."""
        import math

        from ..strategies.library import STRATEGIES

        try:
            n_universe = len(self.store.tickers())
        except Exception:  # noqa: BLE001 - telemetry must never raise
            n_universe = 0
        per = max(1, self.cfg.research_batch_tickers)
        sweep_total = (len(STRATEGIES) * math.ceil(n_universe / per)
                       if n_universe else 0)
        now = self.now_fn()
        with self._lock:
            cur = dict(self._research_live)
            cur["iterations"] = [dict(r) for r in cur.get("iterations", [])]
            last = dict(self._research_last) if self._research_last else None
            cursor = int(self._state["research_cursor"])
            enabled = bool(self._state["enabled"])
        if cur.get("active") and cur.get("started_at"):
            try:
                started = datetime.fromisoformat(cur["started_at"])
                cur["elapsed_s"] = round((now - started).total_seconds(), 1)
            except ValueError:
                cur["elapsed_s"] = None
        cur["trades_simulated"] = int(
            sum(r.get("n_trades") or 0 for r in cur["iterations"]))
        return {
            "enabled": enabled,
            "research_enabled": bool(self.cfg.research_enabled),
            "current": cur,
            "last": last,
            "batches_done": cursor,
            "sweep_total": sweep_total,
            "sweep_done": (cursor % sweep_total) if sweep_total else 0,
            "sweep_number": (cursor // sweep_total + 1) if sweep_total else 0,
        }

    # ------------------------------------------------------------------ #
    # State
    # ------------------------------------------------------------------ #
    def _fresh_state(self) -> dict:
        return {
            "enabled": False,
            "activated_at": None,
            "last_trade_cycle": None,
            "last_research": None,
            "research_cursor": 0,
            "promoted": [],       # [{id,strategy,tickers,params,holdout_score,...}]
            "managed": {},        # pos_key -> management record
            "last_opened": {},    # ticker -> iso ts (cooldown)
            "day_anchor": None,   # {"date": iso, "equity": float}
            "breaker": {"tripped": False, "reason": None, "at": None},
            "activity": [],
            "rules": {},          # rule key -> live record {closed, sum_r, pnl, peak_pnl, active}
            "rules_opens": 0,     # turn-taking counter for equal-priority rules
        }

    def _load(self) -> dict:
        try:
            if self._state_path.exists():
                data = json.loads(self._state_path.read_text())
                base = self._fresh_state()
                base.update({k: v for k, v in data.items() if k in base})
                return base
        except (json.JSONDecodeError, OSError):
            pass
        return self._fresh_state()

    def _save(self) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._state, indent=1, default=str))
        tmp.replace(self._state_path)

    def _log(self, kind: str, detail: str) -> None:
        ts = self.now_fn().isoformat()
        self._state["activity"].append({"ts": ts, "kind": kind, "detail": detail})
        self._state["activity"] = self._state["activity"][-ACTIVITY_CAP:]
        try:  # in-memory feed rolls at ACTIVITY_CAP; the ledger keeps it all
            from ..journal import get_ledger
            get_ledger(self._state_path.parent / "ledger.db").record_event(
                ts, kind, detail)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ #
    # Kill switch
    # ------------------------------------------------------------------ #
    def enable(self) -> dict:
        with self._lock:
            self._state["enabled"] = True
            self._state["activated_at"] = self.now_fn().isoformat()
            self._state["breaker"] = {"tripped": False, "reason": None, "at": None}
            self._state["day_anchor"] = None  # re-anchor on next cycle
            self._log("enable", "autopilot ENGAGED (kill switch armed)")
            self._save()
            return self.status()

    def disable(self, reason: str = "kill switch") -> dict:
        with self._lock:
            self._state["enabled"] = False
            self._log("disable", f"autopilot DISENGAGED — {reason}")
            self._save()
            return self.status()

    def status(self) -> dict:
        with self._lock:
            s = self._state
            return {
                "enabled": s["enabled"],
                "activated_at": s["activated_at"],
                "last_trade_cycle": s["last_trade_cycle"],
                "last_research": s["last_research"],
                "breaker": dict(s["breaker"]),
                "promoted": [dict(p) for p in s["promoted"]],
                "managed_positions": len(s["managed"]),
                "config": asdict(self.cfg),
                "rules": self.rules_status(),
            }

    def activity(self, limit: int = 50) -> list[dict]:
        with self._lock:
            return list(reversed(self._state["activity"][-limit:]))

    # ------------------------------------------------------------------ #
    # Scheduler entry point
    # ------------------------------------------------------------------ #
    def tick(self, now: Optional[datetime] = None) -> None:
        """Trade-cycle heartbeat — mark, protect, manage exits, open. Fast
        (seconds). Runs on its own thread so it fires every ``trade_interval``
        regardless of what research is doing. Never raises; the state lock is
        only taken for short reads/writes, so the kill switch never waits.
        """
        if not self._tick_gate.acquire(blocking=False):
            return
        try:
            now = now or self.now_fn()
            with self._lock:
                if not self._state["enabled"] or self._state["breaker"]["tripped"]:
                    return
                trade_due = self._due(
                    self._state["last_trade_cycle"],
                    timedelta(minutes=self.cfg.trade_interval_min), now)
            if trade_due:
                self.run_trade_cycle(now)
        except Exception as exc:  # noqa: BLE001 - the loop must survive
            with self._lock:
                self._log("error", f"{type(exc).__name__}: {exc}")
                self._save()
            traceback.print_exc()
        finally:
            self._tick_gate.release()

    def research_tick(self, now: Optional[datetime] = None) -> None:
        """Research heartbeat — run one batch if due. Long-running (minutes to
        tens of minutes), so it runs on a SEPARATE thread from ``tick`` and
        can't block trading. Non-reentrant via its own gate; never raises."""
        if not self.cfg.research_enabled:
            return  # hard-parked via AUTO_RESEARCH=0 — never runs a batch
        if not self._research_gate.acquire(blocking=False):
            return
        try:
            now = now or self.now_fn()
            with self._lock:
                if not self._state["enabled"] or self._state["breaker"]["tripped"]:
                    return
                research_due = self._due(
                    self._state["last_research"],
                    timedelta(hours=self.cfg.research_interval_hr), now)
            if research_due:
                self.run_research_batch(now)
        except Exception as exc:  # noqa: BLE001 - the loop must survive
            with self._lock:
                self._log("error", f"research: {type(exc).__name__}: {exc}")
                self._save()
            traceback.print_exc()
        finally:
            self._research_gate.release()

    @staticmethod
    def _due(last_iso: Optional[str], interval: timedelta, now: datetime) -> bool:
        if last_iso is None:
            return True
        try:
            return now - datetime.fromisoformat(last_iso) >= interval
        except ValueError:
            return True

    # ------------------------------------------------------------------ #
    # Phase 1: research -> promotion
    # ------------------------------------------------------------------ #
    def run_research_batch(self, now: Optional[datetime] = None) -> Optional[dict]:
        """Run the learning loop on the next (strategy, ticker-batch) in the
        rotation; promote the config if its HOLDOUT clears the bar."""
        from ..strategies.library import STRATEGIES

        now = now or self.now_fn()
        universe = self.store.tickers()
        with self._lock:
            if not universe:
                self._state["last_research"] = now.isoformat()
                self._log("research", "no data in store; skipped")
                self._save()
                return None

            retest = self._retest_due(now, STRATEGIES)
            if retest is not None:
                # weekly re-validation of a promoted config on its own tickers.
                # Stamped up front so a failure can never re-queue it in a loop;
                # the sweep cursor doesn't move, so sweep progress stays exact.
                strategy, batch = retest["strategy"], list(retest["tickers"])
                retest_id: Optional[str] = retest["id"]
                retest["last_retest"] = now.isoformat()
            else:
                strategies = sorted(STRATEGIES)
                cursor = int(self._state["research_cursor"])
                strategy = strategies[cursor % len(strategies)]
                n = max(1, self.cfg.research_batch_tickers)
                t0 = (cursor // len(strategies)) * n % max(1, len(universe))
                batch = (universe + universe)[t0:t0 + n][: len(universe)]
                self._state["research_cursor"] = cursor + 1
                retest_id = None
            self._state["last_research"] = now.isoformat()

            # history window: last lookback_days ending at the latest date
            all_dates = sorted({d for tk in batch
                                for d in self.store.trading_dates(tk)})
            if len(all_dates) < 40:
                self._log("research", f"{strategy} on {batch}: not enough history")
                self._save()
                return None
            end = all_dates[-1]
            start = max(all_dates[0], end - timedelta(days=self.cfg.lookback_days))
            self._log("research", f"{'re-testing' if retest_id else 'learning'} "
                                  f"{strategy} on {','.join(batch)} ({start} -> {end})")
            started = self.now_fn()
            # arm live telemetry for the engine view
            self._research_live = {
                "active": True,
                "strategy": strategy,
                "tickers": batch,
                "start": start.isoformat(),
                "end": end.isoformat(),
                "started_at": started.isoformat(),
                "n_iter": int(self.cfg.learn_iters),
                "iterations": [],
            }
            self._save()

        # the long part runs WITHOUT the state lock: kill switch stays live
        result: Optional[dict] = None
        try:
            result = self._learn(strategy, batch, start, end,
                                 on_iter=self._on_research_iter)
        finally:
            finished = self.now_fn()
            with self._lock:
                iters = list(self._research_live.get("iterations") or [])
                self._research_last = {
                    "strategy": strategy,
                    "tickers": batch,
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "holdout_score": ((result or {}).get("holdout")
                                      or {}).get("score"),
                    "trials": (result or {}).get("trials"),
                    "iterations": len(iters),
                    "trades_simulated": int(
                        sum(r.get("n_trades") or 0 for r in iters)),
                    "duration_s": round(
                        (finished - started).total_seconds(), 1),
                    "finished_at": finished.isoformat(),
                    "verdict": None,
                }
                self._research_live = {"active": False}

        holdout = (result or {}).get("holdout") or {}
        score = holdout.get("score")
        summary = holdout.get("summary") or {}
        h_return = summary.get("total_return")
        h_trades = summary.get("n_trades")
        h_dd = summary.get("max_drawdown")

        reasons: list[str] = []
        if score is None or score < self.cfg.min_holdout_score:
            reasons.append(f"score={score}")
        if self.cfg.require_positive_holdout_return and not (
                h_return is not None and h_return > 0):
            reasons.append(f"return={h_return}")
        if h_trades is not None and h_trades < self.cfg.min_holdout_trades:
            reasons.append(f"trades={h_trades}<{self.cfg.min_holdout_trades}")
        if h_dd is not None and abs(h_dd) > self.cfg.max_holdout_drawdown:
            reasons.append(f"maxdd={h_dd}")
        best = (result or {}).get("best")
        if self.cfg.require_positive_oos_return and isinstance(best, dict):
            oos_ret = best.get("total_return")
            if not (isinstance(oos_ret, (int, float)) and oos_ret > 0):
                reasons.append("oos_return=" + (f"{oos_ret:.4f}"
                               if isinstance(oos_ret, (int, float)) else "None"))
        if reasons:
            why = ", ".join(reasons)
            with self._lock:
                if self._research_last:
                    self._research_last["verdict"] = (
                        ("re-test failed: " if retest_id else "rejected: ") + why)
                if retest_id:
                    self._log("research", f"{strategy}: re-test FAILED ({why})")
                    self._bench(retest_id, f"failed its weekly re-test on fresh data ({why})")
                else:
                    self._log("research", f"{strategy}: NOT promoted ({why})")
                self._save()
            return None

        if retest_id:  # still clears the bar on fresh data: refresh it in place
            h_ret = round(float(h_return), 4) if h_return is not None else None
            with self._lock:
                cfgp = next((p for p in self._state["promoted"]
                             if p["id"] == retest_id), None)
                if cfgp is not None:
                    cfgp["params"] = (result or {}).get("best_params") or cfgp.get("params") or {}
                    cfgp["holdout_score"] = round(float(score), 4)
                    cfgp["holdout_return"] = h_ret
                    cfgp["last_retest"] = now.isoformat()
                    try:
                        from ..journal import get_ledger
                        get_ledger(self._state_path.parent / "ledger.db").record_promotion(
                            ts=now.isoformat(), action="revalidated", config=cfgp)
                    except Exception:  # noqa: BLE001
                        pass
                if self._research_last:
                    self._research_last["verdict"] = "re-test passed"
                self._log("research", f"{strategy} on {','.join(batch)}: re-test passed "
                                      f"(holdout={round(float(score), 4)} ret={h_ret})")
                self._save()
            return cfgp

        entry = {
            "id": f"{strategy}@{now.strftime('%Y%m%d%H%M%S')}",
            "strategy": strategy,
            "tickers": batch,
            "params": result.get("best_params") or {},
            "holdout_score": round(float(score), 4),
            "holdout_return": round(float(h_return), 4) if h_return is not None else None,
            "promoted_at": now.isoformat(),
            "realized_pnl": 0.0,
            "closed_trades": 0,
            "consecutive_losses": 0,
            "active": True,
        }
        with self._lock:
            promoted = [p for p in self._state["promoted"]
                        if not (p["strategy"] == strategy
                                and set(p["tickers"]) == set(batch))]
            promoted.append(entry)
            # active configs first, so benched/demoted ones are what the cap
            # drops — never a fresh promotion squeezed out by a benched one
            promoted.sort(key=lambda p: (bool(p.get("active", True)), p["holdout_score"]),
                          reverse=True)
            self._state["promoted"] = promoted[: self.cfg.max_promoted]
            if self._research_last:
                self._research_last["verdict"] = "promoted"
            self._log("promote", f"{strategy} holdout={entry['holdout_score']} "
                                 f"ret={entry['holdout_return']} on {','.join(batch)}")
            try:
                from ..journal import get_ledger
                get_ledger(self._state_path.parent / "ledger.db").record_promotion(
                    ts=now.isoformat(), action="promoted", config=entry)
            except Exception:  # noqa: BLE001
                pass
            self._save()
        return entry

    # ------------------------------------------------------------------ #
    # Phase 2: trade cycle — mark, protect, manage exits, open
    # ------------------------------------------------------------------ #
    def run_trade_cycle(self, now: Optional[datetime] = None) -> None:
        now = now or self.now_fn()

        # No paper trading outside regular market hours: quotes are stale,
        # fills would be fiction, and ledger rows would carry weekend/night
        # timestamps. Research is unaffected (offline compute). Log only on
        # the open->closed transition so the feed isn't spammed all night.
        from ..live.market_hours import market_open
        if not market_open(now):
            with self._lock:
                if getattr(self, "_market_was_open", True):
                    self._market_was_open = False
                    self._log("research", "market closed — paper trading "
                                          "paused (research continues)")
                    self._save()
                self._state["last_trade_cycle"] = now.isoformat()
            return
        self._market_was_open = True

        broker = self._broker_factory()

        # 1) mark the book (live when AV resolves, EOD otherwise) — network
        #    I/O stays OUTSIDE the state lock so the kill switch never waits.
        try:
            mark = broker.mark_live(self._av_factory(), self.store)
            live = bool(mark.get("live"))
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._log("error", f"mark failed: {exc}")
            live = False
        try:
            broker.snapshot(live=live)
        except Exception:  # noqa: BLE001
            pass

        equity = broker.equity()
        total = float(equity.get("total", 0.0))

        with self._lock:
            if not self._state["enabled"]:  # killed while marking
                return
            self._trade_cycle_locked(broker, now, total)

    def _trade_cycle_locked(self, broker, now: datetime, total: float) -> None:
        """Breaker check, exits, and opens — fast, under the state lock."""

        # 2) circuit breaker on the day's anchor
        today = now.date().isoformat()
        anchor = self._state.get("day_anchor")
        if not anchor or anchor.get("date") != today:
            anchor = {"date": today, "equity": total}
            self._state["day_anchor"] = anchor
        limit = float(anchor["equity"]) * (1.0 - self.cfg.daily_loss_limit_frac)
        if total < limit and float(anchor["equity"]) > 0:
            self._state["breaker"] = {
                "tripped": True,
                "reason": (f"day loss limit: equity {total:,.0f} < "
                           f"{limit:,.0f} ({self.cfg.daily_loss_limit_frac:.0%} "
                           f"below day anchor {float(anchor['equity']):,.0f})"),
                "at": now.isoformat(),
            }
            self._state["enabled"] = False
            self._log("breaker", self._state["breaker"]["reason"])
            self._state["last_trade_cycle"] = now.isoformat()
            self._save()
            return

        # 3) manage exits on autopilot-owned positions
        positions = broker.positions()
        for idx, pos in enumerate(positions):
            if pos.status != "OPEN":
                continue
            key = self._pos_key(pos)
            m = self._state["managed"].get(key)
            if not m:
                continue  # user-opened; never touch
            reason = self._exit_reason(pos, m, now)
            if reason is None:
                continue
            try:
                closed = broker.close(idx, reason=reason)
            except TypeError:  # broker without reason support (fakes)
                closed = broker.close(idx)
            except Exception as exc:  # noqa: BLE001
                self._log("error", f"close {pos.ticker} failed: {exc}")
                continue
            self._log("close", f"{pos.ticker} {pos.spec_name} -> {reason} "
                               f"pnl={closed.upnl:+.2f}")
            self._settle_config(m.get("config_id"), closed.upnl)
            if m.get("rule"):
                self._settle_rule(m, closed.upnl)
            self._state["managed"].pop(key, None)

        # 4) open new positions from promoted configs
        self._open_from_promoted(broker, now, total)

        # 5) the live-rules sleeve (its own slots; no-op unless AUTO_RULES set)
        self._open_from_rules(broker, now, total)

        self._state["last_trade_cycle"] = now.isoformat()
        self._save()

    # ------------------------------------------------------------------ #
    def _open_from_promoted(self, broker, now: datetime, equity_total: float) -> None:
        from ..strategies.library import STRATEGIES

        open_positions = [p for p in broker.positions() if p.status == "OPEN"]
        # research's own book: everything but the rules sleeve's positions (they
        # have their own slots). User-opened positions still count here.
        research_open = [p for p in open_positions if not self._is_rule_pos(p)]
        slots = self.cfg.max_open_positions - len(research_open)
        opens_left = min(self.cfg.max_opens_per_cycle, max(0, slots))
        if opens_left <= 0:
            return

        gate = self._build_gate()
        # the budget sees the WHOLE book (total/ticker/sector risk caps), so its
        # concurrency ceiling covers both sleeves' slots
        rc = RiskConfig(max_concurrent=self.cfg.max_open_positions + self._rules_slots())
        sizer = PositionSizer(rc)
        budget = RiskBudget(rc, self._sector_map())
        held = {p.ticker.upper() for p in open_positions}
        shims = [_RiskShim(p, self._state["managed"].get(self._pos_key(p)))
                 for p in open_positions]
        # concentration cap: open positions per strategy, across all of that
        # strategy's configs (two long-put configs are still one bearish bet)
        cap = int(self.cfg.max_open_per_strategy or 0)
        per_strategy = Counter(p.spec_name for p in research_open)

        for config in [p for p in self._state["promoted"] if p.get("active")]:
            if opens_left <= 0:
                break
            builder = STRATEGIES.get(config["strategy"])
            if builder is None:
                continue
            for tk in config["tickers"]:
                if opens_left <= 0:
                    break
                if cap > 0 and per_strategy[config["strategy"]] >= cap:
                    break
                tku = tk.upper()
                if tku in held or self._on_cooldown(tku, now):
                    continue
                try:
                    # LIVE chain — same price source the book marks against.
                    # Empty => we could not price it live => DO NOT open. This
                    # is the fix for the open-stale/mark-live phantom P&L.
                    chain = self._fetch_live_chain(tku)
                    if not chain:
                        continue
                    underlying = next((q.underlying for q in chain if q.underlying > 0), 0.0)
                    if underlying <= 0:
                        continue
                    # Slow equity-trend / vol-regime gates read the historical
                    # store; a few days' staleness is immaterial for these
                    # coarse filters. VRP's IV comes from the LIVE chain.
                    dates = self.store.trading_dates(tku)
                    ind_asof = dates[-1] if dates else chain[0].asof
                    if gate is not None and not gate.allow(tku, ind_asof, config["strategy"]):
                        continue
                    if not self._vrp_ok(chain, tku, ind_asof, config["strategy"]):
                        continue
                    spec = builder(chain, underlying, dict(config.get("params") or {}))
                    if spec is None:
                        continue
                    spec.meta["config_id"] = config["id"]  # ledger attribution
                    min_expiry = min(leg.expiry for leg in spec.legs)
                    if not self._earnings_ok(tku, min_expiry,
                                             config["strategy"], now):
                        self._log("skip", f"{tku} {config['strategy']}: earnings "
                                          f"report inside holding window")
                        continue
                    unit_risk = unit_risk_for(spec, equity_total, rc)
                    desired = sizer.desired_contracts(spec, equity_total, unit_risk)
                    qty = budget.fit(spec, desired, unit_risk, equity_total, shims)
                    if qty < 1:
                        continue
                    pos = broker.open(spec, chain, qty=qty)
                except Exception as exc:  # noqa: BLE001
                    self._log("error", f"open {tku} {config['strategy']} failed: {exc}")
                    continue

                m = self._management_record(spec, qty, unit_risk, config["id"])
                self._state["managed"][self._pos_key(pos)] = m
                self._state["last_opened"][tku] = now.isoformat()
                held.add(tku)
                shims.append(_RiskShim(pos, m))
                per_strategy[config["strategy"]] += 1
                opens_left -= 1
                self._log("open", f"{tku} {spec.name} x{qty} "
                                  f"(risk ${unit_risk * qty:,.0f}, "
                                  f"config {config['strategy']} "
                                  f"holdout={config['holdout_score']})")

    # ------------------------------------------------------------------ #
    # Live-rules sleeve (optdesk.rules)
    # ------------------------------------------------------------------ #
    def _rules_slots(self) -> int:
        return int(self.cfg.rules_max_open) if self.cfg.rules_enabled else 0

    def _is_rule_pos(self, pos) -> bool:
        return bool((self._state["managed"].get(self._pos_key(pos)) or {}).get("rule"))

    def _enabled_rules(self) -> list:
        from ..rules.rules import RULES
        return [RULES[i] for i in self.cfg.rules_enabled if i in RULES]

    @staticmethod
    def _fresh_rule_stats() -> dict:
        return {"closed": 0, "sum_r": 0.0, "pnl": 0.0, "peak_pnl": 0.0,
                "active": True, "benched_reason": None}

    def _rule_priority(self, key: str) -> float:
        """Live average R shrunk toward 0 while the sample is small (k = 6); 0
        until the rule has enough closes to judge — so new rules take turns."""
        st = self._state.setdefault("rules", {}).get(key)
        if not st or st["closed"] < self.cfg.rules_bench_min_trades:
            return 0.0
        n = st["closed"]
        return (st["sum_r"] / n) * n / (n + 6)

    def _rule_watchlist(self, now: datetime, rules: list) -> list:
        """Today's candidates [(ticker, rule_key, direction)] from the LAST
        CLOSE's measures — the same inputs the safety screen tested. Computed
        once a day from stored data (no API calls)."""
        today = now.date().isoformat()
        keys = [r.key for r in rules]
        w = self._rules_watch
        if w.get("date") == today and w.get("rules") == keys:
            return w["candidates"]
        stale = None
        if self._rules_watch_fn is not None:
            cands = list(self._rules_watch_fn(now, rules))
        else:
            cands, stale = self._compute_rule_watchlist(now, rules)
        self._rules_watch = {"date": today, "rules": keys, "candidates": cands}
        self._rules_tried.clear()
        if stale:
            self._log("rules", f"no rule trades today: market data is stale (last "
                               f"session {stale}) — check the nightly refresh")
        else:
            names = ", ".join(f"{tk} {k.split('@')[0]}" for tk, k, _ in cands[:8])
            self._log("rules", f"watchlist {today}: {len(cands)} candidate(s)"
                               + (f": {names}{' ...' if len(cands) > 8 else ''}"
                                  if cands else ""))
        return cands

    def _compute_rule_watchlist(self, now: datetime, rules: list) -> tuple[list, Optional[str]]:
        from ..data.loader import EquityStore
        from ..rules.features import eod_features
        from ..rules.ivhist import IvHistory
        self._rules_ivh = IvHistory()
        eq = EquityStore()
        cands: list = []
        latest: Optional[date] = None
        for tk in self.store.tickers():
            todo = [r for r in rules if r.applies_to(tk)]
            if not todo:
                continue
            f = eod_features(tk, self._rules_ivh, eq)
            if f is None:
                continue
            latest = f.day if latest is None else max(latest, f.day)
            if (now.date() - f.day).days > 5:
                continue                         # never trade on stale measures
            for r in todo:
                d = r.direction(f)
                if d is not None:
                    cands.append((tk, r.key, d))
        stale = (latest.isoformat()
                 if latest is not None and (now.date() - latest).days > 5 else None)
        return cands, stale

    def _rule_confirms(self, rule, ticker: str, chain: list, now: datetime,
                       direction: int) -> bool:
        """Real-time data has the last word: the condition must still hold with
        the LIVE chain's IV30 (ranked against the history before today)."""
        if self._rules_confirm_fn is not None:
            return bool(self._rules_confirm_fn(rule, ticker, chain, now, direction))
        from ..data.loader import EquityStore
        from ..rules.features import live_features
        from ..rules.ivhist import IvHistory, iv30_from_quotes
        got = iv30_from_quotes(chain)
        if got is None:
            return False
        if self._rules_ivh is None:
            self._rules_ivh = IvHistory()
        f = live_features(ticker, now.date(), got[0], self._rules_ivh, EquityStore())
        return rule.direction(f) == direction

    def _rule_management_record(self, rule, spec: StrategySpec, qty: int,
                                unit_risk: float) -> dict:
        """Exits per the rule: credit — take 50% of the credit, stop at a loss of
        2x the credit; debit — take +100% of the premium, no stop (risk is the
        premium). Both close at the rule's DTE."""
        min_expiry = min(leg.expiry for leg in spec.legs)
        risk = unit_risk * qty
        if rule.credit:
            credit = max(0.0, float(spec.max_profit)) * qty
            target = rule.profit_target * credit
            stop = -(rule.stop_credit_mult or 1.0) * credit
        else:
            target = rule.profit_target * risk
            stop = -2.0 * risk                   # unreachable: a long option's loss is its premium
        return {
            "config_id": f"rule:{rule.key}", "rule": rule.key,
            "target_upnl": round(target, 2), "stop_upnl": round(stop, 2),
            "close_by": (min_expiry - timedelta(days=rule.close_dte)).isoformat(),
            "expiry": min_expiry.isoformat(),
            "unit_risk": round(unit_risk, 2), "contracts": qty, "risk": round(risk, 2),
        }

    def _settle_rule(self, m: dict, pnl: float) -> None:
        """Feed a close into its rule's live record; bench genuine losers."""
        key = m["rule"]
        risk = float(m.get("risk") or 0.0) or 1.0
        st = self._state.setdefault("rules", {}).setdefault(key, self._fresh_rule_stats())
        st["closed"] += 1
        st["sum_r"] = round(st["sum_r"] + pnl / risk, 4)
        st["pnl"] = round(st["pnl"] + pnl, 2)
        st["peak_pnl"] = round(max(st["peak_pnl"], st["pnl"]), 2)
        n = st["closed"]
        if not st["active"] or n < self.cfg.rules_bench_min_trades:
            return
        avg = st["sum_r"] / n
        reason = None
        if avg * n / (n + 6) < self.cfg.rules_bench_avg_r:
            reason = f"average R {avg:+.2f} over {n} closes"
        elif st["peak_pnl"] > 0 and st["peak_pnl"] - st["pnl"] > 0.5 * st["peak_pnl"]:
            reason = (f"gave back {st['peak_pnl'] - st['pnl']:,.0f} of its "
                      f"{st['peak_pnl']:,.0f} peak profit")
        if reason:
            st["active"] = False
            st["benched_reason"] = reason
            self._log("demote", f"rule {key} benched — {reason}")

    def _open_from_rules(self, broker, now: datetime, equity_total: float) -> None:
        rules = self._enabled_rules()
        if not rules:
            return
        stats = self._state.setdefault("rules", {})
        active = [r for r in rules
                  if stats.setdefault(r.key, self._fresh_rule_stats())["active"]]
        if not active:
            return
        open_positions = [p for p in broker.positions() if p.status == "OPEN"]
        mine = [(p, self._state["managed"][self._pos_key(p)])
                for p in open_positions if self._is_rule_pos(p)]
        opens_left = min(self.cfg.max_opens_per_cycle,
                         max(0, self.cfg.rules_max_open - len(mine)))
        cands = self._rule_watchlist(now, active)   # also logs the day's list
        if opens_left <= 0 or not cands:
            return
        per_rule = Counter(m["rule"] for _, m in mine)
        sleeve_risk = sum(float(m.get("risk") or 0.0) for _, m in mine)
        sleeve_cap = equity_total * self.cfg.rules_risk_frac
        held = {p.ticker.upper() for p in open_positions}
        shims = [_RiskShim(p, self._state["managed"].get(self._pos_key(p)))
                 for p in open_positions]
        sector = self._sector_map()
        by_key = {r.key: r for r in active}
        order = {r.key: i for i, r in enumerate(active)}
        turn = int(self._state.get("rules_opens", 0))
        prio = {k: self._rule_priority(k) for k in by_key}
        pool = [c for c in cands if c[1] in by_key]
        fetched = 0
        while pool and opens_left > 0 and fetched < self.cfg.rules_fetch_per_cycle:
            # best live performer first; equal priority -> rules take turns
            # (re-picked after every open, so one rule can't take every slot)
            best = min(pool, key=lambda c: (-prio[c[1]],
                                            (order[c[1]] - turn) % len(active)))
            pool.remove(best)
            tk, key, direction = best
            rule = by_key[key]
            tku = tk.upper()
            if per_rule[key] >= self.cfg.rules_max_per_rule:
                continue
            if tku in held or self._on_cooldown(tku, now):
                continue
            tried = self._rules_tried.get((tku, key))
            if tried is not None and now - tried < timedelta(minutes=60):
                continue                         # re-check a miss at most hourly
            self._rules_tried[(tku, key)] = now
            fetched += 1
            try:
                chain = self._fetch_live_chain(tku)
                if not chain or not self._rule_confirms(rule, tku, chain, now, direction):
                    continue
                spec = rule.build(chain, direction)
                if spec is None:
                    continue
                if not self._earnings_ok(tku, min(l.expiry for l in spec.legs),
                                         spec.name, now):
                    self._log("skip", f"{tku} rule {key}: earnings report inside "
                                      f"holding window")
                    continue
                spec.meta["config_id"] = f"rule:{key}"   # ledger attribution
                rc = RiskConfig(risk_per_trade=rule.risk_per_trade,
                                max_concurrent=self.cfg.max_open_positions
                                + self.cfg.rules_max_open)
                unit_risk = unit_risk_for(spec, equity_total, rc)
                if unit_risk <= 0:
                    continue
                desired = PositionSizer(rc).desired_contracts(spec, equity_total, unit_risk)
                room = math.floor(max(0.0, sleeve_cap - sleeve_risk) / unit_risk)
                qty = RiskBudget(rc, sector).fit(spec, min(desired, room), unit_risk,
                                                 equity_total, shims)
                if qty < 1:
                    continue
                pos = broker.open(spec, chain, qty=qty)
            except Exception as exc:  # noqa: BLE001
                self._log("error", f"rule {key} open {tku} failed: {exc}")
                continue
            m = self._rule_management_record(rule, spec, qty, unit_risk)
            self._state["managed"][self._pos_key(pos)] = m
            self._state["last_opened"][tku] = now.isoformat()
            turn += 1
            self._state["rules_opens"] = turn
            held.add(tku)
            shims.append(_RiskShim(pos, m))
            per_rule[key] += 1
            sleeve_risk += m["risk"]
            opens_left -= 1
            self._log("open", f"{tku} {spec.name} x{qty} (risk ${m['risk']:,.0f}, "
                              f"rule {key})")

    def rules_status(self) -> dict:
        from ..rules.rules import RULES
        with self._lock:
            return {
                "enabled": list(self.cfg.rules_enabled),
                "unknown": [i for i in self.cfg.rules_enabled if i not in RULES],
                "max_open": self.cfg.rules_max_open,
                "max_per_rule": self.cfg.rules_max_per_rule,
                "stats": {k: dict(v) for k, v in self._state.get("rules", {}).items()},
                "watch_date": self._rules_watch.get("date"),
                "watch_candidates": len(self._rules_watch.get("candidates") or []),
            }

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #
    @staticmethod
    def _pos_key(pos) -> str:
        opened = pos.opened.isoformat() if hasattr(pos.opened, "isoformat") else str(pos.opened)
        return f"{pos.ticker.upper()}|{opened}"

    def _management_record(self, spec: StrategySpec, qty: int, unit_risk: float,
                           config_id: str) -> dict:
        total_risk = unit_risk * qty
        mp = spec.max_profit
        max_profit_total = (mp * qty) if (mp is not None and math.isfinite(mp) and mp > 0) \
            else total_risk
        min_expiry = min(leg.expiry for leg in spec.legs)
        # Long/debit structures get a real stop at a fraction of premium; credit
        # / defined-risk structures keep the -stop_mult x risk rule.
        is_long_premium = spec.name not in self._SHORT_PREMIUM
        stop_frac = self.cfg.long_stop_frac if is_long_premium else self.cfg.stop_mult
        return {
            "config_id": config_id,
            "target_upnl": round(self.cfg.profit_target * max_profit_total, 2),
            "stop_upnl": round(-stop_frac * total_risk, 2),
            "close_by": (min_expiry - timedelta(days=self.cfg.close_dte)).isoformat(),
            "expiry": min_expiry.isoformat(),
            "unit_risk": round(unit_risk, 2),
            "contracts": qty,
        }

    def _exit_reason(self, pos, m: dict, now: datetime) -> Optional[str]:
        today = now.date()
        try:
            if today >= date.fromisoformat(m["expiry"]):
                return "expiry"
            if today >= date.fromisoformat(m["close_by"]):
                return "close_dte"
        except (KeyError, ValueError):
            pass
        if pos.upnl >= m.get("target_upnl", float("inf")):
            return "target"
        # Recompute the stop for long/debit positions so the real (fraction-of-
        # premium) stop applies to the WHOLE book — including positions opened
        # before this rule existed, whose stored stop_upnl still sits at -100%.
        stop = m.get("stop_upnl", float("-inf"))
        # (rule positions keep their rule's own exits — e.g. R3 has no stop)
        if pos.spec_name not in self._SHORT_PREMIUM and not m.get("rule"):
            ur, n = m.get("unit_risk"), m.get("contracts")
            if ur and n:
                stop = -self.cfg.long_stop_frac * float(ur) * int(n)
        if pos.upnl <= stop:
            return "stop"
        return None

    def _settle_config(self, config_id: Optional[str], pnl: float) -> None:
        """Feed a realized close back into its config; demote genuine losers.

        Demotion fires on P&L health, not a raw loss streak: a strategy that is
        net-negative, or that has given back more than ``demote_drawdown_frac``
        of its peak realized P&L, is benched. A long run of consecutive losses
        is only a backstop. This stops a positive-expectancy, high-win-rate
        strategy from being benched for normal variance (the reason long_call
        got retired after the stop-loss change booked a few losses in a row)."""
        for cfgp in self._state["promoted"]:
            if cfgp["id"] != config_id:
                continue
            cfgp["realized_pnl"] = round(cfgp.get("realized_pnl", 0.0) + pnl, 2)
            cfgp["closed_trades"] = cfgp.get("closed_trades", 0) + 1
            cfgp["peak_realized"] = round(
                max(cfgp.get("peak_realized", 0.0), cfgp["realized_pnl"]), 2)
            cfgp["consecutive_losses"] = (
                cfgp.get("consecutive_losses", 0) + 1 if pnl < 0 else 0)

            n = cfgp["closed_trades"]
            rz = cfgp["realized_pnl"]
            peak = cfgp["peak_realized"]
            reason = None
            if n >= self.cfg.demote_min_trades:
                if rz < 0:
                    reason = f"net loss {rz:+.0f} over {n} closes"
                elif peak > 0 and (peak - rz) >= self.cfg.demote_drawdown_frac * peak:
                    reason = (f"gave back {peak - rz:+.0f} of {peak:+.0f} peak "
                              f"(> {self.cfg.demote_drawdown_frac:.0%} drawdown)")
            if reason is None and cfgp["consecutive_losses"] >= self.cfg.demote_after_losses:
                reason = f"{cfgp['consecutive_losses']} consecutive losing closes"

            if reason and cfgp.get("active", True):
                cfgp["active"] = False
                try:
                    from ..journal import get_ledger
                    get_ledger(self._state_path.parent / "ledger.db").record_promotion(
                        ts=self.now_fn().isoformat(), action="demoted", config=cfgp)
                except Exception:  # noqa: BLE001
                    pass
                self._log("demote", f"{cfgp['strategy']} demoted — {reason} "
                                    f"(realized {rz:+.2f})")
            return

    def _retest_due(self, now: datetime, strategies) -> Optional[dict]:
        """The active promoted config most overdue for its re-test (every
        ``retest_days``, counted from promotion or its last re-test), or None.
        Caller holds the lock."""
        days = float(self.cfg.retest_days or 0)
        if days <= 0:
            return None
        due = [p for p in self._state["promoted"]
               if p.get("active", True) and p.get("strategy") in strategies
               and self._due(p.get("last_retest") or p.get("promoted_at"),
                             timedelta(days=days), now)]
        if not due:
            return None
        return min(due, key=lambda p: str(p.get("last_retest") or p.get("promoted_at") or ""))

    def _bench(self, config_id: str, why: str) -> None:
        """Deactivate one promoted config: it opens nothing new, while positions
        it already holds keep being managed to their normal exits. Caller holds
        the lock."""
        for cfgp in self._state["promoted"]:
            if cfgp["id"] != config_id or not cfgp.get("active", True):
                continue
            cfgp["active"] = False
            try:
                from ..journal import get_ledger
                get_ledger(self._state_path.parent / "ledger.db").record_promotion(
                    ts=self.now_fn().isoformat(), action="demoted", config=cfgp)
            except Exception:  # noqa: BLE001
                pass
            self._log("demote", f"{cfgp['strategy']} on {','.join(cfgp['tickers'])} "
                                f"benched — {why}")
            return

    def reactivate_configs(self, strategy: Optional[str] = None) -> dict:
        """Re-promote demoted configs (optionally only one strategy) for a fresh
        evaluation window under the current demotion rules: sets ``active``,
        clears the loss streak, and re-bases the drawdown high-water mark to the
        config's current realized P&L (so it's judged from here forward)."""
        reactivated: list[str] = []
        with self._lock:
            for cfgp in self._state["promoted"]:
                if cfgp.get("active", True):
                    continue
                if strategy and cfgp.get("strategy") != strategy:
                    continue
                cfgp["active"] = True
                cfgp["consecutive_losses"] = 0
                cfgp["peak_realized"] = cfgp.get("realized_pnl", 0.0)
                reactivated.append(cfgp.get("strategy"))
                try:
                    from ..journal import get_ledger
                    get_ledger(self._state_path.parent / "ledger.db").record_promotion(
                        ts=self.now_fn().isoformat(), action="promoted", config=cfgp)
                except Exception:  # noqa: BLE001
                    pass
                self._log("promote", f"{cfgp['strategy']} re-promoted (manual)")
            self._save()
        return {"reactivated": len(reactivated), "strategies": reactivated}

    def _on_cooldown(self, ticker: str, now: datetime) -> bool:
        last = self._state["last_opened"].get(ticker)
        if not last:
            return False
        try:
            return now - datetime.fromisoformat(last) < timedelta(
                hours=self.cfg.ticker_cooldown_hr)
        except ValueError:
            return False

    _SHORT_PREMIUM = frozenset({"bull_put_spread", "bear_call_spread",
                                "iron_condor", "covered_call", "short_straddle"})

    def _vrp_ok(self, chain, ticker: str, asof, strategy: str) -> bool:
        """Short premium requires a positive volatility risk premium (ATM IV >
        trailing realized vol). Pass-through when VRP can't be computed or the
        strategy isn't short premium."""
        if not self.cfg.require_vrp_for_short_premium:
            return True
        if strategy not in self._SHORT_PREMIUM:
            return True
        try:
            from ..signals.equity import vrp
            v = vrp(chain, ticker, asof)
        except ImportError:
            return True
        return True if v is None else v > 0.0

    def _earnings_map(self, now: datetime) -> Optional[dict]:
        """Upcoming report dates, fetched at most once per day; None on any
        failure (callers fail OPEN — an unknowable calendar blocks nothing)."""
        today = now.date()
        cached_day, cached = self._earnings_cache
        if cached_day == today:
            return cached
        result: Optional[dict] = None
        try:
            from ..live.alpha_vantage import fetch_earnings_calendar
            data = fetch_earnings_calendar(self._av_factory())
            if "earnings" in data:
                result = data["earnings"]
            else:
                self._log("research", f"earnings calendar unavailable "
                                      f"({data.get('error', 'unknown')[:80]}); "
                                      f"gate failing open")
        except Exception:  # noqa: BLE001 - never let the gate break a cycle
            result = None
        self._earnings_cache = (today, result)
        return result

    def _earnings_ok(self, ticker: str, expiry: date, strategy: str,
                     now: datetime) -> bool:
        """False when a short-premium entry would hold through an earnings
        report (today .. expiry + buffer). Long premium is unaffected —
        buying vol into earnings is a choice, not a blowup."""
        if not self.cfg.avoid_earnings_short_premium:
            return True
        if strategy not in self._SHORT_PREMIUM:
            return True
        cal = self._earnings_map(now)
        if not cal:
            return True  # fail open
        dates = cal.get(ticker.upper()) or []
        lo = now.date()
        hi = expiry + timedelta(days=self.cfg.earnings_buffer_days)
        for d in dates:
            try:
                rd = date.fromisoformat(d)
            except ValueError:
                continue
            if lo <= rd <= hi:
                return False
        return True

    def _build_gate(self):
        try:
            from ..signals.equity import build_default_gate
            return build_default_gate(self.store.tickers(), {})
        except ImportError:
            return None

    def _sector_map(self) -> dict:
        u = self.store.universe
        out: dict = {}
        try:
            if u is not None and not u.empty and "sector" in u and "ticker" in u:
                for _, row in u.iterrows():
                    if isinstance(row.get("ticker"), str):
                        out[row["ticker"].upper()] = str(row.get("sector") or "UNKNOWN")
        except Exception:  # noqa: BLE001
            pass
        return out


@dataclass(slots=True)
class _RiskShim:
    """Adapter so RiskBudget can read paper positions like engine positions."""
    _pos: object = field(repr=False)
    _managed: Optional[dict] = field(default=None, repr=False)

    @property
    def capital_at_risk(self) -> float:
        m = self._managed or {}
        if m.get("unit_risk") and m.get("contracts"):
            return float(m["unit_risk"]) * int(m["contracts"])
        return abs(float(getattr(self._pos, "cost_basis", 0.0)))

    @property
    def spec(self):
        pos = self._pos
        return type("S", (), {"ticker": pos.ticker})()


# --------------------------------------------------------------------------- #
# Process-wide singleton + scheduler thread
# --------------------------------------------------------------------------- #
_pilot: Optional[AutoPilot] = None
_thread: Optional[threading.Thread] = None
_research_thread: Optional[threading.Thread] = None
_singleton_lock = threading.Lock()


def get_pilot() -> AutoPilot:
    """Return the process singleton, starting BOTH heartbeat threads once: a
    fast trade-cycle loop and an independent research loop (so a long research
    batch never delays trading)."""
    global _pilot, _thread, _research_thread
    with _singleton_lock:
        if _pilot is None:
            _pilot = AutoPilot()
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=_heartbeat, name="autopilot-trade",
                                       daemon=True)
            _thread.start()
        if _research_thread is None or not _research_thread.is_alive():
            _research_thread = threading.Thread(
                target=_research_heartbeat, name="autopilot-research", daemon=True)
            _research_thread.start()
    return _pilot


def _heartbeat() -> None:
    import time
    while True:
        time.sleep(30)
        p = _pilot
        if p is not None:
            p.tick()


def _research_heartbeat() -> None:
    import time
    while True:
        time.sleep(30)
        p = _pilot
        if p is not None:
            p.research_tick()
