"""
Regime classification tests.

Covers two related 2026-08-06 fixes:
  - dead-code collapse in _classify() (behavior must be unchanged)
  - the low-VIX/high-ATR% reorder bug: VIX<12 was checked before the ATR%
    trend check, so a low-VIX but genuinely trending market was forced into
    LOW_VOL instead of TRENDING.
"""
import json

import pytest

from src.market_data.regime_detector import (
    MarketRegimeDetector as MRD,
    REGIME_STRATEGY_MAP,
    STRATEGY_EMA, STRATEGY_MOMENTUM, STRATEGY_SPREAD, STRATEGY_CONDOR,
    ATR_TREND_EXIT_THRESHOLD, ATR_TREND_THRESHOLD,
)
from src.strategies.base import StrategyRegistry, StrategyBase


def test_low_vix_high_atr_classifies_trending():
    # The actual bug: low VIX (<12) but genuinely elevated ATR% must be
    # TRENDING, not forced into LOW_VOL by a VIX-first check ordering.
    assert MRD._classify(vix=11.9, atr_pct=1.68, ema_spread_pct=0.32) == "TRENDING"


def test_low_vix_low_atr_still_low_vol():
    assert MRD._classify(vix=11.9, atr_pct=1.0, ema_spread_pct=0.1) == "LOW_VOL"


def test_normal_vix_high_atr_still_trending():
    assert MRD._classify(vix=15.0, atr_pct=2.0, ema_spread_pct=0.5) == "TRENDING"


def test_normal_vix_low_atr_still_range_bound():
    assert MRD._classify(vix=15.0, atr_pct=1.0, ema_spread_pct=0.1) == "RANGE_BOUND"


def test_high_vix_always_volatile_regardless_of_atr():
    assert MRD._classify(vix=25.0, atr_pct=3.0, ema_spread_pct=1.0) == "VOLATILE"
    assert MRD._classify(vix=25.0, atr_pct=0.5, ema_spread_pct=0.05) == "VOLATILE"


@pytest.mark.skip(
    reason="EXPERIMENT (2026-10-08, explicit user instruction): "
    "REGIME_STRATEGY_MAP still lists ema_crossover_v1/credit_spread_v1 "
    "under LOW_VOL (not reverted). UPDATED 2026-10-29: vix_allows_selling() "
    "itself was restored to 12.0 that day (user-prompted review), but that "
    "alone doesn't rescue this test -- ema_crossover_v1 was never VIX-gated "
    "to begin with (it has no vix_allows_selling() dependency, loosened or "
    "not), so it can still 'pass' and sit in LOW_VOL regardless. Un-skip "
    "once REGIME_STRATEGY_MAP['LOW_VOL'] itself is reverted."
)
def test_low_vol_is_empty_no_strategy_can_pass_its_own_vix_gate_there():
    # Fixed 2026-09-03 (live incident): LOW_VOL is defined as vix < 12.0, but
    # iron_condor_v1's own entry gate requires vix >= 12.0 -- mutually
    # exclusive by construction. Confirmed live: 8 days of logs with
    # substantial LOW_VOL time and zero RANGE_BOUND minutes, during which 96%
    # of iron_condor_v1's skip lines were exactly this VIX-too-low block.
    #
    # Fixed 2026-09-18 (live incident, user-reported zero trades on a
    # LOW_VOL-heavy day): credit_spread_v1 was left here on the reasoning "it
    # has other regimes to fall back on" -- true, but that doesn't rescue
    # THIS mapping. credit_spread_v1 has the exact same vix_allows_selling()
    # >= 12.0 gate, so it is equally unable to ever pass its own entry check
    # while regime == LOW_VOL. Confirmed live 2026-09-18 at VIX=11.6: every
    # candidate that cycle logged "VIX=11.6 too low ... Not worth selling
    # spreads." LOW_VOL is now correctly empty -- no currently-registered
    # strategy has a real edge in a genuinely quiet market.
    assert STRATEGY_CONDOR not in REGIME_STRATEGY_MAP["LOW_VOL"]
    assert STRATEGY_SPREAD not in REGIME_STRATEGY_MAP["LOW_VOL"]
    assert REGIME_STRATEGY_MAP["LOW_VOL"] == []


