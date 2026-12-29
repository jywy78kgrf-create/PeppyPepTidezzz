"""AutoPilot safety + closed-loop behavior, fully faked (no real learn/AV)."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from optdesk.auto.pilot import AutoConfig, AutoPilot
from optdesk.contracts import PaperPosition


# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #
class FakeBroker:
    """Minimal PaperBroker stand-in with scriptable marks."""

    def __init__(self, total: float = 100_000.0):
        self._positions: list[PaperPosition] = []
        self.total = total
        self.opened_specs: list = []
        self.closed_idx: list[int] = []

    def mark_live(self, av, store=None):
        return {"live": False}

    def snapshot(self, live=False, force=False):
        return None

    def positions(self):
        return list(self._positions)

    def equity(self):
        return {"total": self.total, "cash": self.total, "upnl": 0.0}

    def open(self, spec, chain, qty=1):
        pos = PaperPosition(
            ticker=spec.ticker, spec_name=spec.name,
            opened=datetime(2026, 7, 1, 12, 0, 0),
            legs=[], cost_basis=100.0 * qty, current_value=100.0 * qty,
            upnl=0.0, status="OPEN",
        )
        self._positions.append(pos)
        self.opened_specs.append((spec, qty))
        return pos

    def close(self, idx):
        pos = self._positions[idx]
        pos.status = "CLOSED"
        self.closed_idx.append(idx)
        return pos


class FakeStore:
    """Two tickers, ten trading days, one liquid put chain per day."""

    def __init__(self):
        from optdesk.contracts import OptionQuote, OptionType
        # 60 trading days ending well before expiry (research needs >= 40)
        self.days = [date(2026, 4, 1) + timedelta(days=i) for i in range(60)]
        self.expiry = date(2026, 7, 17)
        self._q = OptionQuote
        self._ot = OptionType

    def tickers(self):
        return ["AAA", "BBB"]

    def trading_dates(self, tk):
        return list(self.days)

    def chain(self, tk, asof):
        def mk(k, kind, dl):
            return self._q(tk, asof, self.expiry, k, kind, 1.0, 1.2, 1.1,
                           500, 5000, 0.3, dl, 0.02, -0.03, 0.1, 0.01, 100.0)
        # liquid strikes on BOTH sides so every strategy builder can construct
        return [
            mk(95.0, self._ot.PUT, -0.30), mk(90.0, self._ot.PUT, -0.15),
            mk(85.0, self._ot.PUT, -0.08),
            mk(105.0, self._ot.CALL, 0.30), mk(110.0, self._ot.CALL, 0.15),
            mk(115.0, self._ot.CALL, 0.08), mk(100.0, self._ot.CALL, 0.50),
        ]

    @property
    def universe(self):
        import pandas as pd
        return pd.DataFrame({"ticker": ["AAA", "BBB"], "sector": ["Tech", "Tech"]})


def good_learn(strategy, tickers, start, end):
    return {"best_params": {"short_delta": 0.3},
            "holdout": {"score": 1.2, "summary": {"total_return": 0.04}}}


def bad_learn(strategy, tickers, start, end):
    return {"best_params": {}, "holdout": {"score": 0.05,
                                           "summary": {"total_return": -0.01}}}


def make_pilot(tmp_path: Path, broker: FakeBroker, learn=good_learn,
               cfg: AutoConfig | None = None, store=None, now_fn=None) -> AutoPilot:
    store = store or FakeStore()
    # opens now come from a LIVE chain provider (not the historical store);
    # the fake feeds the store's own chain through that seam so the trade
    # cycle behaves as before without any real Alpha Vantage traffic.
    return AutoPilot(
        store=store,
        config=cfg or AutoConfig(research_interval_hr=0, trade_interval_min=0),
        state_path=tmp_path / "auto.json",
        broker_factory=lambda: broker,
        av_factory=lambda: None,
        learn_fn=learn,
        live_chain_fn=lambda tk: store.chain(tk, store.trading_dates(tk)[-1]),
        now_fn=now_fn or (lambda: datetime(2026, 7, 1, 14, 0, 0)),
    )


# --------------------------------------------------------------------------- #
# Kill switch & no-ops
# --------------------------------------------------------------------------- #
def test_disabled_pilot_does_nothing(tmp_path):
    broker = FakeBroker()
    pilot = make_pilot(tmp_path, broker)
    pilot.tick()
    assert broker.opened_specs == [] and broker.closed_idx == []
    assert pilot.status()["enabled"] is False


def test_disable_takes_effect_before_next_tick(tmp_path):
    broker = FakeBroker()
    pilot = make_pilot(tmp_path, broker)
    pilot.enable()
    pilot.disable("test kill")
    pilot.tick()
    assert broker.opened_specs == []
    assert pilot.status()["enabled"] is False


# --------------------------------------------------------------------------- #
# Research -> promotion bar
# --------------------------------------------------------------------------- #
def test_promotion_requires_holdout_bar(tmp_path):
    pilot = make_pilot(tmp_path, FakeBroker(), learn=bad_learn)
    pilot.enable()
    entry = pilot.run_research_batch()
    assert entry is None
    assert pilot.status()["promoted"] == []


def test_promotion_on_good_holdout(tmp_path):
    pilot = make_pilot(tmp_path, FakeBroker(), learn=good_learn)
    pilot.enable()
    entry = pilot.run_research_batch()
    assert entry is not None and entry["holdout_score"] == 1.2
    assert len(pilot.status()["promoted"]) == 1


# --------------------------------------------------------------------------- #
# Trade cycle: opens bounded, managed, cooldown
# --------------------------------------------------------------------------- #
def test_opens_capped_and_managed(tmp_path):
    broker = FakeBroker()
    cfg = AutoConfig(research_interval_hr=0, trade_interval_min=0,
                     max_opens_per_cycle=1)
    pilot = make_pilot(tmp_path, broker, cfg=cfg)
    pilot.enable()
    pilot.run_research_batch()
    pilot.run_trade_cycle()
    assert len(broker.opened_specs) == 1  # capped per cycle
    assert pilot.status()["managed_positions"] == 1
    # second cycle: same ticker on cooldown, other ticker opens
    pilot.run_trade_cycle()
    assert len(broker.opened_specs) == 2
    tickers = {s.ticker for s, _ in broker.opened_specs}
    assert tickers == {"AAA", "BBB"}


def test_never_touches_user_positions(tmp_path):
    broker = FakeBroker()
    user_pos = PaperPosition(ticker="ZZZ", spec_name="manual",
                             opened=datetime(2026, 6, 1), legs=[],
                             cost_basis=50.0, current_value=10_000.0,
                             upnl=9_950.0, status="OPEN")
    broker._positions.append(user_pos)
    pilot = make_pilot(tmp_path, broker, learn=bad_learn)
    pilot.enable()
    pilot.run_trade_cycle()
    assert broker.closed_idx == []  # huge upnl but unmanaged -> untouched


# --------------------------------------------------------------------------- #
# Exits: target / stop / dte via managed records
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("upnl,expected", [(999_999.0, "target"),
                                           (-999_999.0, "stop")])
def test_exit_target_and_stop(tmp_path, upnl, expected):
    broker = FakeBroker()
    pilot = make_pilot(tmp_path, broker)
    pilot.enable()
    pilot.run_research_batch()
    pilot.run_trade_cycle()
    pos = broker.positions()[0]
    pos.upnl = upnl
    pilot.run_trade_cycle()
    assert pos.status == "CLOSED"
    acts = [a for a in pilot.activity() if a["kind"] == "close"]
    assert acts and expected in acts[0]["detail"]


def _long_pos(spec_name: str, cost_basis: float, upnl: float) -> PaperPosition:
    return PaperPosition(
        ticker="MS", spec_name=spec_name, opened=datetime(2026, 7, 20, 14, 0),
        legs=[], cost_basis=cost_basis, current_value=cost_basis + upnl,
        upnl=upnl, status="OPEN")


def test_long_call_stops_at_fraction_of_premium(tmp_path):
    """When the fraction-of-premium stop is ENABLED (it's off by default), a
    long call is cut at that fraction. Kept as a mechanism test — a 2021-2026
    backtest showed the tight stop hurts long options, so the default is off."""
    cfg = AutoConfig(research_interval_hr=0, trade_interval_min=0,
                     long_stop_frac=0.5)
    pilot = make_pilot(tmp_path, FakeBroker(), cfg=cfg)
    now = datetime(2026, 7, 29, 14, 0)
    # premium $1,447 over 2 lots -> unit_risk 723.5; stored stop is the OLD
    # -100% value, proving the dynamic recompute overrides it for the live book.
    m = {"expiry": "2026-08-21", "close_by": "2026-08-14",
         "target_upnl": 723.5, "stop_upnl": -1447.0,
         "unit_risk": 723.5, "contracts": 2}
    # -75% of premium -> past the 50% stop -> cut
    assert pilot._exit_reason(_long_pos("long_call", 1447.0, -1086.0), m, now) == "stop"
    # -40% of premium -> above the 50% stop -> held
    assert pilot._exit_reason(_long_pos("long_call", 1447.0, -578.8), m, now) is None


def test_short_premium_keeps_wide_risk_stop(tmp_path):
    """Credit / defined-risk structures are NOT tightened — their risk is a
    move, not a premium, so they keep the -stop_mult x risk stop."""
    pilot = make_pilot(tmp_path, FakeBroker())
    now = datetime(2026, 7, 29, 14, 0)
    m = {"expiry": "2026-08-21", "close_by": "2026-08-14",
         "target_upnl": 500.0, "stop_upnl": -2000.0,
         "unit_risk": 1000.0, "contracts": 2}  # total risk 2000
    # -60% of risk: a 50% *premium* stop would cut, but short premium keeps -1x
    assert pilot._exit_reason(_long_pos("short_straddle", -1000.0, -1200.0), m, now) is None
    # only past the full -1x risk stop does it fire
    assert pilot._exit_reason(_long_pos("short_straddle", -1000.0, -2100.0), m, now) == "stop"


def test_exit_close_dte(tmp_path):
    broker = FakeBroker()
    pilot = make_pilot(tmp_path, broker)
    pilot.enable()
    pilot.run_research_batch()
    pilot.run_trade_cycle()
    # jump past close_by (expiry 2026-07-17, close_dte 7 -> 07-10) to the
    # next MONDAY 10:00 ET — trade cycles are market-hours gated
    pilot.now_fn = lambda: datetime(2026, 7, 13, 14, 0, 0)
    pilot.run_trade_cycle()
    assert broker.positions()[0].status == "CLOSED"


# --------------------------------------------------------------------------- #
# Circuit breaker + feedback demotion
# --------------------------------------------------------------------------- #
def test_circuit_breaker_trips_and_disables(tmp_path):
    broker = FakeBroker(total=100_000.0)
    pilot = make_pilot(tmp_path, broker)
    pilot.enable()
    pilot.run_trade_cycle()          # anchors the day at 100k
    broker.total = 90_000.0          # -10% intraday
    pilot.run_trade_cycle()
    st = pilot.status()
    assert st["breaker"]["tripped"] is True
    assert st["enabled"] is False
    n_opened = len(broker.opened_specs)
    pilot.tick()                     # tripped -> full no-op
    assert len(broker.opened_specs) == n_opened
    pilot.enable()                   # human re-enable clears the breaker
    assert pilot.status()["breaker"]["tripped"] is False


def test_demotion_after_consecutive_losses(tmp_path):
    broker = FakeBroker()
    cfg = AutoConfig(research_interval_hr=0, trade_interval_min=0,
                     demote_after_losses=2, ticker_cooldown_hr=0,
                     max_opens_per_cycle=1)
    pilot = make_pilot(tmp_path, broker, cfg=cfg)
    pilot.enable()
    pilot.run_research_batch()
    for _ in range(2):  # open -> force a losing stop -> close
        pilot.run_trade_cycle()
        open_pos = [p for p in broker.positions() if p.status == "OPEN"]
        assert open_pos, "expected an open position"
        open_pos[0].upnl = -999_999.0
        pilot.run_trade_cycle()
    promoted = pilot.status()["promoted"][0]
    assert promoted["active"] is False
    assert promoted["closed_trades"] == 2


def _add_promoted(pilot, cid="c1", strategy="long_call"):
    cfg = {"id": cid, "strategy": strategy, "tickers": ["AAA"], "params": {},
           "holdout_score": 1.0, "holdout_return": 0.05,
           "promoted_at": "2026-07-01T00:00:00", "realized_pnl": 0.0,
           "closed_trades": 0, "consecutive_losses": 0, "peak_realized": 0.0,
           "active": True}
    pilot._state["promoted"].append(cfg)
    return cfg


def test_no_demote_on_normal_cold_streak(tmp_path):
    """A net-positive strategy with a few losses in a row is NOT benched — that
    variance is normal for a high-win-rate edge (the long_call bug)."""
    pilot = make_pilot(tmp_path, FakeBroker())
    c = _add_promoted(pilot)
    for pnl in [1000, 1000, 1000, 1000, 1000]:   # peak +5000
        pilot._settle_config("c1", pnl)
    for pnl in [-300, -300, -300]:               # give back 900 = 18% of peak
        pilot._settle_config("c1", pnl)
    assert c["active"] is True
    assert c["consecutive_losses"] == 3          # streak tracked, but < backstop(6)


def test_demote_on_drawdown_from_peak(tmp_path):
    """A strategy that gives back > half its peak gains IS benched, even while
    still net positive."""
    pilot = make_pilot(tmp_path, FakeBroker())
    c = _add_promoted(pilot)
    for pnl in [2000, 2000]:                      # peak +4000
        pilot._settle_config("c1", pnl)
    for pnl in [-1100, -1100]:                    # realized 1800; gave back 2200 = 55%
        pilot._settle_config("c1", pnl)
    assert c["active"] is False
    assert c["realized_pnl"] > 0                  # demoted despite being net positive


def test_demote_on_net_loss(tmp_path):
    """A strategy that is net-negative over enough closes is benched."""
    pilot = make_pilot(tmp_path, FakeBroker())
    c = _add_promoted(pilot)
    for pnl in [200, -500, -500, -500]:           # 4 closes, realized -1300
        pilot._settle_config("c1", pnl)
    assert c["active"] is False


def test_reactivate_repromotes_and_rebases(tmp_path):
    pilot = make_pilot(tmp_path, FakeBroker())
    c = _add_promoted(pilot)
    for pnl in [200, -500, -500, -500]:
        pilot._settle_config("c1", pnl)
    assert c["active"] is False
    out = pilot.reactivate_configs(strategy="long_call")
    assert out == {"reactivated": 1, "strategies": ["long_call"]}
    assert c["active"] is True
    assert c["consecutive_losses"] == 0
    assert c["peak_realized"] == c["realized_pnl"]   # drawdown re-based to now
    # a non-matching strategy filter reactivates nothing
    c["active"] = False
    assert pilot.reactivate_configs(strategy="short_straddle")["reactivated"] == 0
    assert c["active"] is False


def test_state_persists_across_instances(tmp_path):
    broker = FakeBroker()
    pilot = make_pilot(tmp_path, broker)
    pilot.enable()
    pilot.run_research_batch()
    pilot2 = make_pilot(tmp_path, FakeBroker())
    st = pilot2.status()
    assert st["enabled"] is True
    assert len(st["promoted"]) == 1


# --------------------------------------------------------------------------- #
# Quant-critique upgrades: promotion robustness + VRP gate
# --------------------------------------------------------------------------- #
def test_promotion_rejected_on_too_few_holdout_trades(tmp_path):
    def thin_learn(strategy, tickers, start, end):
        return {"best_params": {}, "holdout": {"score": 2.0, "summary": {
            "total_return": 0.05, "n_trades": 2, "max_drawdown": -0.02}}}
    pilot = make_pilot(tmp_path, FakeBroker(), learn=thin_learn)
    pilot.enable()
    assert pilot.run_research_batch() is None
    assert pilot.status()["promoted"] == []


def test_promotion_rejected_on_deep_holdout_drawdown(tmp_path):
    def dd_learn(strategy, tickers, start, end):
        return {"best_params": {}, "holdout": {"score": 2.0, "summary": {
            "total_return": 0.05, "n_trades": 20, "max_drawdown": -0.40}}}
    pilot = make_pilot(tmp_path, FakeBroker(), learn=dd_learn)
    pilot.enable()
    assert pilot.run_research_batch() is None


def test_promotion_accepts_robust_holdout(tmp_path):
    def robust_learn(strategy, tickers, start, end):
        return {"best_params": {}, "holdout": {"score": 1.0, "summary": {
            "total_return": 0.03, "n_trades": 25, "max_drawdown": -0.06}}}
    pilot = make_pilot(tmp_path, FakeBroker(), learn=robust_learn)
    pilot.enable()
    assert pilot.run_research_batch() is not None


def test_vrp_gate_blocks_short_premium_when_negative(tmp_path):
    """With IV (0.3 in the fake chain) below a forced realized vol, short
    premium must be skipped; long premium is unaffected."""
    pilot = make_pilot(tmp_path, FakeBroker())
    # monkeypatch the vrp helper the pilot imports lazily
    import optdesk.signals.equity as sig
    orig = sig.vrp
    sig.vrp = lambda chain, tk, day, **kw: -0.10
    try:
        assert pilot._vrp_ok([], "AAA", date(2026, 6, 1), "bull_put_spread") is False
        assert pilot._vrp_ok([], "AAA", date(2026, 6, 1), "long_call") is True
        sig.vrp = lambda chain, tk, day, **kw: 0.08
        assert pilot._vrp_ok([], "AAA", date(2026, 6, 1), "bull_put_spread") is True
        sig.vrp = lambda chain, tk, day, **kw: None  # unknowable -> pass-through
        assert pilot._vrp_ok([], "AAA", date(2026, 6, 1), "short_straddle") is True
    finally:
        sig.vrp = orig


# --------------------------------------------------------------------------- #
# Research telemetry (the UI's engine view)
# --------------------------------------------------------------------------- #
def test_research_status_idle_shape(tmp_path):
    pilot = make_pilot(tmp_path, FakeBroker())
    st = pilot.research_status()
    assert st["current"]["active"] is False
    assert st["last"] is None
    assert st["batches_done"] == 0
    # 9 strategies x ceil(2 tickers / 6 per batch) = 9 batches per sweep
    assert st["sweep_total"] > 0


def test_research_batch_finalizes_telemetry(tmp_path):
    pilot = make_pilot(tmp_path, FakeBroker(), learn=good_learn)
    pilot._state["enabled"] = True
    pilot.run_research_batch()
    st = pilot.research_status()
    assert st["current"]["active"] is False       # never left armed
    last = st["last"]
    assert last is not None
    assert last["strategy"] and last["tickers"]
    assert last["verdict"] == "promoted"          # good_learn clears the bar
    assert st["batches_done"] == 1


def test_research_verdict_rejected(tmp_path):
    pilot = make_pilot(tmp_path, FakeBroker(), learn=bad_learn)
    pilot._state["enabled"] = True
    pilot.run_research_batch()
    last = pilot.research_status()["last"]
    assert last["verdict"] is not None and last["verdict"].startswith("rejected")


def test_on_research_iter_appends_only_while_active(tmp_path):
    pilot = make_pilot(tmp_path, FakeBroker())

    class It:
        iteration, oos_score, is_score, accepted = 1, 0.5, 0.6, True
        metrics = {"n_trades": 7}

    pilot._on_research_iter(It())                 # engine idle -> ignored
    assert pilot.research_status()["current"].get("iterations") == []
    pilot._research_live = {"active": True, "iterations": []}
    pilot._on_research_iter(It())
    cur = pilot.research_status()["current"]
    assert len(cur["iterations"]) == 1
    assert cur["iterations"][0]["n_trades"] == 7
    assert cur["trades_simulated"] == 7


# --------------------------------------------------------------------------- #
# Trading and research are independent heartbeats (no starvation)
# --------------------------------------------------------------------------- #
def test_trade_tick_does_not_run_research(tmp_path):
    """A trade-cycle tick must NEVER trigger a research batch — otherwise a
    long batch blocks trading (the delayed-trades bug)."""
    broker = FakeBroker()
    calls = []

    def learn(s, t, st, e):
        calls.append(1)
        return good_learn(s, t, st, e)

    pilot = make_pilot(tmp_path, broker, learn=learn)
    pilot.enable()
    pilot.tick()
    assert calls == [], "trade tick must not invoke research"


def test_research_tick_runs_research_only(tmp_path):
    broker = FakeBroker()
    calls = []

    def learn(s, t, st, e):
        calls.append(1)
        return good_learn(s, t, st, e)

    pilot = make_pilot(tmp_path, broker, learn=learn)
    pilot.enable()
    pilot.research_tick()
    assert calls == [1]
    # research must not open trades either
    assert broker.opened_specs == []


def test_research_hard_park_blocks_batches(tmp_path):
    """AUTO_RESEARCH=0 (research_enabled=False) hard-parks research: the tick
    never runs a batch, regardless of interval or last-run clock — so it can't
    re-arm itself after a restart. Trading is unaffected."""
    broker = FakeBroker()
    calls = []

    def learn(s, t, st, e):
        calls.append(1)
        return good_learn(s, t, st, e)

    cfg = AutoConfig(research_interval_hr=0, trade_interval_min=0,
                     research_enabled=False)
    pilot = make_pilot(tmp_path, broker, learn=learn, cfg=cfg)
    pilot.enable()
    pilot.research_tick()
    assert calls == [], "parked research must not run a batch"
    assert pilot.research_status()["research_enabled"] is False
    # the trade cycle still works while research is parked
    pilot.run_research_batch()          # manual call still allowed (explicit)
    assert pilot._state["promoted"]
    pilot.tick()
    assert broker.opened_specs, "trading continues while research is parked"


def test_research_enabled_flag_from_env(monkeypatch):
    from optdesk.auto.pilot import _env_config
    monkeypatch.setenv("AUTO_RESEARCH", "0")
    assert _env_config().research_enabled is False
    monkeypatch.setenv("AUTO_RESEARCH", "off")
    assert _env_config().research_enabled is False
    monkeypatch.setenv("AUTO_RESEARCH", "1")
    assert _env_config().research_enabled is True
    monkeypatch.delenv("AUTO_RESEARCH", raising=False)
    assert _env_config().research_enabled is True  # default on


def test_trade_tick_opens_promoted_without_waiting_on_research(tmp_path):
    """Once a config is promoted, the trade heartbeat opens it immediately —
    it does not wait behind a research batch."""
    broker = FakeBroker()
    pilot = make_pilot(tmp_path, broker)
    pilot.enable()
    pilot.run_research_batch()          # populate a promoted config
    assert pilot._state["promoted"], "good_learn should have promoted one"
    pilot.tick()                        # trade cycle fires on its own
    assert broker.opened_specs, "trade tick should open from the promoted config"


# --------------------------------------------------------------------------- #
# Guardrails (Dec 2026): after research promoted two long-put configs at the
# bottom of a correction, they filled all 5 slots and lost 3.5% in the rally.
#   1. concentration cap per strategy
#   2. must also have made money BEFORE the holdout (search's OOS fold)
#   3. weekly re-test of each promoted config on its own tickers; fail = bench
# --------------------------------------------------------------------------- #
class FakeStore3(FakeStore):
    """Three tickers in different sectors (so only the strategy cap binds)."""

    def tickers(self):
        return ["AAA", "BBB", "CCC"]

    @property
    def universe(self):
        import pandas as pd
        return pd.DataFrame({"ticker": ["AAA", "BBB", "CCC"],
                             "sector": ["Tech", "Energy", "Health"]})


def _cfg(**kw) -> AutoConfig:
    return AutoConfig(research_interval_hr=0, trade_interval_min=0, **kw)


def test_cap_zero_means_no_cap(tmp_path):
    broker = FakeBroker()
    pilot = make_pilot(tmp_path, broker, cfg=_cfg(max_opens_per_cycle=3,
                                                  max_open_per_strategy=0),
                       store=FakeStore3())
    pilot.enable()
    pilot.run_research_batch()
    pilot.run_trade_cycle()
    assert len(broker.opened_specs) == 3        # baseline: nothing else binds


def test_one_strategy_cannot_fill_every_slot(tmp_path):
    broker = FakeBroker()
    pilot = make_pilot(tmp_path, broker, cfg=_cfg(max_opens_per_cycle=3),
                       store=FakeStore3())
    pilot.enable()
    entry = pilot.run_research_batch()
    assert entry["tickers"] == ["AAA", "BBB", "CCC"]
    pilot.run_trade_cycle()
    pilot.run_trade_cycle()                     # later cycles stay capped too
    assert len(broker.opened_specs) == 2        # default cap: 2 per strategy
    assert {s.name for s, _ in broker.opened_specs} == {entry["strategy"]}


def test_capped_strategy_leaves_room_for_the_next(tmp_path):
    broker = FakeBroker()
    pilot = make_pilot(tmp_path, broker, cfg=_cfg(max_opens_per_cycle=3,
                                                  max_open_per_strategy=1))
    pilot.enable()
    first = pilot.run_research_batch()
    second = pilot.run_research_batch()
    assert first["strategy"] != second["strategy"]
    pilot.run_trade_cycle()
    opened = sorted((s.ticker, s.name) for s, _ in broker.opened_specs)
    assert opened == sorted([("AAA", first["strategy"]), ("BBB", second["strategy"])])


def test_cap_counts_positions_already_open(tmp_path):
    from optdesk.strategies.library import STRATEGIES
    broker = FakeBroker()
    first_strategy = sorted(STRATEGIES)[0]      # what research promotes first
    for tk in ("XXX", "YYY"):
        broker._positions.append(PaperPosition(
            ticker=tk, spec_name=first_strategy, opened=datetime(2026, 6, 1),
            legs=[], cost_basis=100.0, current_value=100.0, upnl=0.0, status="OPEN"))
    pilot = make_pilot(tmp_path, broker)
    pilot.enable()
    assert pilot.run_research_batch()["strategy"] == first_strategy
    pilot.run_trade_cycle()
    assert broker.opened_specs == []            # already 2 of that strategy open


def _learn_with_oos(oos_return):
    def learn(strategy, tickers, start, end):
        out = good_learn(strategy, tickers, start, end)
        out["best"] = {"total_return": oos_return}  # the search's OOS fold
        return out
    return learn


def test_promotion_requires_profit_before_the_holdout(tmp_path):
    pilot = make_pilot(tmp_path, FakeBroker(), learn=_learn_with_oos(-0.02))
    pilot.enable()
    assert pilot.run_research_batch() is None   # great holdout, lost money before it
    assert pilot.status()["promoted"] == []
    assert any("NOT promoted (oos_return=-0.0200)" in e["detail"]
               for e in pilot.activity())


def test_promotion_when_profitable_before_and_in_holdout(tmp_path):
    pilot = make_pilot(tmp_path, FakeBroker(), learn=_learn_with_oos(0.03))
    pilot.enable()
    assert pilot.run_research_batch() is not None


def test_pre_holdout_gate_can_be_switched_off(tmp_path):
    pilot = make_pilot(tmp_path, FakeBroker(), learn=_learn_with_oos(-0.02),
                       cfg=_cfg(require_positive_oos_return=False))
    pilot.enable()
    assert pilot.run_research_batch() is not None


class Clock:
    def __init__(self):
        self.now = datetime(2026, 7, 1, 14, 0, 0)   # a Wednesday, market open

    def __call__(self):
        return self.now

    def days(self, n):
        self.now = datetime(2026, 7, 1, 14, 0, 0) + timedelta(days=n)


def test_failed_weekly_retest_benches_config_but_keeps_managing(tmp_path):
    broker, clock = FakeBroker(), Clock()
    verdicts = iter([good_learn, bad_learn, bad_learn])
    seen = []

    def learn(strategy, tickers, start, end):
        seen.append((strategy, tuple(tickers)))
        return next(verdicts)(strategy, tickers, start, end)

    pilot = make_pilot(tmp_path, broker, learn=learn, now_fn=clock)
    pilot.enable()
    entry = pilot.run_research_batch()          # Jul 1: promoted
    pilot.run_trade_cycle()
    assert len(broker.opened_specs) == 2
    clock.days(2)
    assert pilot.run_research_batch() is None   # Jul 3: normal sweep batch, another strategy
    assert pilot.status()["promoted"][0]["active"] is True   # untouched by it
    assert seen[1][0] != entry["strategy"]
    clock.days(8)
    assert pilot.run_research_batch() is None   # Jul 9: due -> re-test on its own tickers
    assert seen[2] == (entry["strategy"], tuple(entry["tickers"]))
    p = pilot.status()["promoted"][0]
    assert p["id"] == entry["id"] and p["active"] is False
    assert any(e["kind"] == "demote" and "failed its weekly re-test" in e["detail"]
               for e in pilot.activity())
    assert pilot.research_status()["batches_done"] == 2      # re-tests don't move the sweep
    pilot.run_trade_cycle()
    assert len(broker.opened_specs) == 2        # benched: nothing new opens...
    assert pilot.status()["managed_positions"] == 2   # ...but its positions stay managed


def test_passing_retest_refreshes_config_in_place(tmp_path):
    clock = Clock()

    def learn(strategy, tickers, start, end):
        out = good_learn(strategy, tickers, start, end)
        if clock.now.day > 5:                   # the re-test sees fresher data
            out["holdout"] = {"score": 0.9, "summary": {"total_return": 0.02}}
            out["best_params"] = {"short_delta": 0.25}
        return out

    pilot = make_pilot(tmp_path, FakeBroker(), learn=learn, now_fn=clock)
    pilot.enable()
    entry = pilot.run_research_batch()
    clock.days(8)
    again = pilot.run_research_batch()
    assert again["id"] == entry["id"] and again["active"] is True
    assert again["holdout_score"] == 0.9 and again["params"] == {"short_delta": 0.25}
    assert again["last_retest"] == clock.now.isoformat()
    assert len(pilot.status()["promoted"]) == 1
    # the next slot goes back to the sweep: one re-test per config per week
    assert pilot.run_research_batch()["strategy"] != entry["strategy"]


def test_retest_days_zero_disables_retests(tmp_path):
    clock = Clock()
    pilot = make_pilot(tmp_path, FakeBroker(), now_fn=clock, cfg=_cfg(retest_days=0))
    pilot.enable()
    entry = pilot.run_research_batch()
    clock.days(30)
    assert pilot.run_research_batch()["strategy"] != entry["strategy"]


def test_benched_config_never_crowds_out_a_new_promotion(tmp_path):
    clock = Clock()
    learns = iter([
        good_learn,                              # Jul 1: A promoted (score 1.2)
        bad_learn,                               # Jul 9: A's re-test fails -> benched
        lambda *a: {"best_params": {}, "holdout": {"score": 0.5,
                                                   "summary": {"total_return": 0.01}}},
    ])
    pilot = make_pilot(tmp_path, FakeBroker(), now_fn=clock, cfg=_cfg(max_promoted=1),
                       learn=lambda *a: next(learns)(*a))
    pilot.enable()
    a = pilot.run_research_batch()
    clock.days(8)
    pilot.run_research_batch()
    b = pilot.run_research_batch()               # B scores lower than benched A
    promoted = pilot.status()["promoted"]
    assert [p["id"] for p in promoted] == [b["id"]] and promoted[0]["active"]
    assert a["id"] != b["id"]
