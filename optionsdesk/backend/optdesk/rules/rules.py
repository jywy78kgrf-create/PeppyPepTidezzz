"""
The live-rules sleeve's rules: fixed, economically motivated, never auto-tuned.

Each rule reads a ticker's market measures (:class:`Features`) and either stays
out or names a direction, then builds a defined-risk structure from a LIQUID
subset of the chain with frozen parameters. Changing anything about a rule
means a new version (R1@v2) with its own fresh record — so its history and its
live results always describe the same thing.

  R1 rich-vol spread  IV% >= 50 and IV/RV >= 1.2 -> credit spread with the
                      trend (put spread above the 50-day average, call spread
                      below). Edge: the variance risk premium.
  R2 index condor     index ETFs, IV% >= 40, IV/RV >= 1.25, calming vol, price
                      within 3% of the 50-day -> iron condor. Same edge, no
                      single-stock jump risk.
  R3 cheap-vol trend  IV% <= 20, IV/RV <= 1.0, strong trend -> long call/put
                      with the trend. Experimental; half the risk per trade.

Sizing note (decided from sizing arithmetic before any result was seen): at 1%
risk per trade a single 0.25/0.10-delta spread on a $300+ stock doesn't fit on a
~$100k account, so R1/R2 risk the desk's standard 2% per trade (R3 1%), and the
protective wings sit at 0.15 (R1) / 0.10 (R2) delta so one contract fits.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from typing import Callable, Optional

from ..contracts import StrategySpec
from ..strategies.library import bear_call_spread, bull_put_spread, iron_condor, long_call, long_put

INDEX_ETFS = ("SPY", "IWM", "QQQ")
_CREDIT_NAMES = frozenset({"bull_put_spread", "bear_call_spread", "iron_condor"})
_DEBIT_NAMES = frozenset({"long_call", "long_put"})

# liquidity: a real two-sided market, some open interest, and a spread no wider
# than 10% of mid (or 5 cents, so cheap far-OTM wings aren't excluded outright)
MIN_OPEN_INTEREST = 100
MAX_SPREAD_FRAC = 0.10
MAX_SPREAD_ABS = 0.05


@dataclass(slots=True)
class Features:
    """A ticker's market measures for a decision on ``day``. IV values come from
    the day's chain; price/trend/realized vol from closes BEFORE ``day``."""
    ticker: str
    day: date
    iv30: Optional[float] = None
    iv_pct: Optional[float] = None   # IV30 percentile vs. its past ~year (0..1)
    rv20: Optional[float] = None
    rv10: Optional[float] = None
    close: Optional[float] = None
    sma50: Optional[float] = None
    sma200: Optional[float] = None

    @property
    def iv_rv(self) -> Optional[float]:
        if _ok(self.iv30) and _ok(self.rv20) and self.rv20 > 0:
            return self.iv30 / self.rv20
        return None


def _ok(v) -> bool:
    return v is not None and isinstance(v, (int, float)) and math.isfinite(v)


def liquid_chain(chain: list) -> list:
    """Quotes tradable under the sleeve's liquidity rule."""
    out = []
    for q in chain:
        if q.bid <= 0 or q.ask <= 0 or q.open_interest < MIN_OPEN_INTEREST:
            continue
        spread = q.ask - q.bid
        mid = 0.5 * (q.ask + q.bid)
        if spread <= max(MAX_SPREAD_FRAC * mid, MAX_SPREAD_ABS):
            out.append(q)
    return out


def _underlying(chain: list) -> float:
    return next((q.underlying for q in chain if q.underlying > 0), 0.0)


# --------------------------------------------------------------------------- #
# Conditions (pure functions of Features) -> direction: +1 / -1 / 0, or None
# --------------------------------------------------------------------------- #
def _r1_direction(f: Features) -> Optional[int]:
    if not (_ok(f.iv_pct) and _ok(f.iv_rv) and _ok(f.close) and _ok(f.sma50)):
        return None
    if f.iv_pct >= 0.50 and f.iv_rv >= 1.2:
        if f.close > f.sma50:
            return +1
        if f.close < f.sma50:
            return -1
    return None


def _r2_direction(f: Features) -> Optional[int]:
    if f.ticker.upper() not in INDEX_ETFS:
        return None
    if not all(_ok(v) for v in (f.iv_pct, f.iv_rv, f.rv10, f.rv20, f.close, f.sma50)):
        return None
    if (f.iv_pct >= 0.40 and f.iv_rv >= 1.25 and f.rv10 < f.rv20
            and f.sma50 > 0 and abs(f.close / f.sma50 - 1.0) <= 0.03):
        return 0
    return None