def test_range_bound_is_the_only_regime_iron_condor_can_actually_trade_in():
    # RANGE_BOUND (vix >= 12, ATR% low) is the one regime where both the
    # regime gate and iron_condor_v1's own vix_allows_selling() gate can
    # pass simultaneously.
    assert STRATEGY_CONDOR in REGIME_STRATEGY_MAP["RANGE_BOUND"]
    for regime, strategies in REGIME_STRATEGY_MAP.items():
        if regime == "RANGE_BOUND":
            continue
        assert STRATEGY_CONDOR not in strategies, (
            f"iron_condor_v1 should not be regime-eligible in {regime} -- "
            "either its own gates or its defined-risk-in-a-move thesis rules it out"
        )


# ── momentum_v1 restored to TRENDING-only (2026-10-22, data-driven) ─────────
# 54-trade review found 85% of momentum_v1's volume (46/54) was entering
# during RANGE_BOUND -- a regime this trend-continuation strategy was never
# originally eligible for, accounting for the bulk of its loss. Unlike the
# still-loosened spread/EMA mapping (deliberately left alone), this one
# change was approved and applied -- not skipped. (iron_condor_v1's own
# matching restriction followed the next day -- see the TRENDING-only
# block below.)

def test_momentum_is_trending_only_again():
    assert STRATEGY_MOMENTUM in REGIME_STRATEGY_MAP["TRENDING"]
    for regime, strategies in REGIME_STRATEGY_MAP.items():
        if regime == "TRENDING":
            continue
        assert STRATEGY_MOMENTUM not in strategies, (
            f"momentum_v1 should not be regime-eligible in {regime} -- "
            "a trend-continuation thesis needs an actual trend"
        )


def test_momentum_and_condor_removal_do_not_disturb_ema_and_spreads_still_loosened_map():
    # ema_crossover_v1/credit_spread_v1's own (still-experimental) regime
    # eligibility must be exactly what it was before either restriction --
    # only momentum_v1's and iron_condor_v1's entries were touched.
    # credit_spread_v1/LOW_VOL is the one exception, covered separately
    # below (removed 2026-10-29 for an unrelated reason -- the restored
    # vix_allows_selling() floor, not a disturbance from this fix).
    assert STRATEGY_EMA in REGIME_STRATEGY_MAP["RANGE_BOUND"]
    assert STRATEGY_EMA in REGIME_STRATEGY_MAP["VOLATILE"]
    assert STRATEGY_EMA in REGIME_STRATEGY_MAP["LOW_VOL"]
    assert STRATEGY_SPREAD in REGIME_STRATEGY_MAP["RANGE_BOUND"]
    assert STRATEGY_SPREAD in REGIME_STRATEGY_MAP["VOLATILE"]


def test_credit_spread_removed_from_low_vol_again_after_vix_floor_restored():
    # RESTORED 2026-10-29 (user-prompted review): direct consequence of
    # restoring vix_allows_selling()'s floor to 12.0 the same day --
    # credit_spread_v1's own entry gate structurally can never pass while
    # LOW_VOL (VIX < 12 by definition), so listing it eligible here would
    # reintroduce the exact 2026-09-18 live incident this test class exists
    # to prevent. ema_crossover_v1 stays -- it has no VIX-floor dependency,
    # loosened or not.
    assert STRATEGY_SPREAD not in REGIME_STRATEGY_MAP["LOW_VOL"]
    assert STRATEGY_EMA in REGIME_STRATEGY_MAP["LOW_VOL"]


# ── iron_condor_v1 restored to RANGE_BOUND-only (2026-10-23, data-driven) ───
# Full-week review: 5 of 8 closes exited via "Regime shift: TRENDING
# post-entry" -- all losses, -Rs16,607 combined, swamping the only
# profitable exit type all week (+Rs1,616 net). Same fix as momentum_v1's,
# one day later -- approved and applied, not skipped.

def test_condor_is_range_bound_only_again():
    assert STRATEGY_CONDOR in REGIME_STRATEGY_MAP["RANGE_BOUND"]
    for regime, strategies in REGIME_STRATEGY_MAP.items():
        if regime == "RANGE_BOUND":
            continue
        assert STRATEGY_CONDOR not in strategies, (
            f"iron_condor_v1 should not be regime-eligible in {regime} -- "
            "a market-neutral, range-betting structure needs an actual range"
        )


def test_hysteresis_low_vix_alone_does_not_exit_trending():
    # ATR% between the exit (lower) and enter (higher) thresholds, already
    # TRENDING: a VIX dip alone must NOT kick it back out while ATR% is still
    # above the exit threshold -- this was a real gap (VIX<12 checked before
    # the hysteresis-adjusted ATR% check).
    mid_atr = (ATR_TREND_EXIT_THRESHOLD + ATR_TREND_THRESHOLD) / 2
    assert MRD._classify(vix=11.5, atr_pct=mid_atr, ema_spread_pct=0.3, prev_regime="TRENDING") == "TRENDING"
    # Same ATR%, but from a non-TRENDING state (higher enter threshold applies,
    # no head start) -> not yet TRENDING; low VIX + non-trending -> LOW_VOL.
    assert MRD._classify(vix=11.5, atr_pct=mid_atr, ema_spread_pct=0.3, prev_regime=None) == "LOW_VOL"


def test_volatile_regime_includes_ema_crash_catching_excludes_momentum():
    assert STRATEGY_EMA in REGIME_STRATEGY_MAP["VOLATILE"]
    assert STRATEGY_SPREAD in REGIME_STRATEGY_MAP["VOLATILE"]
    # Iron condor wings still blow through in a panic -- deliberately excluded.
    assert STRATEGY_CONDOR not in REGIME_STRATEGY_MAP["VOLATILE"]
    # Fixed 2026-08-21 (external review, round 2): momentum_v1 was ALSO
    # enabled here until this fix -- removed because a trend-continuation
    # thesis is a specifically bad fit for a regime defined by imminent
    # violent reversal, regardless of the PE-only/tightened-exit guardrails
    # that still justify keeping EMA crossover active. See
    # regime_detector.py's REGIME_STRATEGY_MAP comment for the full reasoning.
    assert STRATEGY_MOMENTUM not in REGIME_STRATEGY_MAP["VOLATILE"]
    assert STRATEGY_MOMENTUM in REGIME_STRATEGY_MAP["TRENDING"]


# ── enforce_regime_switching() vs. StrategyMonitor auto-kill race ──────────
# Live incident, 2026-08-28: enforce_regime_switching()'s resume branch only
# ever checked is_active/should_be_active, with no regard for WHY a strategy
# was currently paused. A StrategyMonitor auto-kill (ema_crossover_v1,
# rolling PF 0.063 -- essentially all losing trades) got undone by this every
# single cycle the regime happened to still allow the strategy, since
# evaluate_all() (which re-pauses it) and enforce_regime_switching() (which
# then immediately resumed it) both run before the entry-signal loop each
# cycle -- confirmed live via logs: pause/resume fired every ~60s for 90+
# consecutive minutes, meaning the strategy was actually active by the time
# new entries were evaluated every single cycle, completely defeating the
# circuit breaker rather than just flapping cosmetically in the health API.

class _FakeStrategy(StrategyBase):
    def initialize(self):
        pass

    def generate_signal(self, data):
        return None

    def manage_position(self, p, c):
        return None

    def shutdown(self):
        pass


class _FakeRedisRegime:
    def __init__(self, regime: str):
        self._regime = regime

    async def get(self, key):
        return json.dumps({"regime": self._regime})