def _r3_direction(f: Features) -> Optional[int]:
    if not all(_ok(v) for v in (f.iv_pct, f.iv_rv, f.close, f.sma50, f.sma200)):
        return None
    if f.iv_pct <= 0.20 and f.iv_rv <= 1.0:
        if f.close > f.sma50 > f.sma200:
            return +1
        if f.close < f.sma50 < f.sma200:
            return -1
    return None


# --------------------------------------------------------------------------- #
# Structures (frozen parameters, liquid quotes only)
# --------------------------------------------------------------------------- #
_R1 = {"target_dte": 37, "short_delta": 0.25, "wing_delta": 0.15,
       "min_open_interest": MIN_OPEN_INTEREST}
_R2 = {"target_dte": 37, "short_delta": 0.16, "wing_delta": 0.10,
       "min_open_interest": MIN_OPEN_INTEREST}
_R3 = {"target_dte": 52, "long_delta": 0.50, "min_open_interest": MIN_OPEN_INTEREST}


def _r1_build(chain: list, direction: int) -> Optional[StrategySpec]:
    c = liquid_chain(chain)
    if not c:
        return None
    b = bull_put_spread if direction > 0 else bear_call_spread
    return b(c, _underlying(c), dict(_R1))


def _r2_build(chain: list, direction: int) -> Optional[StrategySpec]:
    c = liquid_chain(chain)
    return iron_condor(c, _underlying(c), dict(_R2)) if c else None


def _r3_build(chain: list, direction: int) -> Optional[StrategySpec]:
    c = liquid_chain(chain)
    if not c:
        return None
    b = long_call if direction > 0 else long_put
    return b(c, _underlying(c), dict(_R3))


@dataclass(frozen=True)
class Rule:
    id: str
    version: str
    title: str
    credit: bool                     # credit structure (True) or debit (False)
    risk_per_trade: float            # fraction of equity at risk per position
    min_dte_to_open: int
    close_dte: int                   # close when the near leg is this close to expiry
    profit_target: float             # credit: fraction of the credit; debit: of the premium
    stop_credit_mult: Optional[float]  # credit only: stop when loss = this x credit
    direction_fn: Callable[[Features], Optional[int]] = field(repr=False)
    build_fn: Callable[[list, int], Optional[StrategySpec]] = field(repr=False)
    universe: Optional[tuple[str, ...]] = None   # None = every ticker

    @property
    def key(self) -> str:
        return f"{self.id}@{self.version}"

    def applies_to(self, ticker: str) -> bool:
        return self.universe is None or ticker.upper() in self.universe

    def direction(self, f: Features) -> Optional[int]:
        return self.direction_fn(f) if self.applies_to(f.ticker) else None

    def build(self, chain: list, direction: int) -> Optional[StrategySpec]:
        """The rule's structure on ``chain`` (None when it can't be built from
        liquid quotes, has too little time left, or is the wrong kind)."""
        spec = self.build_fn(chain, direction)
        if spec is None or not spec.legs:
            return None
        dte = min((l.expiry - spec.asof).days for l in spec.legs)
        if dte < self.min_dte_to_open:
            return None
        if self.credit:
            # a real net credit with a finite, positive max loss — never a
            # zero-credit spread built from bad quotes
            if (spec.name not in _CREDIT_NAMES or not spec.max_profit > 0
                    or not math.isfinite(spec.max_loss) or spec.max_loss <= 0):
                return None
        elif spec.name not in _DEBIT_NAMES:
            return None
        spec.meta = {**spec.meta, "rule": self.key}
        return spec


RULES: dict[str, Rule] = {r.id: r for r in (
    Rule("R1", "v1", "rich-vol spread", credit=True, risk_per_trade=0.02,
         min_dte_to_open=25, close_dte=21, profit_target=0.50, stop_credit_mult=2.0,
         direction_fn=_r1_direction, build_fn=_r1_build),
    Rule("R2", "v1", "index condor", credit=True, risk_per_trade=0.02,
         min_dte_to_open=25, close_dte=21, profit_target=0.50, stop_credit_mult=2.0,
         direction_fn=_r2_direction, build_fn=_r2_build, universe=INDEX_ETFS),
    Rule("R3", "v1", "cheap-vol trend (experimental)", credit=False, risk_per_trade=0.01,
         min_dte_to_open=40, close_dte=21, profit_target=1.00, stop_credit_mult=None,
         direction_fn=_r3_direction, build_fn=_r3_build),
)}