def _register(sid: str, is_active: bool, paused_by=None):
    inst = _FakeStrategy(sid, {})
    inst.is_active = is_active
    inst.paused_by = paused_by
    StrategyRegistry._active_instances[sid] = inst
    return inst


@pytest.mark.asyncio
async def test_regime_switching_resumes_a_strategy_it_paused_for_regime_reasons():
    sid = "ema_crossover_v1"
    _register(sid, is_active=False, paused_by="regime")
    try:
        detector = MRD(_FakeRedisRegime("TRENDING"))
        await detector.enforce_regime_switching()
        assert StrategyRegistry._active_instances[sid].is_active is True
    finally:
        del StrategyRegistry._active_instances[sid]


@pytest.mark.asyncio
async def test_regime_switching_does_not_resume_a_monitor_paused_strategy():
    """The exact live bug: a strategy paused by StrategyMonitor for real
    poor performance must NOT be resumed just because the regime allows it."""
    sid = "ema_crossover_v1"
    _register(sid, is_active=False, paused_by="monitor")
    try:
        detector = MRD(_FakeRedisRegime("TRENDING"))
        await detector.enforce_regime_switching()
        assert StrategyRegistry._active_instances[sid].is_active is False, (
            "a performance-based auto-kill must survive a regime that would "
            "otherwise allow the strategy -- it needs an explicit manual resume"
        )
    finally:
        del StrategyRegistry._active_instances[sid]


@pytest.mark.asyncio
async def test_regime_switching_does_not_resume_a_manually_paused_strategy():
    sid = "ema_crossover_v1"
    _register(sid, is_active=False, paused_by="manual")
    try:
        detector = MRD(_FakeRedisRegime("TRENDING"))
        await detector.enforce_regime_switching()
        assert StrategyRegistry._active_instances[sid].is_active is False
    finally:
        del StrategyRegistry._active_instances[sid]


@pytest.mark.asyncio
async def test_regime_switching_still_pauses_a_regime_ineligible_strategy(monkeypatch):
    """Guard against over-fixing -- the PAUSE side (unaffected by this fix)
    must still work regardless of paused_by.

    EXPERIMENT (2026-10-08, explicit user instruction): the real
    REGIME_STRATEGY_MAP now lists every strategy under every regime, so
    there's no longer a naturally-excluded case to test against with the
    production map. Monkeypatches a reduced map for this test only so the
    pause MECHANISM itself (not the current regime-fit design decisions,
    which are deliberately suspended) still gets verified. Safe to drop the
    monkeypatch and go back to the bare production-map version after
    reviewing case-by-case losses."""
    import src.market_data.regime_detector as regime_detector_module
    monkeypatch.setattr(
        regime_detector_module, "REGIME_STRATEGY_MAP",
        {"TRENDING": [STRATEGY_EMA, STRATEGY_SPREAD, STRATEGY_MOMENTUM]},  # excludes iron_condor_v1
    )
    sid = "iron_condor_v1"
    _register(sid, is_active=True, paused_by=None)
    try:
        detector = MRD(_FakeRedisRegime("TRENDING"))
        await detector.enforce_regime_switching()
        inst = StrategyRegistry._active_instances[sid]
        assert inst.is_active is False
        assert inst.paused_by == "regime"
    finally:
        del StrategyRegistry._active_instances[sid]


# ── get_cached_regime()/enforce_regime_switching(): fail closed on unknown ──
# Fixed 2026-09-03 (external review): get_cached_regime() used to default to
# "RANGE_BOUND" on a Redis miss/error -- silently turning "we don't know the
# regime" into "we know it's RANGE_BOUND", the specific regime that
# auto-permits iron_condor_v1/credit_spread_v1 entries with zero real basis.

class _FakeRedisMissing:
    async def get(self, key):
        return None


class _FakeRedisBroken:
    async def get(self, key):
        raise ConnectionError("redis unavailable")


@pytest.mark.asyncio
async def test_get_cached_regime_returns_none_on_missing_key():
    detector = MRD(_FakeRedisMissing())
    assert await detector.get_cached_regime() is None


@pytest.mark.asyncio
async def test_get_cached_regime_returns_none_on_redis_error():
    detector = MRD(_FakeRedisBroken())
    assert await detector.get_cached_regime() is None


@pytest.mark.asyncio
async def test_get_cached_regime_still_returns_real_value_when_cached():
    detector = MRD(_FakeRedisRegime("VOLATILE"))
    assert await detector.get_cached_regime() == "VOLATILE"


# ── get_cached_market_direction() (2026-10-01, RANGE exception experiment) ──

class _FakeRedisRegimeWithDirection:
    def __init__(self, regime: str, market_direction: str):
        self._regime = regime
        self._direction = market_direction

    async def get(self, key):
        return json.dumps({"regime": self._regime, "market_direction": self._direction})


@pytest.mark.asyncio
async def test_get_cached_market_direction_returns_none_on_missing_key():
    detector = MRD(_FakeRedisMissing())
    assert await detector.get_cached_market_direction() is None


@pytest.mark.asyncio
async def test_get_cached_market_direction_returns_none_on_redis_error():
    detector = MRD(_FakeRedisBroken())
    assert await detector.get_cached_market_direction() is None


@pytest.mark.asyncio
async def test_get_cached_market_direction_returns_real_value_when_cached():
    detector = MRD(_FakeRedisRegimeWithDirection("RANGE_BOUND", "BEARISH"))
    assert await detector.get_cached_market_direction() == "BEARISH"


@pytest.mark.asyncio
async def test_enforce_regime_switching_skips_enforcement_when_regime_unknown():
    """The exact live risk: a total outage/blip must not silently auto-permit
    iron_condor_v1/credit_spread_v1 by defaulting to RANGE_BOUND."""
    sid = "iron_condor_v1"
    _register(sid, is_active=False, paused_by="regime")
    try:
        detector = MRD(_FakeRedisMissing())
        await detector.enforce_regime_switching()
        assert StrategyRegistry._active_instances[sid].is_active is False, (
            "must not resume on unknown regime -- no real basis for it"
        )
    finally:
        del StrategyRegistry._active_instances[sid]


@pytest.mark.asyncio
async def test_enforce_regime_switching_does_not_pause_anything_when_regime_unknown():
    sid = "credit_spread_v1"
    _register(sid, is_active=True, paused_by=None)
    try:
        detector = MRD(_FakeRedisBroken())
        await detector.enforce_regime_switching()
        assert StrategyRegistry._active_instances[sid].is_active is True, (
            "must not pause on unknown regime either -- skip enforcement entirely"
        )
    finally:
        del StrategyRegistry._active_instances[sid]


def test_pause_strategy_records_source_and_defaults_to_manual():
    sid = "credit_spread_v1"
    _register(sid, is_active=True)
    try:
        StrategyRegistry.pause_strategy(sid, reason="test")
        assert StrategyRegistry._active_instances[sid].paused_by == "manual"
    finally:
        del StrategyRegistry._active_instances[sid]


def test_resume_strategy_clears_paused_by():
    sid = "momentum_v1"
    _register(sid, is_active=False, paused_by="monitor")
    try:
        StrategyRegistry.resume_strategy(sid)
        inst = StrategyRegistry._active_instances[sid]
        assert inst.is_active is True
        assert inst.paused_by is None
    finally:
        del StrategyRegistry._active_instances[sid]


# ── _get_vix(): no more ATR%-as-VIX fallback ────────────────────────────────
# Live incident, 2026-08-28: confirmed via production logs that real VIX
# (~11 for most of the session) went stale in Redis for an extended stretch,
# and _get_vix() silently substituted the day's ATR% (~1.5-2.0) as if it
# WERE the VIX, based on a "roughly 1:1 comparable" assumption the same
# day's real data disproves outright. VIX is an annualized volatility
# measure; a raw daily ATR% is not comparable on any simple 1:1 basis.

class _FakeRedisGetOnly:
    def __init__(self, values: dict):
        self._values = values

    async def get(self, key):
        return self._values.get(key)


@pytest.mark.asyncio
async def test_get_vix_returns_real_cached_value_when_present():
    # Fixed 2026-09-15: _get_vix() now returns (vix, is_real) so detect()
    # can tell a genuine reading apart from the 15.0 fallback guess -- see
    # detect()'s UNKNOWN-regime fix.
    detector = MRD(_FakeRedisGetOnly({"market:india_vix": "11.2"}))
    assert await detector._get_vix() == (11.2, True)


@pytest.mark.asyncio
async def test_get_vix_falls_back_to_15_not_atr_pct_when_cache_empty():
    """The exact live scenario: VIX cache empty, but market:trend_stats has
    a real, very different ATR% (1.8) sitting right there -- must NOT be
    used as a VIX substitute."""
    detector = MRD(_FakeRedisGetOnly({
        "market:trend_stats": json.dumps({"n_symbols": 132, "avg_atr_pct_daily": 1.8}),
    }))
    assert await detector._get_vix() == (15.0, False)


@pytest.mark.asyncio
async def test_get_vix_falls_back_to_15_when_nothing_available():
    detector = MRD(_FakeRedisGetOnly({}))
    assert await detector._get_vix() == (15.0, False)


@pytest.mark.asyncio
async def test_get_vix_fallback_logs_a_warning(caplog):
    detector = MRD(_FakeRedisGetOnly({}))
    with caplog.at_level("WARNING"):
        await detector._get_vix()
    assert any("India VIX unavailable" in r.message for r in caplog.records)


# ── detect(): UNKNOWN regime instead of a fabricated RANGE_BOUND ───────────
#
# Fixed 2026-09-15 (external review): detect() used to classify against
# fabricated default indicator values (vix=15.0, atr_pct=1.0, ema_spread=
# 0.15) whenever real VIX and/or market:trend_stats were missing, always
# producing a real-looking regime -- almost always RANGE_BOUND, the one
# regime that auto-permits credit_spread_v1/iron_condor_v1 entries. This is
# distinct from the already-fixed get_cached_regime() (only protects
# against Redis itself being unreachable) -- detect() always wrote SOME
# regime to Redis, so a later get_cached_regime() read it back as real.

class _FakeRedisFull:
    """Minimal dict-backed fake supporting both get and set, for testing
    detect()'s full read-classify-write cycle."""
    def __init__(self, values: dict = None):
        self.store = dict(values or {})

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value):
        self.store[key] = value


@pytest.mark.asyncio
async def test_detect_publishes_unknown_when_both_vix_and_nifty_inputs_missing():
    detector = MRD(_FakeRedisFull({}))
    regime = await detector.detect()
    assert regime == "UNKNOWN"
    published = json.loads(detector._redis.store["market:regime"])
    assert published["regime"] == "UNKNOWN"


@pytest.mark.asyncio
async def test_detect_publishes_unknown_when_only_nifty_inputs_missing():
    # Real VIX present, but market:nifty_regime_inputs absent (e.g.
    # refresh_nifty_regime_inputs() hasn't completed its first cycle yet
    # this session, or the NIFTY token failed to resolve) -- still not
    # enough to classify confidently.
    detector = MRD(_FakeRedisFull({"market:india_vix": "13.5"}))
    regime = await detector.detect()
    assert regime == "UNKNOWN"


@pytest.mark.asyncio
async def test_detect_publishes_unknown_when_only_vix_missing():
    detector = MRD(_FakeRedisFull({
        "market:nifty_regime_inputs": json.dumps({"atr_pct_daily": 1.8, "ema_spread_pct": 0.3}),
    }))
    regime = await detector.detect()
    assert regime == "UNKNOWN"


@pytest.mark.asyncio
async def test_detect_classifies_normally_when_both_real_inputs_present():
    # Fixed 2026-09-15: ATR%/EMA-spread% now come from
    # market:nifty_regime_inputs (real NIFTY 50 index data), not
    # market:trend_stats (the old 40-stock cross-sectional average proxy).
    detector = MRD(_FakeRedisFull({
        "market:india_vix": "13.5",
        "market:nifty_regime_inputs": json.dumps({"atr_pct_daily": 1.8, "ema_spread_pct": 0.3}),
    }))
    regime = await detector.detect()
    assert regime == "TRENDING"  # real ATR% above threshold


@pytest.mark.asyncio
async def test_unknown_regime_still_pauses_a_strategy_not_eligible_in_every_real_regime():
    # Fixed 2026-12-09: enforce_regime_switching() now special-cases UNKNOWN
    # (see its own matching comment) -- credit_spread_v1 is NOT listed under
    # every one of REGIME_STRATEGY_MAP's real regime keys (missing from
    # LOW_VOL), so it must still correctly pause here, same as before this
    # fix.
    sid = "credit_spread_v1"
    _register(sid, is_active=True, paused_by=None)
    try:
        detector = MRD(_FakeRedisRegime("UNKNOWN"))
        await detector.enforce_regime_switching()
        inst = StrategyRegistry._active_instances[sid]
        assert inst.is_active is False
        assert inst.paused_by == "regime"
    finally:
        del StrategyRegistry._active_instances[sid]


@pytest.mark.asyncio
async def test_unknown_regime_does_not_pause_a_strategy_eligible_in_every_real_regime():
    # Fixed 2026-12-09 (live incident, user asked "why no trades on
    # indices?"): a strategy listed under EVERY one of REGIME_STRATEGY_MAP's
    # real regime keys (currently only ema_crossover_v1) gains nothing from
    # being paused on UNKNOWN -- there's no real regime it would have been
    # excluded from anyway -- while on_pause() destructively clears every
    # symbol's in-progress multi-bar entry confirmation. Confirmed live: 4
    # occurrences in 5 days, each wiping dozens of pending candidates
    # (including NIFTY/BANKNIFTY) on a ~60s data-availability blip.
    sid = "ema_crossover_v1"
    _register(sid, is_active=True, paused_by=None)
    try:
        detector = MRD(_FakeRedisRegime("UNKNOWN"))
        await detector.enforce_regime_switching()
        inst = StrategyRegistry._active_instances[sid]
        assert inst.is_active is True
    finally:
        del StrategyRegistry._active_instances[sid]


# ── market_direction propagates through detect()'s published payload ───────
# 2026-09-16, external review round 2: "NIFTY regime uses direction" --
# atr_pct/ema_spread alone can't distinguish TRENDING+BULLISH from
# TRENDING+BEARISH. Classification (_classify()) is intentionally
# unchanged; this is an additive field on the payload only.

@pytest.mark.asyncio
async def test_detect_propagates_market_direction_into_the_regime_payload():
    detector = MRD(_FakeRedisFull({
        "market:india_vix": "13.5",
        "market:nifty_regime_inputs": json.dumps({
            "atr_pct_daily": 1.8, "ema_spread_pct": 0.3, "market_direction": "BEARISH",
        }),
    }))
    regime = await detector.detect()
    assert regime == "TRENDING"
    published = json.loads(detector._redis.store["market:regime"])
    assert published["market_direction"] == "BEARISH"


@pytest.mark.asyncio
async def test_detect_market_direction_defaults_to_unknown_when_nifty_inputs_lack_it():
    detector = MRD(_FakeRedisFull({
        "market:india_vix": "13.5",
        "market:nifty_regime_inputs": json.dumps({"atr_pct_daily": 1.8, "ema_spread_pct": 0.3}),
    }))
    await detector.detect()
    published = json.loads(detector._redis.store["market:regime"])
    assert published["market_direction"] == "UNKNOWN"
