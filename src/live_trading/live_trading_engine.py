import asyncio
import json
import logging
import time
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from src.brokers.base import AbstractBroker
from src.core.config import settings
from src.core.constants import (
    FIVE_MIN_ATR_DAILY_SCALE,
    FNO_SECTORS,
    FNO_SYMBOLS,
    INDEX_FNO_SYMBOLS,
    MAX_SECTOR_POSITIONS,
    REDIS_LOT_SIZE_PREFIX,
    REDIS_TICK_PREFIX,
    REDIS_TOP_SYMBOLS_CREDIT_SPREAD,
    REDIS_TOP_SYMBOLS_IRON_CONDOR,
    REDIS_TOP_SYMBOLS_EMA_BULL,
    REDIS_TOP_SYMBOLS_EMA_BEAR,
    REDIS_TOP_SYMBOLS_MOMENTUM_BULL,
    REDIS_TOP_SYMBOLS_MOMENTUM_BEAR,
    STRATEGY_LOT_MULTIPLIER,
    WEEKLY_EXPIRY_INDEX_SYMBOLS,
)
from src.core.enums import SignalType, TradingMode
from src.core.utils import (
    build_option_symbol,
    build_weekly_option_symbol,
    estimate_option_premium,
    get_atm_strike,
    get_entry_expiry,
    get_near_month_expiry,
    get_near_weekly_expiry,
    get_weekly_entry_expiry,
    is_market_open,
    is_square_off_time,
    now_ist,
)
from src.orders.order_manager import OrderManager
from src.portfolio.portfolio_manager import PortfolioManager
from src.risk.risk_manager import RiskManager
from src.risk.strategy_monitor import StrategyMonitor
from src.risk.portfolio_analyzer import PortfolioAnalyzer
from src.market_data.regime_detector import MarketRegimeDetector
from src.market_data.rs_ranker import RSRanker
from src.strategies.base import StrategyRegistry

logger = logging.getLogger(__name__)

# INDEX_FNO_SYMBOLS included (2026-11-11) so _get_underlying_from_contract()
# can recognize NIFTY/BANKNIFTY option tradingsymbols too -- without this, a
# position on either would resolve to no underlying at all.
_FNO_SYMBOLS_BY_LEN = sorted(FNO_SYMBOLS + INDEX_FNO_SYMBOLS, key=len, reverse=True)

# atr_to_annualised_vol() assumes daily ATR — see FIVE_MIN_ATR_DAILY_SCALE in
# core/constants.py for why 5-min ATR must be scaled before use here. Without this
# correction, sigma ≈ 4% when true annualised vol is ≈ 28%, causing find_delta_strike()
# to place short strikes only ~1% OTM instead of ~5-6% OTM.
_5MIN_ATR_SCALE: float = FIVE_MIN_ATR_DAILY_SCALE

_REDIS_ACTIVE_SPREADS  = "engine:active_spreads"
_REDIS_ACTIVE_CONDORS  = "engine:active_condors"
_REDIS_SINGLE_LEG_JRNL = "engine:single_leg_journals"
_REDIS_PENDING_SINGLE_LEG_EXITS = "engine:pending_single_leg_exit_orders"
_REDIS_EXITED_TODAY    = "engine:exited_today"
_REDIS_PROFIT_CLOSED   = "engine:profit_closed_today"
_REDIS_ORDER_COUNT     = "engine:order_count"
_REDIS_EMA_STATE       = "engine:ema_crossover_state"
_REDIS_MOMENTUM_STATE  = "engine:momentum_state"
_REDIS_PEAK_PREMIUMS   = "engine:peak_premiums"
_REDIS_PEAK_PROFITS    = "engine:peak_profits"
_REDIS_LAST_SIGNAL     = "engine:last_signal_date"

# Fixed 2026-09-15 (external review, "SignalDecisionTrace" recommendation):
# canonical ordering across BOTH the single-leg (_process_signal) and
# spread/condor (_process_credit_spread/_process_iron_condor) gate
# pipelines, used by _record_signal_trace() to infer the LAST gate a
# specific (strategy, symbol) candidate reached this cycle, by diffing
# _signal_gate_stats before/after one _process_signal() call rather than
# threading a trace object through every early-return branch of those
# already carefully-hardened live entry-gate functions. Each pipeline is
# strictly linear on its own (a candidate can only reach gate N after
# passing gate N-1), and the two pipelines never share a strategy, so a
# single merged order that respects each pipeline's own real sequence is
# sufficient -- see SignalDecisionTrace's model docstring for the full
# reasoning and its accepted limitation (stage, not exact numeric reason).
_CANONICAL_GATE_ORDER = [
    "signal_generated",                                              # single-leg only
    "dte_passed",                                                    # shared, first gate both pipelines
    "lot_size_passed", "vix_passed", "iv_rank_passed", "direction_passed",  # spread/condor only
    "rvol_passed",                                                   # single-leg only
    "adx_passed",                                                    # shared name, different position per pipeline
    "event_calendar_passed",                                         # spread/condor only
    "rs_passed", "mtf_passed", "lot_passed",                         # single-leg only
    "contract_resolved",                                             # shared
    "option_quality_passed",                                         # shared, added 2026-09-16 (single-leg), extended to spread/condor 2026-10-01
    "margin_passed",                                                 # spread/condor only
    "trade_placed",                                                  # shared, terminal
]


def _pending_exits(engine) -> Dict[str, int]:
    """
    Lazily-initializing accessor for engine._pending_single_leg_exit_orders
    -- real LiveTradingEngine instances always set it in __init__, but many
    test doubles across this codebase (_FakeEngine and similar minimal
    duck-typed stand-ins that bind individual unbound methods rather than
    subclassing) only declare the specific attributes their own test needs.
    A plain module-level function (not a method) so it works regardless of
    which class `engine` actually is -- calling it as _pending_exits(self)
    would fail to resolve on a stand-in class that was never given that
    method, the same way a genuinely new engine method wouldn't be.
    """
    d = getattr(engine, "_pending_single_leg_exit_orders", None)
    if d is None:
        d = {}
        engine._pending_single_leg_exit_orders = d
    return d


class LiveTradingEngine:
    """
    Central trading engine.

    Orchestrates: strategies → IV/VIX check → risk → orders → broker → portfolio
    Driven by APScheduler (core/scheduler.py). Supports paper and live mode.
    """

    def __init__(
        self,
        broker: AbstractBroker,
        risk_manager: RiskManager,
        order_manager: OrderManager,
        portfolio_manager: PortfolioManager,
        notifier: Any = None,
        strategy_monitor: Optional[StrategyMonitor] = None,
        portfolio_analyzer: Optional[PortfolioAnalyzer] = None,
        regime_detector: Optional[MarketRegimeDetector] = None,
        rs_ranker: Optional[RSRanker] = None,
    ):
        self.broker             = broker
        self.risk_manager       = risk_manager
        self.order_manager      = order_manager
        self.portfolio_manager  = portfolio_manager
        self.notifier           = notifier
        self.strategy_monitor   = strategy_monitor
        self.portfolio_analyzer = portfolio_analyzer
        self.regime_detector    = regime_detector
        self.rs_ranker          = rs_ranker
        self.mode              = TradingMode(settings.TRADING_MODE)
        self.is_running        = False
        self._symbols: List[str] = []
        self._today_order_count: int = 0
        self._max_daily_orders: int  = getattr(settings, "MAX_DAILY_ORDERS", 30)
        # Max simultaneous open EMA Crossover (single-leg, intraday) positions across all
        # symbols. Blocks a 3rd entry while 1-2 are already open; independent of the
        # per-symbol duplicate check and the portfolio-wide daily order count.
        # EXPERIMENT (2026-10-08, explicit user instruction): raised 2 -> 6.
        # Discovered live: this cap is SHARED across ema_crossover_v1 and
        # momentum_v1 (see _single_leg_journals usage below), so once
        # ema_crossover_v1 filled both slots, momentum_v1's TITAN signal
        # confirmed cleanly ("pullback+breakout confirmed -- firing") and
        # was rejected purely on this cap -- not on any of the signal-
        # quality gates loosened in be759a7. Directly blocked the "see
        # trades across all strategies" goal, not just a tunable threshold.
        # Restore 2 after reviewing case-by-case losses.
        self._max_concurrent_intraday: int = getattr(settings, "MAX_CONCURRENT_INTRADAY", 6)
        self._peak_premiums:   Dict[str, float] = {}
        # Fixed 2026-09-10 (user request): peak PROFIT in rupees per
        # single-leg position, tracked ONLY once that position's profit has
        # crossed PROFIT_BOOKING_ACTIVATION_RS at least once -- see
        # _check_open_option_exits()'s update logic and momentum.py/
        # ema_crossover.py's manage_position() for the exit check that
        # consumes it. Distinct from _peak_premiums (peak option PRICE,
        # unconditional, feeds the existing pct-based trailing stop) -- this
        # is peak ABSOLUTE RUPEE PROFIT, gated behind an activation floor,
        # feeding an ADDITIONAL, independent exit check alongside the
        # existing trailing/breakeven logic (not a replacement for it).
        self._peak_profits:    Dict[str, float] = {}
        # Once a single-leg position's absolute profit (Rs) first reaches
        # this, its peak profit starts being tracked (see above) and the
        # additional 35%-give-back-from-peak exit becomes active for it.
        self._PROFIT_BOOKING_ACTIVATION_RS: float = getattr(settings, "PROFIT_BOOKING_ACTIVATION_RS", 700.0)
        self._PROFIT_BOOKING_GIVEBACK_PCT:  float = getattr(settings, "PROFIT_BOOKING_GIVEBACK_PCT", 0.35)
        self._active_spreads:       Dict[str, Dict[str, Any]] = {}
        self._active_condors:       Dict[str, Dict[str, Any]] = {}
        # Fixed 2026-11-16 (live incident): was a plain set of bare symbol
        # strings, shared across ALL 4 strategies -- iron_condor_v1's own
        # sector-concentration rejection on RELIANCE added "RELIANCE" here
        # to stop ITSELF retrying every cycle, but that ALSO silently
        # blocked ema_crossover_v1's own, completely unrelated, genuinely
        # confirmed BUY signal on RELIANCE later the same day ("already
        # exited today, no re-entry" on a symbol ema_crossover_v1 never
        # exited at all). Now keyed by (strategy_name, symbol) tuples so a
        # rejection/adverse-exit only blocks re-entry for the SAME strategy
        # that triggered it -- two strategies trading the same underlying
        # are economically independent positions, not one shared slot.
        self._exited_today:         set = set()   # {(strategy_name, symbol)} -- adverse exits/risk-rejections today, blocks same-day re-entry for THAT strategy only
        self._profit_closed_today:  set = set()   # profit exits today — allows re-entry with lower DTE floor
        # is_square_off_time() is true for the whole 15:20-15:30 window, and
        # run_signal_cycle() calls _square_off_all() every minute in that window —
        # this stops the EOD/expiry notification from being re-sent on every cycle.
        self._eod_notified_today:  bool = False
        # Maps option contract → {journal_id, underlying, strategy_name}
        # so _check_open_option_exits can write the exit to trade_journal.
        self._single_leg_journals:  Dict[str, Dict[str, Any]] = {}
        # Maps option contract -> order id, for a single-leg exit order
        # (_execute_single_leg_exit / reversal exit / exit-on-signal / EOD
        # square-off) whose broker outcome is still PENDING_VERIFICATION.
        # Fixed 2026-08-21 (deep review): every single-leg exit call site
        # used to treat PENDING_VERIFICATION the same as a successful close.
        # Checked/set via _resolve_pending_exit_order() -- see its docstring
        # for why a naive resubmit on the next cycle risks a duplicate
        # closing order at the broker. Kept as its own dict (not nested
        # inside _single_leg_journals) because a reversal exit can close a
        # legacy position with no journal entry at all.
        self._pending_single_leg_exit_orders: Dict[str, int] = {}
        # strategy_id -> ISO date of the last non-HOLD signal it generated.
        # Fed to _check_signal_staleness() (component review, 2026-08-20) --
        # catches the same failure signature as the 2026-07-27..07-29
        # DTE-window incident (a silent logic bug in generate_signal() that
        # blocked every entry for 3 full trading days with nothing watching).
        self._last_signal_date:     Dict[str, str] = {}
        # EXPERIMENT (2026-11-20, data-driven): a regime-paused strategy's
        # generate_signal() keeps running every cycle (see the 2026-09-03 fix
        # comment below) and can genuinely CONFIRM a fresh BUY/SELL while
        # still paused -- confirmed live 2026-11-11: momentum_v1's pullback+
        # breakout model (multi-bar confirmation, can take many minutes)
        # fully tracked and confirmed ~20 real setups (CANBK, TRENT, RADICO,
        # etc.) during a single sustained RANGE_BOUND stretch, every one
        # discarded as a mere "paused signal" observation -- not a setup
        # interrupted mid-confirmation by the pause (on_pause() already
        # wipes in-flight tracking at the pause transition), but a brand-new
        # one fully built AND confirmed entirely while already paused. Keyed
        # by (strategy_name, symbol); holds at most the latest confirmed-
        # while-paused signal per key, consumed (popped) the first time this
        # strategy is active again for that symbol, whether or not it's
        # still fresh enough to act on -- see its matching comment in
        # _process_signal(). In-memory only, not persisted across restarts
        # -- deliberately low-stakes (a restart mid-grace-window loses at
        # most one replay opportunity, same cost as the status quo).
        self._paused_confirmed_signals: Dict[tuple, Dict[str, Any]] = {}
        # Fixed 2026-08-21 (external review of ema_crossover_v1, section 20
        # -- "signal audit"): per-strategy, per-gate counters showing how
        # many candidate signals reached each entry gate in _process_signal
        # and how many passed it -- exactly the diagnostic the review
        # argued was needed before guessing at threshold changes ("Gate
        # Signals reached / Passed" table). In-memory only (resets on
        # restart) -- a lightweight diagnostic, not a persistent audit
        # trail; see get_signal_audit_report().
        self._signal_gate_stats: Dict[str, Dict[str, int]] = {}
        # Fixed 2026-08-21 (incident: KAYNES26SEP3900CE exited at -67% instead
        # of the intended -50% hard stop, 2026-08-21 12:55-13:01, during a
        # ~6-minute Zerodha connectivity blip). Tracks, per underlying, when
        # its market data was first observed stale and whether the staleness
        # alert has already fired for the CURRENT episode -- see
        # _check_open_option_exits()'s staleness-alert block. Cleared the
        # moment fresh data returns, so a later, separate episode alerts again.
        self._stale_data_since:    Dict[str, datetime] = {}
        self._stale_data_alerted:  set = set()
        # How long a position's underlying market data may stay stale before
        # this fires a one-time notification (premium-based exits keep
        # running off the option's own quote regardless -- see
        # _check_open_option_exits(); this is purely a visibility alert so a
        # human notices a prolonged data outage well before it does real
        # damage, not a trading decision in itself).
        self._STALE_DATA_ALERT_SECONDS = 120
        # Added 2026-11-12 (live incident: ONGC's open credit_spread found
        # trading on strikes 222.5/215, neither of which is a real listed
        # NSE contract -- _resolve_contract()'s fail-closed validation is
        # only ever consulted at ENTRY time; nothing re-checks an
        # already-open position against the real-contract cache
        # afterward, so a transient cache-staleness window at entry (the
        # cache self-corrects daily, but the position it let through
        # doesn't) went unnoticed until a human spotted a stuck
        # market_price=0.0 on the dashboard. Tracks, per underlying, whether
        # this one-time alert has already fired -- unlike _stale_data_*
        # above, this never "clears" on its own (a wrong contract doesn't
        # become right again), so there is no since/duration component, just
        # a fire-once set checked each cycle in _check_spread_exits()/
        # _check_condor_exits(). Purely a visibility alert, same philosophy
        # as the staleness one: never force-closes or otherwise acts on the
        # mismatch itself, since closing a possibly-still-profitable
        # position automatically on a metadata mismatch is a bigger,
        # separate decision than just surfacing it to a human.
        self._contract_mismatch_alerted: set = set()
        self._kite = None        # attached in live mode for real quotes + VIX
        self._ltp_poller = None  # ZerodhaLTPPoller — registers active option contracts
        # Prevents concurrent exit checks from 1-min signal cycle + 10-s exit-only job (F)
        self._exit_cycle_lock: asyncio.Lock = asyncio.Lock()
        # Symbols flagged during _restore_state() for immediate close (C)
        self._close_on_first_cycle: set = set()
        # Holds references to fire-and-forget background tasks so the GC cannot
        # collect them before they complete (asyncio discards unreferenced tasks).
        self._background_tasks: set = set()
        # Fixed 2026-08-14 (external review): "broker call failed" and "broker
        # says zero positions" must never be treated the same. _safe_get_positions()
        # sets this False whenever the underlying broker.get_positions() call
        # raises, True whenever it succeeds (even with an empty result -- that's
        # a legitimate zero). run_signal_cycle() checks this immediately before
        # the entry-signal loop and skips ALL new entries for the cycle if the
        # broker's real position state is unknown, rather than silently treating
        # a fetch failure as "nothing open, safe to enter more."
        self._broker_position_state_known: bool = True
        # Fixed 2026-09-15 (external review, "broker position-state
        # visibility"): the block above is already correct/safe (confirmed
        # by the same review) -- this just makes how OFTEN it fires
        # observable. A broker API that's intermittently failing (not fully
        # down) would otherwise silently zero out new entries indefinitely
        # while every other health check still reports UP. See
        # get_position_fetch_stats().
        self._position_fetch_stats: Dict[str, int] = {
            "success": 0, "failure": 0, "entry_cycles_blocked": 0,
        }
        # Fixed 2026-09-16 (external review round 2, "make SignalDecisionTrace
        # more granular"): most-recent gate-failure detail (value/threshold/
        # reason) for the candidate _process_signal() is currently
        # evaluating -- see _process_signal()'s reset of this at the top of
        # every call for the full docstring/reasoning.
        self._last_gate_rejection: Optional[Dict[str, Any]] = None
        # Added 2026-09-16 ("Trade Quality Layer" v1 -- external review round
        # 2, Part 2): same scratch-dict pattern as _last_gate_rejection just
        # above -- populated inline by the RVOL/ADX/RS/MTF checks in
        # _process_signal() as each is actually reached, consumed by
        # _compute_trade_quality_score() after the call. See that method's
        # docstring for why this is observational-only, not a new gate.
        self._last_signal_metrics: Dict[str, Any] = {}
        # Fixed 2026-09-15 (external review, global-regime NIFTY
        # subscription): resolved once in main.py's kite provisioning (see
        # fno_universe.resolve_nifty_token()), attached here via
        # set_nifty_instrument_token() the same way attach_kite() wires in
        # the kite client itself. Used to lazily refresh
        # market:nifty_regime_inputs -- see _maybe_refresh_nifty_regime_inputs().
        self._nifty_instrument_token: Optional[int] = None

        logger.info(f"LiveTradingEngine initialised — mode: {self.mode.value.upper()}")

    # ── Setup ─────────────────────────────────────────────────────────────────

    def set_symbols(self, symbols: List[str]) -> None:
        self._symbols = symbols

    def attach_redis(self, redis_client: Any) -> None:
        self._redis = redis_client

    def attach_kite(self, kite: Any) -> None:
        """Attach a live KiteConnect instance for real option quotes + VIX."""
        self._kite = kite

    def set_nifty_instrument_token(self, token: Optional[int]) -> None:
        """Attach the resolved NIFTY 50 index instrument token (see
        fno_universe.resolve_nifty_token()) for the real global-regime feed
        -- see _maybe_refresh_nifty_regime_inputs()."""
        self._nifty_instrument_token = token

    def attach_ltp_poller(self, poller: Any) -> None:
        """Attach ZerodhaLTPPoller so the engine can register/unregister active
        option contracts for 5-second real-time tracking.

        Called after engine.start() / _restore_state(), so we immediately
        re-register any contracts restored from Redis so their prices are
        refreshed by the first LTP poll cycle.
        """
        self._ltp_poller = poller
        contracts: list = []
        for spread in self._active_spreads.values():
            for key in ("short_contract", "long_contract"):
                c = spread.get(key)
                if c:
                    contracts.append(c)
        for cond in self._active_condors.values():
            for key in ("put_short_contract", "put_long_contract",
                        "call_short_contract", "call_long_contract"):
                c = cond.get(key)
                if c:
                    contracts.append(c)
        for contract in self._single_leg_journals:
            if contract:
                contracts.append(contract)
        if contracts:
            poller.register_option_contracts(contracts)
            logger.info(
                f"LTP poller attached — re-registered {len(contracts)} contract(s) "
                f"from {len(self._active_spreads)} spread(s) + "
                f"{len(self._active_condors)} condor(s) + "
                f"{len(self._single_leg_journals)} single-leg(s) restored from Redis"
            )

    def attach_symbol_poller(self, poller: Any) -> None:
        """
        Attach the underlying-stock OHLC/indicator poller (LTPPoller -- NOT
        the option-contract price poller attach_ltp_poller() above, despite
        the similar name; that one is ZerodhaLTPPoller). Added 2026-08-20
        alongside the dynamically-recomputed active F&O universe: this lets
        the engine force-track (register_underlying()) any symbol with a
        currently open position, so a position never loses market-data
        coverage just because its symbol's liquidity later falls below the
        weekly recompute's floor. Called after engine.start() (like
        attach_ltp_poller()), so restored positions sync immediately instead
        of waiting for the next signal cycle.
        """
        self._symbol_poller = poller
        self._sync_must_track_underlyings()

    def _sync_must_track_underlyings(self) -> None:
        """
        Reconcile the OHLC poller's force-tracked (open-position) underlying
        set against whatever's actually currently open right now, rather
        than needing an incremental register/unregister call at every one of
        the ~15 entry/exit call sites scattered across this file. A single
        source of truth (this engine's own _active_spreads/_active_condors/
        _single_leg_journals), synced once per signal cycle, is far less
        likely to drift out of sync than remembering to update it everywhere
        a position opens or closes -- the same reasoning attach_ltp_poller()
        above already uses for restoring option-contract tracking.
        """
        poller = getattr(self, "_symbol_poller", None)
        if poller is None:
            return
        open_underlyings = (
            set(self._active_spreads.keys())
            | set(self._active_condors.keys())
            | {v.get("underlying") for v in self._single_leg_journals.values() if v.get("underlying")}
        )
        for symbol in open_underlyings - poller._must_track:
            poller.register_underlying(symbol)
        for symbol in poller._must_track - open_underlyings:
            poller.unregister_underlying(symbol)

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    async def start(self) -> None:
        self.is_running = True
        await self._restore_state()
        await self._restore_ema_state()
        await self._restore_momentum_state()
        # Fixed 2026-08-21 (deep review): rebuild deployed capital on every
        # restart, not only at the next 09:15 on_market_open() -- see
        # _rebuild_deployed_capital()'s docstring for why a mid-day restart
        # otherwise left the per-strategy budget check silently permitting
        # more capital deployment than intended for the rest of the session.
        await self._rebuild_deployed_capital()
        logger.info(f"Trading engine STARTED — {self.mode.value.upper()} mode")

    async def stop(self) -> None:
        self.is_running = False
        await self._persist_state()
        logger.info("Trading engine STOPPED")

    # ── Scheduler callbacks ───────────────────────────────────────────────────

    async def _rebuild_deployed_capital(self) -> None:
        """
        Rebuild per-strategy deployed capital from currently-open positions
        so the per-strategy budget check (risk layer 5) stays accurate.
        Uses max loss (width - net credit) for spreads/condors, matching
        add/release at entry/exit in _process_credit_spread /
        _process_iron_condor / _check_spread_exits / _check_condor_exits —
        not just the long/hedge legs' premium, which understates real
        capital at risk (a wide spread's long leg can cost almost the same
        regardless of width; real risk scales with width). Uses the
        real-fill basis (short_premium/long_premium), matching those same
        fixed call sites.

        Fixed 2026-08-21 (deep review): this used to run ONLY from
        on_market_open()'s fixed 09:15 IST schedule, and ONLY covered
        spreads/condors -- risk_manager._strategy_deployed is a pure
        in-memory counter with no persistence of its own, so a mid-day
        restart (after 09:15) left it at zero for the rest of the session
        for every strategy with positions already open: single-leg
        (ema_crossover_v1/momentum_v1) never had it rebuilt AT ALL, and
        spread/condor positions opened or already open before an
        intraday restart weren't covered until the NEXT calendar day's
        09:15 job. Either way, validate_trade()'s per-strategy budget check
        (layer 5) would silently permit deploying MORE capital than the
        strategy's cap intends on top of what's already at risk. Now called
        both from on_market_open() (unchanged daily behavior) and from
        start() right after state restore, so a restart at any time of day
        rebuilds an accurate counter before any new entry can be evaluated.

        Single-leg capital is rebuilt from REAL broker positions (not
        _single_leg_journals, which doesn't store the option's entry
        price/quantity) -- quantity * avg_price, matching
        order_manager.place_order()'s own add_deployed_capital() basis for
        a BUY entry.
        """
        for _sym, _s in self._active_spreads.items():
            _width = abs(_s.get("short_strike", 0) - _s.get("long_strike", 0))
            _fill_credit = _s.get("short_premium", 0) - _s.get("long_premium", 0)
            _ml = (_width - _fill_credit) * _s.get("lot_size", 0)
            if _ml > 0:
                self.risk_manager.add_deployed_capital(
                    _s.get("strategy_name", "credit_spread_v1"), _ml
                )
        for _sym, _c in self._active_condors.items():
            _put_wing  = abs(_c.get("put_short_strike", 0)  - _c.get("put_long_strike", 0))
            _call_wing = abs(_c.get("call_short_strike", 0) - _c.get("call_long_strike", 0))
            _fill_credit = (
                (_c.get("put_short_premium", 0) - _c.get("put_long_premium", 0))
                + (_c.get("call_short_premium", 0) - _c.get("call_long_premium", 0))
            )
            _ml = (max(_put_wing, _call_wing) - _fill_credit) * _c.get("lot_size", 0)
            if _ml > 0:
                self.risk_manager.add_deployed_capital(
                    _c.get("strategy_name", "iron_condor_v1"), _ml
                )

        if self._single_leg_journals:
            try:
                _positions = await self._safe_get_positions()
            except Exception as exc:
                logger.error(f"_rebuild_deployed_capital: could not fetch positions for single-leg rebuild: {exc}")
                _positions = []
            _pos_by_symbol = {p.get("symbol", ""): p for p in _positions}
            for _contract, _info in self._single_leg_journals.items():
                _pos = _pos_by_symbol.get(_contract)
                if not _pos or _pos.get("quantity", 0) == 0:
                    continue
                _strategy_name = _info.get("strategy_name")
                if not _strategy_name:
                    continue
                _qty = abs(_pos.get("quantity", 0))
                _avg_price = float(_pos.get("avg_price") or 0)
                if _qty > 0 and _avg_price > 0:
                    self.risk_manager.add_deployed_capital(_strategy_name, _qty * _avg_price)

    async def on_market_open(self) -> None:
        logger.info("Market OPEN — 09:15 IST")
        self._today_order_count = 0
        self._eod_notified_today = False
        # Fixed 2026-09-03: _signal_gate_stats (see _audit_gate()) never had
        # a daily reset -- harmless while it was purely in-memory (a
        # restart cleared it anyway), but now that it's periodically
        # persisted to gate_audit_snapshot (see
        # _flush_gate_audit_snapshot()), a long-running process would keep
        # accumulating the SAME counters across many days, making "gate
        # stuck at 0 while pool keeps growing" impossible to read for any
        # single day. Reset here so the snapshot table's counts are
        # genuinely per-trading-day.
        self._signal_gate_stats = {}
        self.risk_manager.reset_daily_state()
        await self._rebuild_deployed_capital()

        # Auto-refresh event calendar every Monday so earnings/RBI dates stay current.
        if now_ist().weekday() == 0:  # 0 = Monday
            _cal_task = asyncio.create_task(self._refresh_event_calendar())
            self._background_tasks.add(_cal_task)
            _cal_task.add_done_callback(self._background_tasks.discard)

        if self.mode == TradingMode.LIVE:
            redis = getattr(self, "_redis", None)
            if redis:
                token = await redis.get("zerodha:access_token")
                if not token:
                    logger.critical("LIVE MODE: Zerodha access token missing at market open!")
                    self.risk_manager.activate_kill_switch("Zerodha token missing at market open")
                    await self._notify(
                        "CRITICAL: Zerodha token not found in Redis at market open.\n"
                        "Kill switch activated. Re-run auth script then deactivate kill switch."
                    )

        await self._notify(
            f"Market OPEN — {self.mode.value.upper()} | "
            f"Capital: Rs{settings.INITIAL_CAPITAL:,.0f}"
        )

    async def on_market_close(self) -> None:
        logger.info("Market CLOSE — 15:30 IST")

    # Minimum minutes after 09:15 before new entries are allowed.
    # Prevents flooding all positions in the first cycle when LTPPoller
    # still holds stale end-of-day data from the previous session.
    _ENTRY_WARMUP_MINUTES: int = 15

    async def run_signal_cycle(self) -> None:
        """Called every minute by the scheduler."""
        if not self.is_running or not is_market_open():
            return

        if is_square_off_time():
            await self._square_off_all()
            return

        vix = await self._get_cached_vix()
        active_strategies = StrategyRegistry.get_active_strategies()
        if not active_strategies:
            return

        positions = await self._safe_get_positions()
        await self._refresh_risk_state(positions)

        # Cancel orders that have been pending > 5 minutes.
        # Fixed 2026-08-20 (deep review): run_signal_cycle() has no top-level
        # try/except -- an unhandled exception here (this call was just
        # substantially rewritten today: sync_orders() first, retry-and-
        # recheck on a failed cancel) used to abort the ENTIRE cycle,
        # including the exit checks immediately below, which are the most
        # safety-critical action in this method. A stale-order-expiry error
        # must not block SL/target/breach checks for every open position.
        try:
            await self.order_manager.expire_stale_orders()
        except Exception as exc:
            logger.error(f"expire_stale_orders() failed — continuing with exit checks: {exc}")

        # Exit checks — lock prevents interleaving with the 10-second exit-only job (F)
        async with self._exit_cycle_lock:
            await self._check_spread_exits(active_strategies)
            await self._check_condor_exits(active_strategies)

        # Fixed 2026-08-21 (deep review): re-fetch positions HERE, after the
        # spread/condor exits above may have closed a structure and removed
        # its long leg from _active_spreads/_active_condors tracking, and
        # BEFORE _check_open_option_exits() below. That function's "already
        # managed elsewhere, skip" set is built fresh from the (now-updated)
        # tracking dicts, but used to be handed the STALE pre-exit
        # `positions` snapshot from the top of this cycle -- which still
        # showed a just-closed long leg's pre-close quantity and entry
        # price. That stale leg then fell through to ordinary single-leg
        # exit logic (a hard-stop meant for a genuinely open long option)
        # and could fire a real SELL against a contract already flat at the
        # broker -- opening an unintended naked short. Reusing this one
        # fresh fetch for the risk-state refresh below too (previously a
        # second, separate call) also removes a redundant broker round trip.
        positions = await self._safe_get_positions()
        await self._check_open_option_exits(positions, active_strategies)
        await self._log_portfolio_delta()

        # Refresh risk state after exits so sector/position checks see current positions
        await self._refresh_risk_state(positions)

        # Reconcile the OHLC poller's force-tracked underlyings against
        # whatever's actually open now that exits above may have closed
        # some — see _sync_must_track_underlyings()'s docstring.
        self._sync_must_track_underlyings()

        # Auto-kill check: pause strategies that show statistical deterioration
        if self.strategy_monitor:
            await self.strategy_monitor.evaluate_all()

        # Regime detection + strategy switching (runs every cycle, lightweight).
        # Fixed 2026-08-20 (deep review): unguarded -- a transient failure
        # (e.g. a Redis blip inside detect()) used to abort the rest of the
        # cycle, including entry-signal generation below and the EMA/momentum
        # state persistence at the end of this method.
        regime = None
        if self.regime_detector:
            try:
                await self._maybe_refresh_nifty_regime_inputs()
                regime = await self.regime_detector.detect()
                await self.regime_detector.enforce_regime_switching()
            except Exception as exc:
                logger.error(f"Regime detection/switching failed — continuing without it this cycle: {exc}")

        # Log correlation / sector concentration warnings (non-blocking) --
        # fixed 2026-08-20: this comment already claimed "non-blocking" but
        # nothing enforced it; an exception here used to block entries below.
        if self.portfolio_analyzer and positions:
            try:
                report = self.portfolio_analyzer.get_report(positions)
                for flag in report.get("correlation_flags", []):
                    logger.warning(f"PortfolioAnalyzer: {flag}")
                for alert in report.get("concentration_alerts", []):
                    logger.warning(f"PortfolioAnalyzer: {alert}")
            except Exception as exc:
                logger.error(f"PortfolioAnalyzer report failed — continuing (non-blocking by design): {exc}")

        # Entry signals — only after the warm-up window has elapsed.
        # Prevents entering all positions in the first cycle on stale data.
        now = now_ist()
        market_open_today = now.replace(hour=9, minute=15, second=0, microsecond=0)
        minutes_since_open = (now - market_open_today).total_seconds() / 60
        if minutes_since_open < self._ENTRY_WARMUP_MINUTES:
            logger.info(
                f"Market open warm-up: {self._ENTRY_WARMUP_MINUTES - int(minutes_since_open)} min "
                f"remaining before entries are allowed."
            )
            return

        # Fixed 2026-08-14 (external review): if the most recent
        # _safe_get_positions() call (right above, before exits) failed, the
        # broker's real position/margin exposure is unknown -- opening a NEW
        # position on top of an unknown existing book is exactly the
        # "assume zero and trade anyway" risk this flag exists to block.
        # Exits above already ran (closing/protecting existing positions is
        # not gated the same way), just new entries this cycle.
        if not self._broker_position_state_known:
            self._position_fetch_stats["entry_cycles_blocked"] += 1
            logger.warning(
                "Broker position state unknown (last get_positions() call "
                "failed) — skipping all new entries this cycle. "
                f"({self._position_fetch_stats['entry_cycles_blocked']} cycle(s) "
                "blocked this way since process start.)"
            )
            await self._persist_ema_state()
            await self._persist_momentum_state()
            return

        # Fixed 2026-09-16 (external review round 2, "LTP -> signal-cycle
        # dependency ordering"): see _market_data_snapshot_is_stale()'s
        # docstring for the full reasoning and its deliberate scope
        # (staleness only, not a strict monotonic-snapshot-id gate).
        if await self._market_data_snapshot_is_stale():
            await self._persist_ema_state()
            await self._persist_momentum_state()
            return

        for strategy_id, strategy in active_strategies.items():
            symbols = await self._get_active_symbols(strategy)
            for symbol in symbols:
                # Fixed 2026-09-15 (external review, "SignalDecisionTrace"
                # recommendation): snapshot gate counts before the call so
                # _record_signal_trace() can diff afterward and persist a
                # per-symbol, per-cycle "what happened to THIS candidate"
                # row -- see its own docstring for why this wraps the call
                # rather than instrumenting _process_signal's internals.
                _gates_before = dict(self._signal_gate_stats.get(strategy_id, {}))
                try:
                    await self._process_signal(strategy, symbol, vix=vix, regime=regime)
                    await self._record_signal_trace(strategy_id, symbol, regime, _gates_before)
                except Exception as exc:
                    logger.error(f"Signal error [{strategy_id}:{symbol}]: {exc}")
                    await self._record_signal_trace(
                        strategy_id, symbol, regime, _gates_before, exception=exc
                    )

        # Persist EMA crossover's / Momentum's per-symbol confirmation progress every
        # cycle so a restart mid-confirmation doesn't silently reset it back to zero.
        await self._persist_ema_state()
        await self._persist_momentum_state()
        await self._flush_gate_audit_snapshot()

    async def sync_orders(self) -> None:
        try:
            await self.order_manager.sync_orders()
        except Exception as exc:
            logger.error(f"Order sync failed: {exc}")

    async def send_daily_report(self) -> None:
        expiry = get_near_month_expiry()
        dte    = (expiry - now_ist().replace(tzinfo=None)).days

        # Read today's realized PnL from trade_journal (the authoritative source).
        try:
            from datetime import date as _date, datetime as _datetime
            from src.database.connection import AsyncSessionLocal
            from src.database.models.trade_journal import TradeJournal
            from sqlalchemy import select as _select
            today = _date.today()
            today_start = _datetime(today.year, today.month, today.day, 0, 0, 0)
            async with AsyncSessionLocal() as session:
                result = await session.execute(
                    _select(TradeJournal).where(
                        TradeJournal.exit_time.isnot(None),
                        TradeJournal.exit_time >= today_start,
                    )
                )
                closed_today = result.scalars().all()
            today_realized = sum(float(t.pnl or 0) for t in closed_today)
            closed_count   = len(closed_today)
        except Exception as e:
            logger.error(f"EOD: failed to read trade_journal: {e}")
            today_realized = 0.0
            closed_count   = 0

        positions      = await self._safe_get_positions()
        open_unrealized = sum(p.get("unrealized_pnl", 0) for p in positions)

        # ── Capital summary (added 2026-08-13) ──────────────────────────────
        # initial_capital is the current expiry-to-expiry period's compounding
        # capital (RiskManager.set_capital() keeps this in sync at each
        # rollover -- see src/portfolio/capital_periods.py), not the static
        # .env value. In live mode, prefer Zerodha's real available margin
        # for capital_left over the computed estimate -- it reflects actual
        # account state (fees, any manual deposits/withdrawals) our own
        # bookkeeping can't see.
        initial_capital = self.risk_manager.initial_capital
        capital_in_use  = sum(self.risk_manager.get_deployed_by_strategy().values())
        capital_left    = initial_capital - capital_in_use
        if self.mode == TradingMode.LIVE and self._kite:
            try:
                from src.live_trading.zerodha_sync import get_zerodha_capital
                real_capital = await get_zerodha_capital(self._kite)
                if real_capital:
                    capital_left = real_capital["capital_left"]
                    capital_in_use = real_capital["capital_in_use"]
            except Exception as e:
                logger.error(f"EOD: failed to fetch real Zerodha capital, using estimate: {e}")

        # ── Overnight positions summary ───────────────────────────────────────
        overnight_spreads = len(self._active_spreads)
        overnight_condors = len(self._active_condors)
        overnight_lines   = []
        if overnight_spreads:
            for sym, s in self._active_spreads.items():
                overnight_lines.append(
                    f"  SPREAD {sym}: {s.get('spread_type','?')} | "
                    f"credit ₹{s.get('net_credit',0):.2f} x {s.get('lot_size',0)}"
                )
        if overnight_condors:
            for sym, c in self._active_condors.items():
                overnight_lines.append(
                    f"  CONDOR {sym}: credit ₹{c.get('net_credit',0):.2f} x {c.get('lot_size',0)}"
                )

        report_lines = [
            f"EOD REPORT — {now_ist().strftime('%d-%b-%Y')} | {self.mode.value.upper()}",
            f"Initial Capital: ₹{initial_capital:,.2f}",
            f"Capital in Use:  ₹{capital_in_use:,.2f}",
            f"Capital Left:    ₹{capital_left:,.2f}",
            f"Orders today:    {self._today_order_count}",
            f"Closed trades:   {closed_count}",
            f"Realized PnL:    ₹{today_realized:,.2f}",
            f"Open positions:  {len(positions)}",
            f"Unrealized PnL:  ₹{open_unrealized:,.2f}",
            f"Net PnL today:   ₹{today_realized + open_unrealized:,.2f}",
        ]
        if overnight_lines:
            report_lines.append(
                f"\nOVERNIGHT HOLD ({overnight_spreads} spread(s) + {overnight_condors} condor(s)) "
                f"— DTE {dte} days remaining:"
            )
            report_lines.extend(overnight_lines)
            report_lines.append("Exit conditions (SL / profit / DTE<7) checked every minute tomorrow.")
        else:
            report_lines.append("No overnight positions.")

        if self._today_order_count > 0 or overnight_spreads or overnight_condors:
            await self._notify("\n".join(report_lines))
        else:
            logger.info("EOD: no trades today and no open positions, skipping report.")

        await self._check_signal_staleness()
        await self._check_gate_bottleneck_anomalies()
        await self._persist_state()
        self._today_order_count = 0
        self._peak_premiums.clear()
        self._peak_profits.clear()
        # _active_spreads and _active_condors are intentionally NOT cleared here —
        # credit spreads and iron condors are multi-day theta strategies that must
        # carry overnight. They are managed by _check_spread_exits / _check_condor_exits
        # and will only close when: SL hit, 75% profit reached, DTE < 7, or expiry day.
        self._exited_today.clear()         # reset adverse-exit blocks for next trading day
        self._profit_closed_today.clear()  # reset profit-close re-entry tracking for next day

    # Days of zero non-HOLD signals from an active strategy before alerting.
    # Matches the exact duration of the 2026-07-27..07-29 DTE-window incident
    # (a silent generate_signal() logic bug blocked every entry for 3 full
    # trading days, discovered only when a human happened to notice zero
    # trades). Deliberately conservative: a strategy legitimately waiting for
    # its regime (e.g. credit_spread_v1/iron_condor_v1 need low ATR%) can
    # also trip this if the market stays wrong for that strategy long enough
    # -- a false-positive alert here is cheap; a silent multi-day outage is
    # not. Operator-tunable like DEFAULT_EXPECTED_DRAWDOWN in strategy_monitor.py.
    _SIGNAL_STALENESS_DAYS = 3

    # EXPERIMENT (2026-10-29, data-driven): new entry ceiling for
    # ema_crossover_v1/iron_condor_v1 -- see _process_signal()'s and
    # _process_iron_condor()'s own comments for the per-strategy evidence.
    # 15-day review (Oct 13-28) found the same break point independently in
    # both strategies: ema_crossover_v1 was +Rs14,265 (28.6% win) at
    # VIX<15 vs -Rs69,562 combined at VIX>=16; iron_condor_v1 lost
    # -Rs43,084 of its -Rs44,076 total from VIX>=16.19 entries, with the
    # VIX<15.2 trades roughly flat (-Rs992.5 net). Neither strategy has ever
    # had a VIX-based entry gate before -- credit_spread_v1/iron_condor_v1's
    # existing vix_allows_selling() is a FLOOR (VIX>=12, "is premium rich
    # enough"), unrelated and unchanged. Caveat: both samples are drawn from
    # one continuous VIX run-up (Oct 20-28), not multiple independent
    # episodes -- treat as a first instance to validate through a second
    # one, not a fully proven threshold. momentum_v1 explicitly excluded:
    # same-window check found 0% win rate in EVERY VIX bucket including
    # <15, so a VIX ceiling wouldn't have changed anything for it.
    # credit_spread_v1 excluded too -- only 3 trades in the whole window,
    # too thin to confirm or refute.
    _ELEVATED_VIX_ENTRY_CEILING = 16.0

    # EXPERIMENT (2026-12-14, live incident -- kill switch tripped on "Max
    # Daily Loss Reached"): see _process_signal()'s matching comment for
    # the full data (37 trades entered below this floor across all four
    # strategies, -Rs2,48,238 combined, over 30% of the system's entire
    # lifetime realized loss). Applied uniformly to every entry path's
    # resolved option premium -- single-leg BUY, credit_spread_v1's short
    # leg, iron_condor_v1's both short legs.
    _MIN_ENTRY_OPTION_PREMIUM = 2.0

    async def _check_signal_staleness(self) -> None:
        """
        Alerts once per trading day (called from send_daily_report) if a
        strategy has produced zero non-HOLD signals for
        _SIGNAL_STALENESS_DAYS+ calendar days. This measures the strategy's
        OWN generate_signal() logic still being capable of firing at all --
        independent of whether any resulting order succeeds, independent of
        _process_signal()'s per-symbol try/except in run_signal_cycle (which
        would have silently swallowed the DTE-window bug the same way it
        swallows everything else, by design), and independent of whether the
        strategy is currently regime/circuit-breaker paused.

        Fixed 2026-09-24 (live incident: 3 straight trading days of zero
        trades across all 4 strategies during a LOW_VOL regime pause
        produced no alert at all). This used to skip any strategy with
        is_active=False -- exactly backwards, since a multi-day regime pause
        is precisely the "haven't traded in days, is something wrong?"
        scenario this check exists to surface, not exempt. generate_signal()
        runs and _last_signal_date is updated even while paused (see
        _process_signal's 2026-09-03/2026-09-24 comments), so a genuinely
        quiet pause (signal keeps firing, just not being acted on) and a
        silently broken generate_signal() (no signal at all) are still told
        apart correctly whether or not the strategy is currently active.
        """
        today = now_ist().date()
        for strategy_id, strategy in StrategyRegistry.get_active_strategies().items():
            last_str = self._last_signal_date.get(strategy_id)
            if last_str is None:
                # First time this check has seen this strategy -- establish a
                # baseline (today) instead of skipping forever. A strategy
                # that never signals again from this point on still trips
                # the alert after _SIGNAL_STALENESS_DAYS, covering the "zero
                # signals since deployment" variant of the incident too.
                self._last_signal_date[strategy_id] = today.isoformat()
                continue
            try:
                last_date = date.fromisoformat(last_str)
            except ValueError:
                continue
            days_silent = (today - last_date).days
            if days_silent >= self._SIGNAL_STALENESS_DAYS:
                paused_note = (
                    f" Currently paused ({strategy.paused_by}: {strategy.paused_reason})."
                    if not strategy.is_active else ""
                )
                logger.warning(
                    f"[SignalStaleness] {strategy_id}: no non-HOLD signal for "
                    f"{days_silent} day(s) (last: {last_str}).{paused_note}"
                )
                await self._notify(
                    f"WARNING: {strategy_id} has produced ZERO trading signals for "
                    f"{days_silent} day(s) (last signal: {last_str}).{paused_note}\n"
                    f"This may be normal (quiet market conditions for this strategy's "
                    f"regime) or may indicate a silent logic bug blocking entries -- "
                    f"same failure signature as the 2026-07-27..07-29 DTE-window "
                    f"incident. Worth a quick sanity check."
                )

    # Added 2026-09-18 (user-reported live incident, "find more bugs before
    # going live"): _check_signal_staleness() above catches a strategy that
    # stops signaling entirely, but several of this project's real incidents
    # (the LOW_VOL/credit_spread_v1 contradiction, momentum_v1's RVOL-
    # measurement-bias dead period) had generate_signal() firing normally the
    # whole time -- the candidate died at one specific, LATER gate, every
    # single time, for days to weeks, before anyone happened to notice. This
    # complements signal staleness by watching gate-to-gate conversion
    # specifically: how many days of history establish "this gate is
    # normally reached at all" (_GATE_HEALTH_LOOKBACK_DAYS) vs. how many
    # consecutive recent days of a dead NEXT gate trigger an alert
    # (_GATE_HEALTH_ALERT_DAYS). Deliberately conservative on both knobs --
    # a false-positive alert here is cheap; a silent multi-week outage
    # (confirmed, twice, in this project's own history) is not.
    _GATE_HEALTH_LOOKBACK_DAYS = 14
    _GATE_HEALTH_ALERT_DAYS = 3
    _GATE_HEALTH_MIN_DAILY_PASSES = 5

    @staticmethod
    def _detect_gate_bottlenecks(
        daily_max: Dict[tuple, int], recent_days: list,
        min_daily_passes: int, alert_days: int,
    ) -> List[Tuple[str, str, str]]:
        """
        Pure detection logic, split out from _check_gate_bottleneck_anomalies()
        so it's testable without mocking a DB session -- mirrors
        StrategyMonitor's _profit_factor()/_rolling_drawdown() pattern
        (fed pre-built data, no I/O of their own).

        daily_max: {(strategy_name, gate, day): that day's final pass_count}.
        Returns a list of (strategy_name, gate_a, gate_b) where gate_a is
        being reached at least min_daily_passes/day on EVERY one of
        recent_days, gate_b (the next gate in _CANONICAL_GATE_ORDER that
        this strategy has ever actually reached) is at exactly 0 on every
        one of recent_days, and gate_b has a real track record (reached at
        least once somewhere in daily_max) -- so a gate that was simply
        never part of this strategy's pipeline is never flagged.
        """
        anomalies: List[Tuple[str, str, str]] = []
        if len(recent_days) < alert_days:
            return anomalies  # not enough recent trading-day history yet to judge

        strategies = {s for (s, _, _) in daily_max}
        for strategy_name in sorted(strategies):
            gates_for_strategy = sorted(
                {g for (s, g, _) in daily_max if s == strategy_name},
                key=lambda g: _CANONICAL_GATE_ORDER.index(g) if g in _CANONICAL_GATE_ORDER else len(_CANONICAL_GATE_ORDER),
            )
            for gate_a, gate_b in zip(gates_for_strategy, gates_for_strategy[1:]):
                ever_reached_b = any(
                    v > 0 for (s, g, _d), v in daily_max.items() if s == strategy_name and g == gate_b
                )
                if not ever_reached_b:
                    continue
                a_active_recent = all(
                    daily_max.get((strategy_name, gate_a, d), 0) >= min_daily_passes for d in recent_days
                )
                b_dead_recent = all(
                    daily_max.get((strategy_name, gate_b, d), 0) == 0 for d in recent_days
                )
                if a_active_recent and b_dead_recent:
                    anomalies.append((strategy_name, gate_a, gate_b))
                    break  # one anomaly per strategy is enough
        return anomalies

    async def _check_gate_bottleneck_anomalies(self) -> None:
        """
        Alerts once per trading day (called from send_daily_report) if a
        gate that was reached on past days for a given strategy has gone to
        zero for _GATE_HEALTH_ALERT_DAYS+ consecutive recent trading days,
        while the gate immediately before it in _CANONICAL_GATE_ORDER is
        still being reached _GATE_HEALTH_MIN_DAILY_PASSES+ times/day. This
        is the exact signature behind real incidents in this project that
        each took days to weeks to notice, because nothing was watching
        per-gate conversion -- only "did the strategy trade today" (already
        covered by _check_signal_staleness above, which this doesn't
        replace: a strategy can signal constantly while every single
        candidate dies at the same downstream gate). Detection itself lives
        in the pure, testable _detect_gate_bottlenecks() above; this method
        is just the DB fetch + notify.
        """
        try:
            from src.database.connection import AsyncSessionLocal
            from src.database.models.gate_audit import GateAuditSnapshot
            from sqlalchemy import select
            cutoff = now_ist().replace(tzinfo=None) - timedelta(days=self._GATE_HEALTH_LOOKBACK_DAYS)
            async with AsyncSessionLocal() as session:
                result = await session.execute(
                    select(GateAuditSnapshot).where(GateAuditSnapshot.snapshot_time >= cutoff)
                )
                rows = result.scalars().all()
        except Exception as exc:
            logger.debug(f"[GateHealth] history query failed (non-critical): {exc}")
            return
        if not rows:
            return

        # (strategy, gate, day) -> that day's max pass_count (snapshots are
        # cumulative for the day, so the max across the day's snapshots IS
        # the day's final count).
        daily_max: Dict[tuple, int] = {}
        for r in rows:
            key = (r.strategy_name, r.gate, r.snapshot_time.date())
            daily_max[key] = max(daily_max.get(key, 0), r.pass_count)

        today = now_ist().date()
        recent_days = sorted({d for (_, _, d) in daily_max if (today - d).days < self._GATE_HEALTH_ALERT_DAYS})

        anomalies = self._detect_gate_bottlenecks(
            daily_max, recent_days, self._GATE_HEALTH_MIN_DAILY_PASSES, self._GATE_HEALTH_ALERT_DAYS,
        )
        for strategy_name, gate_a, gate_b in anomalies:
            logger.warning(
                f"[GateHealth] {strategy_name}: '{gate_a}' passed but "
                f"'{gate_b}' stuck at 0 for {self._GATE_HEALTH_ALERT_DAYS}+ "
                f"consecutive days"
            )
            await self._notify(
                f"WARNING: {strategy_name} -- '{gate_a}' is being reached "
                f"regularly ({self._GATE_HEALTH_MIN_DAILY_PASSES}+/day), but "
                f"the next gate '{gate_b}' has had ZERO passes for "
                f"{self._GATE_HEALTH_ALERT_DAYS}+ consecutive days (previously "
                f"reached at least once in the last {self._GATE_HEALTH_LOOKBACK_DAYS} "
                f"days). This is the exact signature of a silent total "
                f"blockage at one specific gate -- worth checking whether "
                f"this is a real market condition or a bug."
            )

    # ── State persistence ─────────────────────────────────────────────────────

    async def _persist_state(self) -> None:
        redis = getattr(self, "_redis", None)
        if not redis:
            return
        try:
            today = now_ist().date().isoformat()
            await redis.set(_REDIS_ACTIVE_SPREADS,  json.dumps(self._active_spreads))
            await redis.set(_REDIS_ACTIVE_CONDORS,  json.dumps(self._active_condors))
            await redis.set(_REDIS_SINGLE_LEG_JRNL, json.dumps(self._single_leg_journals))
            await redis.set(_REDIS_PENDING_SINGLE_LEG_EXITS, json.dumps(getattr(self, "_pending_single_leg_exit_orders", {})))
            await redis.set(_REDIS_EXITED_TODAY,  json.dumps({"date": today, "symbols": list(self._exited_today)}))
            await redis.set(_REDIS_PROFIT_CLOSED, json.dumps({"date": today, "symbols": list(self._profit_closed_today)}))
            await redis.set(_REDIS_ORDER_COUNT,   json.dumps({"date": today, "count": self._today_order_count}))
            # Fixed 2026-08-20 (deep review): the trailing-stop/breakeven-stop
            # high-water mark was never persisted, unlike every other piece of
            # per-position state -- a restart after a position had already
            # rallied enough to earn its breakeven-stop guarantee (see
            # ema_crossover.py/momentum.py's manage_position()) silently reset
            # peak to entry price on the next cycle, discarding that earned
            # protection and letting the position ride all the way down to the
            # full hard stop instead.
            await redis.set(_REDIS_PEAK_PREMIUMS, json.dumps({"date": today, "peaks": self._peak_premiums}))
            # Fixed 2026-09-10 (user request): same rationale as
            # _REDIS_PEAK_PREMIUMS above -- a restart must not discard an
            # already-activated profit-booking peak (see
            # _check_open_option_exits()'s update logic).
            await redis.set(_REDIS_PEAK_PROFITS,  json.dumps({"date": today, "peaks": self._peak_profits}))
            # Fixed 2026-08-20 (component review): _last_signal_date must
            # survive restarts for _check_signal_staleness() to correctly
            # span multiple days -- the incident it exists to catch (DTE-
            # window bug, 2026-07-27..07-29) spanned several restarts, and an
            # in-memory-only tracker would have reset its baseline every time,
            # never accumulating enough silent days to trip the alert.
            await redis.set(_REDIS_LAST_SIGNAL, json.dumps(self._last_signal_date))
        except Exception as e:
            logger.error(f"Failed to persist engine state: {e}")

    def _find_ema_strategy(self):
        """Return the loaded EMACrossoverStrategy instance, if any."""
        for inst in StrategyRegistry.get_active_strategies().values():
            if inst.__class__.__name__ == "EMACrossoverStrategy":
                return inst
        return None

    async def _persist_ema_state(self) -> None:
        """
        Persist EMA Crossover's per-symbol crossover-confirmation state every cycle.

        Every deploy/restart re-creates the strategy instance from scratch, wiping
        prev_fast_ema/prev_slow_ema/_pending_signal/_pending_count/_pending_bar_key —
        a crossover that was 1 bar away from confirming has to start over from zero.
        During active development (frequent deploys), this can silently prevent the
        strategy from ever completing a 2-bar confirmation. Persisted separately from
        _persist_state() (position/order state) because this needs saving every
        cycle regardless of whether any position actually changed.
        """
        redis = getattr(self, "_redis", None)
        if not redis:
            return
        strategy = self._find_ema_strategy()
        if not strategy:
            return
        try:
            await redis.set(_REDIS_EMA_STATE, json.dumps({
                "prev_fast_ema":   strategy.prev_fast_ema,
                "prev_slow_ema":   strategy.prev_slow_ema,
                "pending_signal":  strategy._pending_signal,
                "pending_count":   strategy._pending_count,
                "pending_bar_key": strategy._pending_bar_key,
            }))
        except Exception as e:
            logger.debug(f"Failed to persist EMA crossover state: {e}")

    async def _restore_ema_state(self) -> None:
        redis = getattr(self, "_redis", None)
        if not redis:
            return
        strategy = self._find_ema_strategy()
        if not strategy:
            return
        try:
            raw = await redis.get(_REDIS_EMA_STATE)
            if not raw:
                return
            state = json.loads(raw)
            strategy.prev_fast_ema    = state.get("prev_fast_ema", {})
            strategy.prev_slow_ema    = state.get("prev_slow_ema", {})
            strategy._pending_signal  = state.get("pending_signal", {})
            strategy._pending_count   = state.get("pending_count", {})
            strategy._pending_bar_key = state.get("pending_bar_key", {})
            logger.info(
                f"Restored EMA crossover state: {len(strategy.prev_fast_ema)} symbol(s) tracked, "
                f"{len(strategy._pending_signal)} pending confirmation(s)"
            )
        except Exception as e:
            logger.warning(f"Failed to restore EMA crossover state: {e}")

    def _find_momentum_strategy(self):
        """Return the loaded MomentumStrategy instance, if any."""
        for inst in StrategyRegistry.get_active_strategies().values():
            if inst.__class__.__name__ == "MomentumStrategy":
                return inst
        return None

    async def _persist_momentum_state(self) -> None:
        """
        Persist Momentum's per-symbol trend-confirmation state every cycle —
        same rationale as _persist_ema_state() (a restart mid-confirmation
        would otherwise silently reset it to zero). Momentum's condition is
        stateless per-cycle (no prev_fast_ema/prev_slow_ema — it doesn't need
        to detect a sign change, just whether ADX/spread currently qualify),
        so only the pending-confirmation trackers need saving, not EMA values.
        """
        redis = getattr(self, "_redis", None)
        if not redis:
            return
        strategy = self._find_momentum_strategy()
        if not strategy:
            return
        try:
            await redis.set(_REDIS_MOMENTUM_STATE, json.dumps({
                "pending_signal":  strategy._pending_signal,
                "pending_count":   strategy._pending_count,
                "pending_bar_key": strategy._pending_bar_key,
            }))
        except Exception as e:
            logger.debug(f"Failed to persist Momentum state: {e}")

    async def _restore_momentum_state(self) -> None:
        redis = getattr(self, "_redis", None)
        if not redis:
            return
        strategy = self._find_momentum_strategy()
        if not strategy:
            return
        try:
            raw = await redis.get(_REDIS_MOMENTUM_STATE)
            if not raw:
                return
            state = json.loads(raw)
            strategy._pending_signal  = state.get("pending_signal", {})
            strategy._pending_count   = state.get("pending_count", {})
            strategy._pending_bar_key = state.get("pending_bar_key", {})
            logger.info(
                f"Restored Momentum state: {len(strategy._pending_signal)} pending confirmation(s)"
            )
        except Exception as e:
            logger.warning(f"Failed to restore Momentum state: {e}")

    async def _restore_state(self) -> None:
        redis = getattr(self, "_redis", None)
        if not redis:
            return
        try:
            today = now_ist().date().isoformat()

            spreads_raw = await redis.get(_REDIS_ACTIVE_SPREADS)
            if spreads_raw:
                self._active_spreads = json.loads(spreads_raw)
                logger.info(f"Restored {len(self._active_spreads)} active spread(s)")
            condors_raw = await redis.get(_REDIS_ACTIVE_CONDORS)
            if condors_raw:
                self._active_condors = json.loads(condors_raw)
                logger.info(f"Restored {len(self._active_condors)} active condor(s)")

            # Discard stale spreads/condors from a previous expiry cycle.
            # NOTE: compare each position's OWN stored expiry to today directly — do NOT
            # compare against get_near_month_expiry(). Credit-spread/condor entries
            # deliberately roll to the NEXT month whenever near-month DTE < _ENTRY_MIN_DTE
            # (21) for adequate theta runway (see _process_credit_spread /
            # _process_iron_condor), so a held position's expiry routinely differs from
            # the near-month contract by design — that is not staleness. Previously this
            # compared to current_expiry = get_near_month_expiry(), which force-closed
            # every spread/condor holding a next-month contract on every restart —
            # including ones weeks away from expiry. A restored position only needs a
            # forced close if it has drifted inside the exit DTE floor (7) since entry,
            # mirroring the same floor the regular exit cycle enforces below.
            today_dt         = now_ist().replace(tzinfo=None)
            today_str        = today_dt.date().isoformat()
            _RESTORE_MIN_DTE = 7

            truly_stale_spreads: List[str] = []
            for sym, s in self._active_spreads.items():
                stored = s.get("expiry_date", "")
                if not stored:
                    truly_stale_spreads.append(sym)
                elif stored < today_str:
                    # Expiry already passed — position should have been closed already
                    logger.error(
                        f"Spread {sym}: stored expiry {stored} is IN THE PAST — "
                        "was not closed properly. Discarding from tracking."
                    )
                    truly_stale_spreads.append(sym)
                else:
                    dte = (datetime.fromisoformat(stored) - today_dt).days
                    if dte < _RESTORE_MIN_DTE:
                        logger.warning(
                            f"Spread {sym}: expiry {stored} is {dte} day(s) out "
                            f"(< {_RESTORE_MIN_DTE}) — near-expiry restore. Flagging for immediate close."
                        )
                        self._close_on_first_cycle.add(sym)
            for sym in truly_stale_spreads:
                del self._active_spreads[sym]

            truly_stale_condors: List[str] = []
            for sym, c in self._active_condors.items():
                stored = c.get("expiry_date", "")
                if not stored:
                    truly_stale_condors.append(sym)
                elif stored < today_str:
                    logger.error(
                        f"Condor {sym}: stored expiry {stored} is IN THE PAST — "
                        "was not closed properly. Discarding from tracking."
                    )
                    truly_stale_condors.append(sym)
                else:
                    dte = (datetime.fromisoformat(stored) - today_dt).days
                    if dte < _RESTORE_MIN_DTE:
                        logger.warning(
                            f"Condor {sym}: expiry {stored} is {dte} day(s) out "
                            f"(< {_RESTORE_MIN_DTE}) — near-expiry restore. Flagging for immediate close."
                        )
                        self._close_on_first_cycle.add(sym)
            for sym in truly_stale_condors:
                del self._active_condors[sym]
            jrnl_raw = await redis.get(_REDIS_SINGLE_LEG_JRNL)
            if jrnl_raw:
                self._single_leg_journals = json.loads(jrnl_raw)
                today = now_ist().date().isoformat()
                # Fixed 2026-08-20 (deep review): entries from a previous day
                # used to be silently DROPPED here (a crash before EOD
                # square-off, followed by a restart on a LATER day) -- with
                # nothing analogous to spreads/condors' near-expiry restore
                # safety net. In paper mode this meant the position never
                # even reappeared in _rebuild_paper_broker_positions()'s
                # source, so _reconcile_broker_positions() had nothing to
                # compare against and could never detect it as an orphan
                # either -- the position (and its permanently-open
                # trade_journal row) simply vanished. Keep every entry (so
                # it's still rebuilt into the broker's position list and
                # exit-checked normally); _check_open_option_exits() force-
                # closes anything whose date != today on the very first
                # cycle, the same "restore, then force-close" pattern used
                # for near-expiry spreads/condors above.
                stale_single_leg = [
                    k for k, v in self._single_leg_journals.items()
                    if v.get("date", today) != today
                ]
                if stale_single_leg:
                    logger.warning(
                        f"Restored {len(stale_single_leg)} single-leg position(s) from a "
                        f"PREVIOUS day (should have been closed at EOD) — will force-close "
                        f"on the first cycle: {stale_single_leg}"
                    )
                logger.info(f"Restored {len(self._single_leg_journals)} single-leg journal(s) total")

            pending_raw = await redis.get(_REDIS_PENDING_SINGLE_LEG_EXITS)
            if pending_raw:
                self._pending_single_leg_exit_orders = json.loads(pending_raw)
                logger.info(
                    f"Restored {len(self._pending_single_leg_exit_orders)} "
                    "pending-verification single-leg exit order(s)"
                )

            # Restore today-only state — discard if it's from a previous day
            exited_raw = await redis.get(_REDIS_EXITED_TODAY)
            if exited_raw:
                exited_data = json.loads(exited_raw)
                if exited_data.get("date") == today:
                    # JSON round-trips a tuple as a 2-element list -- restore
                    # as tuples to match the (strategy_name, symbol) keys
                    # _exited_today now uses (see its __init__ comment).
                    # Old-format entries (bare strings, pre-2026-11-16) are
                    # dropped rather than guessed at -- a missed same-day
                    # re-entry block for one leftover day is harmless; a
                    # wrongly-reconstructed strategy name is not.
                    self._exited_today = {
                        tuple(x) for x in exited_data.get("symbols", []) if isinstance(x, list) and len(x) == 2
                    }
                    logger.info(f"Restored _exited_today: {self._exited_today}")
            profit_closed_raw = await redis.get(_REDIS_PROFIT_CLOSED)
            if profit_closed_raw:
                profit_data = json.loads(profit_closed_raw)
                if profit_data.get("date") == today:
                    self._profit_closed_today = set(profit_data.get("symbols", []))
                    logger.info(f"Restored _profit_closed_today: {self._profit_closed_today}")
            count_raw = await redis.get(_REDIS_ORDER_COUNT)
            if count_raw:
                count_data = json.loads(count_raw)
                if count_data.get("date") == today:
                    self._today_order_count = count_data.get("count", 0)
                    logger.info(f"Restored today's order count: {self._today_order_count}")

            # Fixed 2026-08-20 (deep review): restore the trailing-stop/
            # breakeven-stop high-water mark -- see _persist_state()'s fix
            # note. Same-day only (a stale peak from a position that closed
            # yesterday and a same-named contract reopened today would be
            # meaningless); further filtered to contracts that actually
            # survived the restore above (single-leg journal, or a leg of a
            # restored spread/condor) so a peak for a position that no longer
            # exists can't leak in.
            peaks_raw = await redis.get(_REDIS_PEAK_PREMIUMS)
            if peaks_raw:
                peaks_data = json.loads(peaks_raw)
                if peaks_data.get("date") == today:
                    _known_contracts = set(self._single_leg_journals.keys())
                    for s in self._active_spreads.values():
                        _known_contracts.update((s.get("short_contract"), s.get("long_contract")))
                    for c in self._active_condors.values():
                        _known_contracts.update((
                            c.get("put_short_contract"), c.get("put_long_contract"),
                            c.get("call_short_contract"), c.get("call_long_contract"),
                        ))
                    self._peak_premiums = {
                        k: v for k, v in peaks_data.get("peaks", {}).items()
                        if k in _known_contracts
                    }
                    logger.info(f"Restored {len(self._peak_premiums)} peak premium(s) for today")

            # Fixed 2026-09-10 (user request): same restore rationale as
            # _REDIS_PEAK_PREMIUMS just above, for the profit-booking peak.
            profit_peaks_raw = await redis.get(_REDIS_PEAK_PROFITS)
            if profit_peaks_raw:
                profit_peaks_data = json.loads(profit_peaks_raw)
                if profit_peaks_data.get("date") == today:
                    _known_contracts_pp = set(self._single_leg_journals.keys())
                    for s in self._active_spreads.values():
                        _known_contracts_pp.update((s.get("short_contract"), s.get("long_contract")))
                    for c in self._active_condors.values():
                        _known_contracts_pp.update((
                            c.get("put_short_contract"), c.get("put_long_contract"),
                            c.get("call_short_contract"), c.get("call_long_contract"),
                        ))
                    self._peak_profits = {
                        k: v for k, v in profit_peaks_data.get("peaks", {}).items()
                        if k in _known_contracts_pp
                    }
                    logger.info(f"Restored {len(self._peak_profits)} peak profit(s) for today")

            # Fixed 2026-08-20 (component review): restore across restarts --
            # unlike the other per-day state above, this is NOT date-filtered
            # to today, since the whole point is accumulating consecutive
            # silent days across restarts (see _persist_state()'s fix note).
            last_signal_raw = await redis.get(_REDIS_LAST_SIGNAL)
            if last_signal_raw:
                self._last_signal_date = json.loads(last_signal_raw)
                logger.info(f"Restored last-signal dates for {len(self._last_signal_date)} strategy(ies)")
        except Exception as e:
            logger.error(f"Failed to restore engine state: {e}")

        # In paper mode, PaperBroker._positions is in-memory and lost on restart.
        # Reconstruct it from the restored spread/condor/single-leg state so that:
        #   a) _safe_get_positions() returns correct data for risk manager
        #   b) _reconcile_broker_positions() sees broker positions matching engine state
        if hasattr(self.broker, "_positions"):
            await self._rebuild_paper_broker_positions()
            await self._reconcile_paper_broker_balance()

        # After Redis restore, cross-check broker positions for orphans
        await self._reconcile_broker_positions()
        # Fixed 2026-08-21 (external review): must run AFTER the orphan
        # reconcile above, since it operates on _active_spreads/_active_condors
        # entries that are still tracked (not orphans) but may have had their
        # short leg closed via GTT while this process was offline.
        await self._reconcile_partially_closed_multi_leg_legs()

    async def _reconcile_paper_broker_balance(self) -> None:
        """
        Reconcile PaperBroker.balance after restart.

        broker.balance is pure in-memory (see paper_broker.py __init__) and
        resets to settings.INITIAL_CAPITAL on every process start — it has no
        idea about realized P&L from trades closed before this restart, or
        about the cash tied up in positions _rebuild_paper_broker_positions()
        just repopulated above. Left alone, "Available Cash" would silently
        show the full starting capital after every restart regardless of
        actual trading history — caught this via the dashboard cash metric
        showing exactly Rs300,000 right after a restart despite Rs65k+ of
        real accumulated realized P&L in trade_journal.

        Reconstructed from first principles:
          balance = initial_capital + total_realized_pnl (all-time, from
                    trade_journal) - cash tied up in currently open positions
                    (quantity * avg_price: negative qty means a short/credit
                    position, so this naturally adds back the premium already
                    received for it rather than treating it as spent).

        Fixed 2026-11-05 (external review finding #1): this formula was
        always structurally correct -- the actual gap was that
        trade_journal.pnl itself (the thing SUM() reads) used to be gross
        of fees, so "total_realized_pnl" silently excluded every fee ever
        paid, and this reconciliation inherited that gap with no separate
        bug of its own. Now that pnl is net of fees at the source (see
        _leg_round_trip_fees()), this formula is correct going forward with
        no change needed here. Residual gap: every trade closed BEFORE this
        fix is still recorded gross of fees in the DB -- this reconciliation
        (and every historical win-rate/profit-factor figure) will carry a
        small, fixed, one-time discrepancy for those rows until/unless they
        are backfilled. Not attempted here -- a backfill would need to
        decide which fee schedule applied on which historical date (Zerodha's
        STT changed 2026-04-01) and is a separate, deliberately out-of-scope
        decision from this fix.
        """
        if not hasattr(self.broker, "balance"):
            return
        try:
            from src.core.config import settings
            from src.database.connection import AsyncSessionLocal
            from src.database.models.trade_journal import TradeJournal
            from sqlalchemy import select as _select, func as _func

            async with AsyncSessionLocal() as session:
                result = await session.execute(
                    _select(_func.sum(TradeJournal.pnl)).where(TradeJournal.exit_time.isnot(None))
                )
                total_realized = float(result.scalar() or 0.0)

            deployed_cash = sum(
                pos["quantity"] * pos["avg_price"] for pos in self.broker._positions.values()
            )
            self.broker.balance = round(settings.INITIAL_CAPITAL + total_realized - deployed_cash, 2)
            logger.info(
                f"Reconciled PaperBroker balance after restart: "
                f"₹{settings.INITIAL_CAPITAL:,.0f} + ₹{total_realized:,.2f} realized "
                f"- ₹{deployed_cash:,.2f} in open positions = ₹{self.broker.balance:,.2f}"
            )
        except Exception as e:
            logger.error(f"Failed to reconcile PaperBroker balance after restart: {e}")

    async def _rebuild_paper_broker_positions(self) -> None:
        """
        Reconstruct PaperBroker._positions from restored spread/condor/
        single-leg state.

        PaperBroker keeps positions in an in-memory dict that is lost on container
        restart. Without this rebuild, _safe_get_positions() returns empty after
        restart, causing the risk manager to think there are 0 open positions and
        potentially allowing duplicate entries for the same underlying.

        Fixed 2026-08-06: this only ever rebuilt spread/condor legs, never
        single-leg positions from _single_leg_journals (ema_crossover_v1/
        momentum_v1) -- the identical "forgot the single-leg case" bug found
        and fixed the same day in the /positions dashboard endpoint, except
        here it has real functional consequences rather than cosmetic ones:
        _check_open_option_exits() iterates broker.get_positions() to decide
        what to evaluate for exit, so any single-leg position open across a
        restart silently stopped receiving stop-loss/target/DTE exit checks
        entirely (confirmed live: today's two open momentum_v1 positions
        had zero exit evaluation for the ~50 minutes between the first
        post-entry restart and this fix landing).
        """
        broker = self.broker
        broker._positions.clear()

        for sym, spread in self._active_spreads.items():
            lot = spread.get("lot_size", 0)
            for contract, qty, price in [
                (spread.get("short_contract", ""), -lot, spread.get("short_premium", 0.0)),
                (spread.get("long_contract",  ""),  lot, spread.get("long_premium",  0.0)),
            ]:
                if contract and lot:
                    broker._positions[contract] = {
                        "symbol": contract, "quantity": qty, "avg_price": float(price)
                    }

        for sym, cond in self._active_condors.items():
            lot = cond.get("lot_size", 0)
            for contract, qty, price in [
                (cond.get("put_short_contract",  ""), -lot, cond.get("put_short_premium",  0.0)),
                (cond.get("put_long_contract",   ""),  lot, cond.get("put_long_premium",   0.0)),
                (cond.get("call_short_contract", ""), -lot, cond.get("call_short_premium", 0.0)),
                (cond.get("call_long_contract",  ""),  lot, cond.get("call_long_premium",  0.0)),
            ]:
                if contract and lot:
                    broker._positions[contract] = {
                        "symbol": contract, "quantity": qty, "avg_price": float(price)
                    }

        single_leg_count = 0
        if self._single_leg_journals:
            from src.database.connection import AsyncSessionLocal
            from src.database.models.trade_journal import TradeJournal
            from src.database.repositories.base import BaseRepository
            journal_repo = BaseRepository(TradeJournal, AsyncSessionLocal)
            for contract, info in self._single_leg_journals.items():
                if not contract:
                    continue
                journal = await journal_repo.get_by_id(info["journal_id"])
                if journal is None or journal.entry_price is None:
                    logger.error(
                        f"Rebuild: single-leg journal for {contract} (id={info.get('journal_id')}) "
                        "not found in trade_journal — cannot restore its broker position; "
                        "it will be invisible to exit checks until manually corrected."
                    )
                    continue
                broker._positions[contract] = {
                    "symbol": contract,
                    "quantity": journal.quantity or 0,
                    "avg_price": float(journal.entry_price),
                }
                single_leg_count += 1

        # Rebuild margin_blocked for restored short legs too — this bypasses
        # place_order() entirely, so PaperBroker's own margin bookkeeping
        # (see SHORT_MARGIN_MULTIPLE_OF_PREMIUM in paper_broker.py) never runs
        # for these restored positions. Without this, every restart would
        # silently forget that margin is held against them, understating how
        # much of the account is actually committed.
        if hasattr(broker, "margin_blocked"):
            broker.margin_blocked.clear()
            from src.paper_trading.paper_broker import SHORT_MARGIN_MULTIPLE_OF_PREMIUM
            for contract, pos in broker._positions.items():
                if pos["quantity"] < 0:
                    broker.margin_blocked[contract] = (
                        abs(pos["quantity"]) * pos["avg_price"] * SHORT_MARGIN_MULTIPLE_OF_PREMIUM
                    )

        total = len(broker._positions)
        if total:
            logger.info(
                f"Rebuilt PaperBroker positions after restart: "
                f"{len(self._active_spreads)} spread(s) + {len(self._active_condors)} condor(s) "
                f"+ {single_leg_count} single-leg(s) → {total} contract legs"
            )

    async def _reconcile_broker_positions(self) -> None:
        """
        Compare broker's actual positions against engine's in-memory state.
        Logs CRITICAL warnings for any option contracts held by the broker that
        the engine is not tracking — these will NOT be auto-exited.
        Called once at startup after _restore_state().
        """
        try:
            broker_positions = await self.broker.get_positions()
        except Exception as e:
            logger.warning(f"Reconcile: could not fetch broker positions: {e}")
            return

        if not broker_positions:
            return

        # Collect every contract the engine is currently tracking
        tracked: set = set()
        for s in self._active_spreads.values():
            tracked.update([s.get("short_contract"), s.get("long_contract")])
        for c in self._active_condors.values():
            tracked.update([
                c.get("put_short_contract"), c.get("put_long_contract"),
                c.get("call_short_contract"), c.get("call_long_contract"),
            ])
        for contract in self._single_leg_journals:
            tracked.add(contract)
        tracked.discard(None)

        orphans = [
            p for p in broker_positions
            if p.get("symbol") not in tracked and p.get("quantity", 0) != 0
        ]
        if not orphans:
            logger.info("Reconcile: all broker positions are accounted for in engine state.")
            return

        logger.critical(
            f"RECONCILE: {len(orphans)} orphaned position(s) found — engine lost tracking "
            "(likely Redis flush or crash). Auto-closing to prevent unmonitored exposure."
        )
        from src.market_data.option_chain import get_option_quote
        kite  = getattr(self, "_kite",  None)
        redis = getattr(self, "_redis", None)
        expiry = get_near_month_expiry()
        dte    = (expiry - now_ist().replace(tzinfo=None)).days
        closed_orphans = 0
        for p in orphans:
            contract = p.get("symbol", "")
            qty      = p.get("quantity", 0)
            avg_p    = float(p.get("avg_price") or 0)
            side     = "BUY" if qty < 0 else "SELL"   # reverse to close

            # Attempt live price first, fall back to avg entry price
            exit_p = await get_option_quote(contract, kite, redis) or avg_p
            logger.critical(
                f"  ORPHAN CLOSE: {side} {abs(qty)} {contract} @ ₹{exit_p:.2f}"
            )
            try:
                order = await self.order_manager.place_order(
                    contract, side, abs(qty), exit_p, is_exit_order=True,
                    product_override=p.get("product"),
                )
                closed_orphans += 1
                # Fixed 2026-08-20 (deep review): orphan closes never wrote a
                # trade_journal exit -- a single-leg position that survived
                # past its entry day (e.g. a crash before EOD square-off,
                # then a restart on a LATER day) has its journal entry
                # filtered out of _single_leg_journals by _restore_state()'s
                # today-only date check, so it lands here as an "orphan"
                # even though a real open trade_journal row for it exists.
                # It got closed for real, but the row's exit_time/exit_price/
                # pnl stayed permanently NULL with no record of the close --
                # best-effort match it back by contract and close it properly.
                fill_p = self._real_fill(order, exit_p)
                await self._close_orphan_journal_if_found(contract, qty, fill_p)
            except Exception as e:
                logger.error(f"  ORPHAN CLOSE FAILED for {contract}: {e}")

        await self._notify(
            f"ORPHAN POSITION ALERT\n"
            f"Found {len(orphans)} untracked position(s) on startup (Redis likely flushed).\n"
            f"Auto-closed {closed_orphans}/{len(orphans)} position(s).\n"
            + "\n".join(
                f"  {p.get('symbol')} qty={p.get('quantity')} avg=₹{p.get('avg_price','?')}"
                for p in orphans
            )
        )

    async def _reconcile_partially_closed_multi_leg_legs(self) -> None:
        """
        Fixed 2026-08-21 (external review of credit_spread_v1/iron_condor_v1,
        "Credit Spread issue #5" -- GTT is asymmetric): a GTT backstop is
        placed on the SHORT leg only (see _place_gtt_backstop()'s docstring).
        If it fires at the exchange while this process is dead (crash,
        deploy, restart), the short leg closes for real but the long hedge
        does not. On restart, _reconcile_broker_positions() correctly does
        NOT flag the surviving long leg as an orphan -- it's still listed in
        _active_spreads/_active_condors' tracked set -- but the engine's own
        model of the structure is now wrong: it still believes both legs are
        open and will keep computing spread/condor P&L and exit rules
        assuming a short leg that no longer exists at the broker.

        This checks each tracked short leg's ACTUAL broker quantity; any
        structure whose short leg is already flat while its paired long
        leg(s) remain open is force-flattened entirely here (a lone
        surviving long leg was only ever meant as temporary insurance while
        the short was live, not a standalone bet -- "this is no longer a
        credit spread/condor, I now have a naked long option," per the
        review) and removed from active tracking, rather than left for the
        normal exit-check loop to keep mis-modeling.

        Live mode only -- PaperBroker has no GTT mechanism, so this
        divergence can't occur there (paper positions are reconstructed
        FROM engine state on restart, not the other way around -- see
        _rebuild_paper_broker_positions()).
        """
        if self.mode != TradingMode.LIVE:
            return
        try:
            broker_positions = await self.broker.get_positions()
        except Exception as e:
            logger.warning(f"Partial-close reconcile: could not fetch broker positions: {e}")
            return
        _qty = {p.get("symbol"): p.get("quantity", 0) for p in (broker_positions or [])}

        from src.market_data.option_chain import get_option_quote

        async def _flatten(contract: Optional[str]) -> None:
            if not contract or _qty.get(contract, 0) == 0:
                return
            q = _qty[contract]
            exit_p = await get_option_quote(contract, getattr(self, "_kite", None), getattr(self, "_redis", None)) or 0.0
            side = "BUY" if q < 0 else "SELL"
            logger.critical(
                f"RECONCILE: force-flattening {contract} (qty={q}) -- part of a structure "
                f"whose short leg was already closed via GTT while this process was offline."
            )
            try:
                await self.order_manager.place_order(contract, side, abs(q), exit_p, is_exit_order=True)
            except Exception as e:
                logger.error(f"RECONCILE: failed to flatten {contract}: {e}")

        for symbol, s in list(self._active_spreads.items()):
            short_c, long_c = s.get("short_contract"), s.get("long_contract")
            if short_c and _qty.get(short_c, 0) == 0 and long_c and _qty.get(long_c, 0) != 0:
                logger.critical(
                    f"RECONCILE: credit_spread {symbol} short leg {short_c} already closed "
                    f"(GTT likely fired while offline) -- flattening orphaned long leg {long_c}."
                )
                await _flatten(long_c)
                await self._cancel_gtt(s.get("gtt_id"), short_c)
                # Fixed 2026-08-21 (deep review): real-fill basis, matching
                # the entry reservation and normal exit release -- was still
                # using the stale quote-based net_credit here.
                self.risk_manager.release_deployed_capital(
                    s.get("strategy_name", "credit_spread_v1"),
                    (abs(s.get("short_strike", 0) - s.get("long_strike", 0))
                     - (s.get("short_premium", 0) - s.get("long_premium", 0)))
                    * s.get("lot_size", 0),
                )
                await self._log_trade_close(
                    journal_id=s.get("journal_id"), exit_price=0.0, pnl=0.0,
                    exit_reason=(
                        "GTT fired on short leg while process was down -- structure "
                        "force-closed on recovery; realized P&L not recoverable from this event."
                    ),
                )
                del self._active_spreads[symbol]
                await self._notify(
                    f"RECONCILE ALERT\ncredit_spread {symbol}: short leg was closed via GTT "
                    f"while offline. Long leg force-flattened on recovery."
                )

        for symbol, c in list(self._active_condors.items()):
            put_short, put_long   = c.get("put_short_contract"),  c.get("put_long_contract")
            call_short, call_long = c.get("call_short_contract"), c.get("call_long_contract")
            put_orphaned  = bool(put_short)  and _qty.get(put_short, 0)  == 0 and bool(put_long)  and _qty.get(put_long, 0)  != 0
            call_orphaned = bool(call_short) and _qty.get(call_short, 0) == 0 and bool(call_long) and _qty.get(call_long, 0) != 0
            if not (put_orphaned or call_orphaned):
                continue
            logger.critical(
                f"RECONCILE: iron_condor {symbol} had a short leg already closed via GTT "
                f"while offline (put={put_orphaned}, call={call_orphaned}) -- flattening the "
                f"entire structure."
            )
            for _c in (put_short, put_long, call_short, call_long):
                await _flatten(_c)
            await self._cancel_gtt(c.get("put_short_gtt_id"),  put_short)
            await self._cancel_gtt(c.get("call_short_gtt_id"), call_short)
            _put_wing  = abs(c.get("put_short_strike", 0)  - c.get("put_long_strike", 0))
            _call_wing = abs(c.get("call_short_strike", 0) - c.get("call_long_strike", 0))
            # Fixed 2026-08-21 (deep review): real-fill basis, matching the
            # entry reservation and normal exit release -- was still using
            # the stale quote-based net_credit here.
            _fill_credit = (
                (c.get("put_short_premium", 0) - c.get("put_long_premium", 0))
                + (c.get("call_short_premium", 0) - c.get("call_long_premium", 0))
            )
            self.risk_manager.release_deployed_capital(
                c.get("strategy_name", "iron_condor_v1"),
                (max(_put_wing, _call_wing) - _fill_credit) * c.get("lot_size", 0),
            )
            await self._log_trade_close(
                journal_id=c.get("journal_id"), exit_price=0.0, pnl=0.0,
                exit_reason=(
                    "GTT fired on a short leg while process was down -- entire structure "
                    "force-closed on recovery; realized P&L not recoverable from this event."
                ),
            )
            del self._active_condors[symbol]
            await self._notify(
                f"RECONCILE ALERT\niron_condor {symbol}: a short leg was closed via GTT "
                f"while offline. Entire structure force-flattened on recovery."
            )

    async def _close_orphan_journal_if_found(self, contract: str, qty: int, fill_price: float) -> None:
        """
        Best-effort trade_journal close for an orphaned single-leg position
        whose journal entry was filtered out of _single_leg_journals by
        _restore_state()'s today-only date check (see the 2026-08-20 fix note
        in _reconcile_broker_positions() above) -- e.g. a crash before EOD
        square-off followed by a restart on a LATER day. Without this, the
        position gets closed for real here, but the trade_journal row created
        at entry stays permanently open (exit_time/exit_price/pnl all NULL)
        forever, with no record the close ever happened.

        Multi-leg orphans are skipped -- their legs are always accounted for
        via _active_spreads/_active_condors, which have their own separate
        stale-expiry handling in _restore_state().
        """
        try:
            from src.database.connection import AsyncSessionLocal
            from src.database.models.trade_journal import TradeJournal
            from sqlalchemy import select as _select
            async with AsyncSessionLocal() as session:
                result = await session.execute(
                    _select(TradeJournal).where(
                        TradeJournal.exit_time.is_(None),
                        TradeJournal.structure_type == "SINGLE_LEG",
                        TradeJournal.contracts.contains(contract),
                    )
                )
                journal = result.scalars().first()
            if journal is None:
                return
            entry_price = float(journal.entry_price or 0)
            # Fixed 2026-11-05 (external review finding): see
            # _leg_round_trip_fees()'s docstring.
            pnl = round(
                (fill_price - entry_price) * qty
                - self._leg_round_trip_fees(qty, entry_price, fill_price, is_short=(qty < 0)),
                2,
            )
            await self._log_trade_close(
                journal_id=journal.id,
                exit_price=fill_price,
                pnl=pnl,
                exit_reason="Orphan position auto-close (engine lost tracking across a restart)",
            )
            logger.info(
                f"Orphan close: matched trade_journal id={journal.id} for {contract}, "
                f"recorded pnl=Rs{pnl:,.2f}"
            )
        except Exception as e:
            logger.error(f"Orphan close: failed to match/close trade_journal for {contract}: {e}")

    # ── Portfolio delta monitoring ─────────────────────────────────────────────

    async def _log_portfolio_delta(self) -> None:
        """
        Compute and log the aggregate directional exposure of all open spreads/condors.
        Bullish structures (BULL_PUT_SPREAD) add positive delta; bearish ones subtract.
        Iron condors are roughly delta-neutral (both wings offset).
        Logged each signal cycle for monitoring — does not block entries yet.
        """
        if not self._active_spreads and not self._active_condors:
            return
        bullish = sum(
            1 for s in self._active_spreads.values()
            if s.get("spread_type") == "BULL_PUT_SPREAD"
        )
        bearish = sum(
            1 for s in self._active_spreads.values()
            if s.get("spread_type") == "BEAR_CALL_SPREAD"
        )
        condors = len(self._active_condors)
        net_bias = bullish - bearish
        logger.info(
            f"[PortfolioDelta] spreads={len(self._active_spreads)} "
            f"(bullish={bullish}, bearish={bearish}, net_bias={net_bias:+d}) "
            f"condors={condors} (delta-neutral)"
        )

    # ── Gap check + fast exit job + GTT backstop ─────────────────────────────

    async def _check_gap_opens(self) -> None:
        """
        A: Called at 09:16:30 IST — catches overnight gap breaches before the
        first 60-second signal cycle fires (~09:17).

        A stock can gap 5–8% overnight on news/results. Without this check the
        first exit cycle would only fire at 09:17, by which point the loss from
        holding a breached short strike is already locked in.

        The existing breach detection in _check_spread_exits / _check_condor_exits
        handles the actual exit logic — we just call it 90 seconds early.
        """
        if not self._active_spreads and not self._active_condors:
            return
        logger.info(
            f"[GapCheck] Scanning {len(self._active_spreads)} spread(s) and "
            f"{len(self._active_condors)} condor(s) for overnight gap breaches..."
        )
        async with self._exit_cycle_lock:
            active_strategies = StrategyRegistry.get_active_strategies()
            await self._check_spread_exits(active_strategies)
            await self._check_condor_exits(active_strategies)

    async def _run_exit_checks_only(self) -> None:
        """
        F: 10-second exit-monitoring job.

        Runs _check_spread_exits and _check_condor_exits every 10 seconds so
        that stop-losses and profit targets are caught within 10 seconds of
        the trigger price being reached, not up to 60 seconds.

        Skips silently if the main signal cycle (or gap check) already holds the
        lock — the 1-minute cycle is the primary and should not be blocked.
        """
        if not self.is_running or not is_market_open():
            return
        if is_square_off_time():
            return
        if not self._active_spreads and not self._active_condors:
            return
        if self._exit_cycle_lock.locked():
            return  # main cycle is running — skip this tick
        async with self._exit_cycle_lock:
            active_strategies = StrategyRegistry.get_active_strategies()
            await self._check_spread_exits(active_strategies)
            await self._check_condor_exits(active_strategies)

    async def _place_gtt_backstop(
        self,
        contract: str,
        lot_size: int,
        entry_price: float,
        trigger_mult: float = 2.5,
    ) -> Optional[int]:
        """
        I: Place a Zerodha GTT buy-back order on a short leg.

        Fires automatically at the exchange if the option price rises to
        trigger_mult × entry_price. Acts as an exchange-side emergency
        backstop that still fires even if this server crashes entirely --
        NOT a guarantee the short leg exits at exactly this price (external
        review, 2026-08-14: the "server-independent emergency stop" wording
        overclaimed; a GTT is additional protection layered on top of the
        normal exit rules, not a substitute for them). The exact real-money
        trigger/fill behavior of the order_type=MARKET/product=NRML/price=0
        parameters below still needs to be verified against a live GTT that
        has actually fired in the real Zerodha account -- see
        docs/LIVE_TRADING_CHECKLIST.md A3.

        Only active in LIVE mode (paper broker has no GTT support).
        Returns the GTT trigger_id or None.
        """
        if self.mode != TradingMode.LIVE:
            return None
        kite = getattr(self, "_kite", None)
        if not kite:
            # Fixed 2026-08-07: this LIVE-mode branch previously returned
            # silently, same as the "not LIVE mode" no-op case above -- but
            # this one means we're actually in live trading with a short
            # leg open and NO kite client to place the exchange-level
            # backstop with. That's a real gap, not an expected/normal
            # condition, and deserves the same loud alert as the exception
            # path below.
            logger.critical(f"[GTT] No kite client available — backstop NOT placed for {contract}.")
            await self._notify(
                f"WARNING: GTT backstop NOT placed\nContract: {contract}\n"
                f"Reason: no kite client available\n"
                f"This position has NO server-independent exchange-level stop-loss."
            )
            return None
        trigger_price = round(entry_price * trigger_mult, 2)
        try:
            loop   = asyncio.get_running_loop()
            result = await loop.run_in_executor(
                None,
                lambda: kite.place_gtt(
                    trigger_type="single",
                    tradingsymbol=contract,
                    exchange="NFO",
                    trigger_values=[trigger_price],
                    last_price=entry_price,
                    orders=[{
                        "transaction_type": "BUY",
                        "quantity":         lot_size,
                        "order_type":       "MARKET",
                        "product":          "NRML",
                        "price":            0,
                    }],
                ),
            )
            gtt_id = result.get("trigger_id")
            logger.info(
                f"[GTT] Backstop on {contract}: trigger ₹{trigger_price:.2f} "
                f"({trigger_mult}× entry ₹{entry_price:.2f}) → GTT #{gtt_id}"
            )
            return gtt_id
        except Exception as e:
            # Fixed 2026-08-07: this only ever logged a WARNING -- easy to
            # miss in a log file nobody's actively watching, for a feature
            # whose entire purpose is "protect the position even if nobody
            # is watching" (server-independent, exchange-level backstop).
            # A silent failure here means the operator believes a short
            # option leg has exchange-level protection when it doesn't,
            # with no way to find out except by manually checking Zerodha's
            # GTT dashboard. Now escalates to a real notification, same as
            # every other genuinely dangerous state (unwind failures etc.).
            logger.critical(f"[GTT] Failed to place backstop on {contract}: {e}")
            await self._notify(
                f"WARNING: GTT backstop FAILED\nContract: {contract}\n"
                f"Error: {e}\n"
                f"This position has NO server-independent exchange-level stop-loss. "
                f"Consider closing manually or monitoring closely."
            )
            return None

    async def _cancel_gtt(self, gtt_id: Optional[int], contract: str = "") -> None:
        """I: Cancel a GTT backstop after normal exit. No-op if gtt_id is None."""
        if not gtt_id or self.mode != TradingMode.LIVE:
            return
        kite = getattr(self, "_kite", None)
        if not kite:
            return
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, lambda: kite.delete_gtt(gtt_id))
            logger.info(f"[GTT] Cancelled backstop #{gtt_id} ({contract})")
        except Exception as e:
            # GTT may have already fired (SL hit at exchange level) — not an error
            logger.debug(f"[GTT] Could not cancel #{gtt_id} ({contract}): {e}")

    # ── Exit management ───────────────────────────────────────────────────────

    async def _check_open_option_exits(
        self,
        positions: List[Dict[str, Any]],
        active_strategies: Dict[str, Any],
    ) -> None:
        """Evaluate exit rules for every open single-leg LONG option position."""
        expiry = get_near_month_expiry()
        dte    = (expiry - now_ist().replace(tzinfo=None)).days

        managed: set = set()
        for s in self._active_spreads.values():
            managed.update([s.get("short_contract", ""), s.get("long_contract", "")])
        for c in self._active_condors.values():
            managed.update([
                c.get("put_short_contract", ""), c.get("put_long_contract", ""),
                c.get("call_short_contract", ""), c.get("call_long_contract", ""),
            ])

        for pos in positions:
            contract = pos.get("symbol", "")
            # Fixed 2026-08-13: the whole per-position body is now wrapped in
            # try/except. Previously, an exception anywhere in here (e.g. the
            # Decimal/float fill_price TypeError fixed 2026-08-12) propagated
            # all the way up through run_signal_cycle and aborted the ENTIRE
            # 1-minute cycle -- not just the exit check for this one contract,
            # but every remaining position's exit check, and every entry
            # signal that would have run afterward in the same cycle. One bad
            # position should delay ITS OWN exit to next cycle, not everyone
            # else's.
            try:
                qty      = pos.get("quantity", 0)
                entry_p  = float(pos.get("avg_price") or 0)
                if qty <= 0 or entry_p <= 0 or contract in managed:
                    continue

                underlying = self._get_underlying_from_contract(contract)
                if not underlying:
                    continue

                # Fixed 2026-08-21 (incident: KAYNES26SEP3900CE exited at
                # -67% instead of the intended -50% hard stop, 2026-08-21
                # 12:55-13:01, during a ~6-minute Zerodha connectivity blip).
                # This used to `continue` here on stale/missing underlying
                # market data -- skipping the ENTIRE exit check for the
                # position, including the plain premium-based hard stop
                # (and the DTE/overnight-position forced-close checks
                # below), none of which actually need the underlying's
                # indicator data at all -- they only need the option's own
                # quote, fetched separately just below via a DIFFERENT data
                # path (get_option_quote() hits the option's own Zerodha
                # quote endpoint directly, independent of the underlying's
                # cached tick pipeline) that was never even being reached
                # because this `continue` fired first. By the time the
                # underlying's data recovered, the position had already
                # fallen 17 points past the intended stop.
                #
                # Now: a stale/missing market_data degrades to an empty
                # dict instead of aborting the check. Every downstream
                # `market_data.get(...)` below already treats a missing
                # field as "skip that specific conditional exit" (the
                # established convention for every EMA/ADX/structural-
                # invalidation check in manage_position() -- e.g. "if
                # ema_fast is not None and ema_slow is not None"), so those
                # indicator-dependent exits correctly stay paused during an
                # outage, while the premium-based hard stop/target/trailing/
                # breakeven checks -- and the DTE/overnight force-close
                # checks -- keep running off the option's own quote.
                #
                # Paired with a one-time visibility alert if staleness
                # persists past _STALE_DATA_ALERT_SECONDS while a position
                # is open, so a human notices a prolonged outage well
                # before it does real damage -- this alert is purely
                # informational, not itself a trading decision.
                _raw_market_data = await self._get_market_data(underlying)
                _now_naive = now_ist().replace(tzinfo=None)
                if _raw_market_data is None:
                    _since = self._stale_data_since.setdefault(underlying, _now_naive)
                    _stale_secs = (_now_naive - _since).total_seconds()
                    if (
                        _stale_secs >= self._STALE_DATA_ALERT_SECONDS
                        and underlying not in self._stale_data_alerted
                    ):
                        self._stale_data_alerted.add(underlying)
                        logger.critical(
                            f"Market data for {underlying} has been stale for "
                            f"{_stale_secs:.0f}s while position {contract} is open."
                        )
                        await self._notify(
                            f"DATA STALENESS ALERT\n{underlying}: market data stale for "
                            f"{_stale_secs:.0f}s+ while position {contract} is open.\n"
                            "Premium-based stop/target/trailing exits are still running "
                            "off the option's own quote where available; EMA/ADX/"
                            "structural-invalidation exits are paused until fresh data "
                            "returns."
                        )
                else:
                    self._stale_data_since.pop(underlying, None)
                    self._stale_data_alerted.discard(underlying)
                market_data = _raw_market_data or {}

                atr = float(market_data.get("atr14", 0))
                from src.market_data.option_chain import get_option_quote
                _live_p = await get_option_quote(contract, getattr(self, "_kite", None), getattr(self, "_redis", None))
                if _live_p and _live_p > 0:
                    current_p = _live_p
                elif atr > 0:
                    current_p = estimate_option_premium(atr, dte)
                else:
                    current_p = entry_p

                peak = self._peak_premiums.get(contract, entry_p)
                if current_p > peak:
                    self._peak_premiums[contract] = current_p
                    peak = current_p

                # Fixed 2026-09-10 (user request): a SEPARATE, additional
                # profit-booking rule for intraday (single-leg) positions --
                # once a position's absolute profit (Rs, not %) first
                # reaches PROFIT_BOOKING_ACTIVATION_RS, track its peak
                # profit every cycle (~1 min, this method's own cadence) and
                # persist it (see _persist_state()/_restore_state()) the
                # same way _peak_premiums already is. Runs ALONGSIDE the
                # existing pct-based trailing_stop_pct/breakeven_activation_pct
                # logic in manage_position() below, not in place of it --
                # whichever check fires first closes the position. The
                # actual "has it dropped 35% from peak, exit" decision is
                # made by the strategy itself (momentum.py/ema_crossover.py),
                # this just maintains the activation-gated peak and hands it
                # over as plain data, same separation of concerns as `peak`
                # (premium peak) above.
                _current_profit_rs = (current_p - entry_p) * qty
                if _current_profit_rs >= self._PROFIT_BOOKING_ACTIVATION_RS:
                    _prior_profit_peak = self._peak_profits.get(contract)
                    if _prior_profit_peak is None or _current_profit_rs > _prior_profit_peak:
                        self._peak_profits[contract] = _current_profit_rs
                peak_profit_rs = self._peak_profits.get(contract)

                exit_reason: Optional[str] = None
                # Fixed 2026-08-20 (deep review): force-close any position
                # restored from a PREVIOUS day -- single-leg positions must
                # ALWAYS close same-day (_square_off_all's own "ALWAYS close,
                # overnight gap risk" contract), so surviving past that means
                # a crash before EOD square-off. See _restore_state()'s fix
                # note for why this is no longer silently dropped instead.
                _jrnl_date = self._single_leg_journals.get(contract, {}).get("date")
                if _jrnl_date and _jrnl_date != now_ist().date().isoformat():
                    exit_reason = f"Restored from a previous day ({_jrnl_date}) — overnight position, force-closing"
                elif dte < 4:
                    # Note (2026-09-25 audit): currently unreachable in
                    # practice -- `expiry`/`dte` above come from
                    # get_near_month_expiry(), which guarantees dte >= 7 by
                    # rolling to next month itself once fewer than 7 days
                    # remain (see its docstring in core/utils.py). Since
                    # single-leg positions always close same-day (the
                    # _jrnl_date branch above already force-closes anything
                    # that somehow survives past today), this branch would
                    # only ever fire if that 7-day rollover floor were
                    # independently lowered below 4 in the future. Left in
                    # place deliberately as dormant defense-in-depth for that
                    # scenario rather than removed, but flagging explicitly
                    # here (rather than leaving the coupling unstated) so a
                    # future change to that floor doesn't silently and
                    # unexpectedly activate or deactivate this path.
                    exit_reason = f"DTE={dte} — entering illiquid expiry window"

                # Resolve the strategy that actually OPENED this position (via the
                # strategy_name recorded in _single_leg_journals at entry) rather
                # than assuming EMA Crossover — that assumption held only while it
                # was the sole single-leg strategy. Now that momentum_v1 also opens
                # single-leg positions, using the wrong strategy's manage_position()
                # would apply the wrong SL/TP/trailing thresholds to it.
                owner_info = self._single_leg_journals.get(contract, {})
                owner_strategy = active_strategies.get(owner_info.get("strategy_name", ""))
                if owner_strategy is None:
                    # Fallback for a position somehow missing its journal entry —
                    # matches the old EMA-only assumption as a safe default.
                    owner_strategy = next(
                        (s for s in active_strategies.values()
                         if s.__class__.__name__ == "EMACrossoverStrategy"), None
                    )

                # Fixed 2026-08-21 (external review, round 2 -- sections
                # 22-23): running MFE/MAE, mutated in place on owner_info
                # (the same dict object stored in _single_leg_journals, so
                # this update persists without a separate write-back) and
                # written to trade_journal at exit. Runs regardless of
                # exit_reason -- a position being force-closed this cycle
                # should still get its final excursion recorded.
                _is_call = contract.endswith("CE")
                _entry_u = owner_info.get("entry_underlying_price")
                _u_now   = market_data.get("close")
                if _entry_u and _u_now:
                    _u_move_pct = (_u_now - _entry_u) / _entry_u * 100
                    _u_fav_pct  = _u_move_pct if _is_call else -_u_move_pct
                    owner_info["mfe_underlying_pct"] = max(owner_info.get("mfe_underlying_pct", 0.0) or 0.0, _u_fav_pct)
                    owner_info["mae_underlying_pct"] = min(owner_info.get("mae_underlying_pct", 0.0) or 0.0, _u_fav_pct)
                _opt_move_pct = (current_p - entry_p) / entry_p * 100
                owner_info["mfe_option_pct"] = max(owner_info.get("mfe_option_pct", 0.0) or 0.0, _opt_move_pct)
                owner_info["mae_option_pct"] = min(owner_info.get("mae_option_pct", 0.0) or 0.0, _opt_move_pct)

                # Added 2026-10-21: feeds MomentumStrategy's stall exit.
                # None (not 0) when entry_timestamp is missing -- e.g. a
                # position restored from before this field existed -- so
                # the check skips gracefully rather than firing on a
                # fabricated "0 minutes since entry."
                _minutes_since_entry = None
                _entry_ts_raw = owner_info.get("entry_timestamp")
                if _entry_ts_raw:
                    try:
                        _entry_dt = datetime.fromisoformat(_entry_ts_raw)
                        _minutes_since_entry = (now_ist() - _entry_dt).total_seconds() / 60.0
                    except (ValueError, TypeError):
                        _minutes_since_entry = None

                if exit_reason is None and owner_strategy is not None:
                    result = owner_strategy.manage_position(
                        {
                            "avg_price": entry_p,
                            "peak_premium": peak,
                            # Added 2026-10-21 -- feed MomentumStrategy's
                            # stall exit; unused (no-op) by strategies that
                            # don't check them.
                            "minutes_since_entry": _minutes_since_entry,
                            "mfe_option_pct":      owner_info.get("mfe_option_pct"),
                            # Fixed 2026-09-10 (user request): feeds the
                            # additional Rs-profit-booking exit (see the
                            # engine-side tracking above and this dict's
                            # consumer in manage_position()); peak_profit_rs
                            # is None until this position's profit has
                            # crossed the activation floor at least once.
                            "quantity":       qty,
                            "peak_profit_rs": peak_profit_rs,
                            # Fixed 2026-09-15 (bug hunt following the RVOL
                            # incident review): current_adx used to be handed
                            # over with no validity flag, unlike every
                            # ADX-gated ENTRY check in this file (all of
                            # which read adx_valid alongside adx14 -- see
                            # ltp_poller.py's adx14=0.0 sentinel convention,
                            # "insufficient history" is NOT a real low
                            # reading). momentum_v1's weakening-trend-stop
                            # and trend-exhaustion EXIT checks had no such
                            # guard, so a momentarily-unconfirmable ADX
                            # (0.0 sentinel) could force-close a position --
                            # the trend-exhaustion check explicitly fires
                            # "regardless of premium P&L" -- purely because
                            # ADX was unmeasurable that cycle, not because
                            # the trend actually weakened.
                            "current_adx": market_data.get("adx14"),
                            "current_adx_valid": market_data.get("adx_valid"),
                            # For the VOLATILE crash-catching reversal exit (see
                            # EMACrossoverStrategy.manage_position() /
                            # MomentumStrategy.adx_exit_threshold_volatile) — both
                            # unused by strategies that don't check them, so this
                            # is a no-op addition for anything else.
                            "current_ema_fast": market_data.get("ema20"),
                            "current_ema_slow": market_data.get("ema50"),
                            # Added 2026-08-20 (external review integration) --
                            # feeds MomentumStrategy's underlying-based
                            # structural invalidation exit; unused (no-op) by
                            # strategies that don't check it.
                            "current_close":    market_data.get("close"),
                            "is_call":          contract.endswith("CE"),
                            "entry_regime":     owner_info.get("entry_regime"),
                            # Added 2026-08-21 (external review, round 2) --
                            # feeds MomentumStrategy's underlying-based
                            # stop/target; unused (no-op) by strategies that
                            # don't check them.
                            "entry_underlying_price": owner_info.get("entry_underlying_price"),
                            "entry_atr":              owner_info.get("entry_atr"),
                            # Added 2026-08-27 (trade review) -- lets
                            # EMACrossoverStrategy.manage_position() track its
                            # EMA-reversal bar-confirmation state per open
                            # position; unused (no-op) by strategies that
                            # don't check them.
                            "contract":     contract,
                            "ohlc_bar_key": market_data.get("ohlc_bar_key"),
                        },
                        current_p,
                    )
                    if result == "EXIT":
                        pnl_pct = (current_p - entry_p) / entry_p * 100
                        exit_reason = (
                            f"{owner_strategy.name} entry=Rs{entry_p:.2f} "
                            f"now=Rs{current_p:.2f} ({pnl_pct:+.1f}%)"
                        )
                        # 2026-11-18: which specific manage_position() EXIT
                        # branch fired -- momentum_v1 only for now (see its
                        # matching comment); absent/None for strategies that
                        # don't set it (e.g. ema_crossover_v1), so this is a
                        # no-op append there. Appended, not a replacement --
                        # nothing that already parses this string's existing
                        # "{strategy} entry=... now=..." prefix breaks.
                        _exit_tag = getattr(owner_strategy, "_last_exit_tag", None)
                        if _exit_tag:
                            exit_reason += f" [{_exit_tag}]"

                if exit_reason:
                    await self._execute_single_leg_exit(contract, qty, entry_p, current_p, exit_reason)
            except Exception as exc:
                logger.error(f"Exit-check error [{contract}]: {exc} -- will retry next cycle")

    async def _execute_single_leg_exit(
        self, contract: str, qty: int, entry_p: float, current_p: float, exit_reason: str,
    ) -> bool:
        """
        Shared exit-execution logic for a single-leg position: places the
        SELL order, journals the close, releases deployed capital, and
        notifies. Factored out of _check_open_option_exits() so
        close_single_leg_position() (manual/admin close) can reuse the exact
        same path instead of a raw DB edit — PaperBroker's position ledger
        and balance live in the running process's memory, not the DB, so a
        SQL-only "fix" wouldn't actually close the position from the
        engine's point of view. Returns True if the exit succeeded.
        """
        logger.info(f"EXIT [{contract}]: {exit_reason}")
        # Peeked (not popped) before the order call: a CLOSING order's
        # product type must match the ORIGINAL position's at Zerodha (see
        # ZerodhaBroker._product_for()), so this needs the same
        # strategy_name the entry used, not just entries.
        _owner_strategy = self._single_leg_journals.get(contract, {}).get("strategy_name")

        # Fixed 2026-08-21 (deep review): check a prior cycle's still-
        # unresolved PENDING_VERIFICATION order before resubmitting -- see
        # _resolve_pending_exit_order()'s docstring for why a naive
        # resubmit here risks a duplicate closing order at the broker.
        db_order = None
        _pending_id = _pending_exits(self).get(contract)
        if _pending_id is not None:
            state, pend_order = await self._resolve_pending_exit_order(_pending_id)
            if state == "still_pending":
                return False
            _pending_exits(self).pop(contract, None)
            await self._persist_state()
            if state == "resolved_ok":
                db_order = pend_order
            # resolved_bad or none -> fall through, submit fresh below

        if db_order is None:
            db_order = await self.order_manager.place_order(
                contract, "SELL", abs(qty), current_p, is_exit_order=True, strategy_name=_owner_strategy,
            )
            if db_order is not None and getattr(db_order, "order_status", "") == "PENDING_VERIFICATION":
                _pending_exits(self)[contract] = db_order.id
                await self._persist_state()
                logger.warning(f"EXIT PENDING_VERIFICATION [{contract}]: outcome unknown — will re-check next cycle")
                return False

        if not (db_order and db_order.order_status not in ("REJECTED_BY_RISK", "FAILED")):
            logger.error(f"EXIT FAILED [{contract}]: order rejected or failed — will retry next cycle")
            return False

        self._peak_premiums.pop(contract, None)
        self._peak_profits.pop(contract, None)
        # Fixed 2026-08-06: was getattr(db_order, "avg_price", ...) -- the
        # Order model's real column is fill_price (see database/models/
        # order.py); "avg_price" doesn't exist on it at all, so this always
        # silently fell back to current_p (the pre-slippage quoted price)
        # instead of the real PaperBroker fill. Confirmed live: POWERGRID's
        # exit today recorded pnl=+190 (from the quote) while the real fill
        # (with slippage + fees on both legs) worked out to roughly -770 --
        # every single-leg trade_journal.pnl this system has ever recorded
        # was blind to execution slippage entirely, not just this one.
        # Fixed 2026-08-12: db_order.fill_price is a SQLAlchemy Numeric column
        # -- comes back as decimal.Decimal, not float. Every arithmetic use
        # below (and at every other fill_price call site in this file) mixed
        # it with plain floats, raising an uncaught TypeError that crashed
        # the entire signal cycle (not just this exit) -- confirmed live:
        # 5 crashes across 2026-08-10/11/12, each one leaving its trade_journal
        # row's exit_time/exit_price/pnl permanently NULL because everything
        # after this line (the journal pop, _log_trade_close, capital release)
        # never ran, even though the SELL order itself had already filled.
        _fill_p = self._real_fill(db_order, current_p)
        _slip   = abs(_fill_p - current_p)
        # Fixed 2026-11-05 (external review finding): pnl used to be pure
        # price delta, gross of the real brokerage/STT/exchange/GST/SEBI/
        # stamp fees PaperBroker already deducts from its own balance on
        # both the entry and this exit order -- see _leg_round_trip_fees()'s
        # docstring for the full history.
        pnl = (_fill_p - entry_p) * abs(qty) - self._leg_round_trip_fees(qty, entry_p, _fill_p)

        # Write exit to trade_journal so PnL appears in analytics + dashboard
        info = self._single_leg_journals.pop(contract, None)
        if info:
            md = await self._get_market_data(info["underlying"])
            await self._log_trade_close(
                journal_id=info["journal_id"],
                exit_price=_fill_p,
                pnl=pnl,
                exit_reason=exit_reason,
                market_data=md,
                total_slippage_pts=round(_slip, 4) if _slip > 0 else None,
                underlying_mfe_pct=info.get("mfe_underlying_pct"),
                underlying_mae_pct=info.get("mae_underlying_pct"),
                option_mfe_pct=info.get("mfe_option_pct"),
                option_mae_pct=info.get("mae_option_pct"),
            )
            self.risk_manager.release_deployed_capital(
                info.get("strategy_name", "ema_crossover_v1"), entry_p * abs(qty),
            )
            # EXPERIMENT (2026-10-22, data-driven): routes into the same
            # _exited_today same-day re-entry block _process_credit_spread()/
            # _process_iron_condor() already use -- by realized pnl sign,
            # same convention as their own "adverse vs profit bucket" routing
            # (see matching comment in _check_spread_exits), not by scanning
            # exit_reason text.
            if pnl < 0:
                self._exited_today.add((info.get("strategy_name", "ema_crossover_v1"), info["underlying"]))
            await self._persist_state()

        await self._notify(
            f"POSITION CLOSED\nContract: {contract}\n"
            f"Reason: {exit_reason}\n"
            f"Entry: Rs{entry_p:.2f} -> Exit: Rs{current_p:.2f}\n"
            f"Est. PnL: Rs{pnl:,.2f}"
        )
        return True

    async def close_single_leg_position(self, contract: str, reason: str) -> bool:
        """
        Manually force-close an open single-leg position outside the normal
        per-cycle exit-rule evaluation — e.g. to correct a position that
        references an invalid contract symbol (wrong strike interval, etc.)
        and can therefore never receive a real quote or fire a normal exit
        condition against real data. Uses the same real-quote-first,
        ATR-estimate-fallback pricing as every other exit path. Returns True
        if a matching open position was found and closed.
        """
        info = self._single_leg_journals.get(contract)
        if not info:
            return False
        positions = await self._safe_get_positions()
        pos = next((p for p in positions if p.get("symbol") == contract), None)
        if not pos:
            return False
        qty     = pos.get("quantity", 0)
        entry_p = float(pos.get("avg_price") or 0)

        market_data = await self._get_market_data(info["underlying"]) or {}
        atr = float(market_data.get("atr14", 0))
        expiry = get_near_month_expiry()
        dte = (expiry - now_ist().replace(tzinfo=None)).days

        from src.market_data.option_chain import get_option_quote
        _live_p = await get_option_quote(contract, getattr(self, "_kite", None), getattr(self, "_redis", None))
        if _live_p and _live_p > 0:
            current_p = _live_p
        elif atr > 0:
            current_p = estimate_option_premium(atr, dte)
        else:
            current_p = entry_p

        return await self._execute_single_leg_exit(contract, qty, entry_p, current_p, reason)

    # ── Cross-strategy contract-collision guard (added 2026-08-13, ─────────
    # consolidated into shared helpers 2026-08-13) ──────────────────────────
    #
    # A single-leg strategy (ema_crossover_v1/momentum_v1) picking a
    # contract independently of an already-open spread/condor leg on the
    # same underlying is silently harmless in paper mode (each strategy's
    # fills are simulated independently) but corrupts real position/margin
    # accounting once live -- Zerodha nets one position per contract per
    # account, it has no concept of "strategy-owned" quantity. Confirmed
    # live: ema_crossover_v1 bought and sold BAJFINANCE26SEP1190CE on
    # 2026-08-13 while credit_spread_v1 was already holding that exact
    # contract open as a spread's long leg.
    #
    # Used by both entry directions (_process_signal for single-leg vs.
    # _process_credit_spread/_process_iron_condor for multi-leg) -- kept as
    # two small shared methods rather than inline checks at each of the 3
    # entry sites, so a future 4th entry path calling these has the same
    # guard available instead of needing to remember to reimplement it.

    def _has_active_multi_leg_structure(self, symbol: str) -> bool:
        return symbol in self._active_spreads or symbol in self._active_condors

    def _has_open_single_leg_position(self, symbol: str) -> bool:
        return any(v.get("underlying") == symbol for v in self._single_leg_journals.values())

    @staticmethod
    def _real_fill(order, fallback: float) -> float:
        """
        The real broker/PaperBroker fill price if the order carries one,
        else the pre-trade quote/estimate `fallback`. Always returns
        float -- order.fill_price is a SQLAlchemy Numeric column (Decimal
        when populated), and mixing Decimal with float elsewhere in a P&L
        calc has crashed the live signal cycle before (2026-08-12).

        Shared by every entry/exit site that needs "what did this actually
        fill at" instead of "what did we expect/quote" -- extracted
        2026-08-13 from ~13 inlined copies of the same expression, found
        during a review pass (this exact bug class -- using the quote
        instead of the real fill -- had already been independently found
        and fixed piecemeal at 6+ call sites earlier the same day; a
        single named helper makes the next new entry/exit path use the
        right one by default instead of by copy-paste).
        """
        return float(getattr(order, "fill_price", None) or fallback)

    @staticmethod
    def _leg_round_trip_fees(
        qty: int, entry_price: float, exit_price: float, is_short: bool = False,
    ) -> float:
        """
        Fixed 2026-11-05 (external review finding): trade_journal.pnl has
        always been computed as (exit_fill - entry_fill) * qty -- real
        slippage-adjusted fills on both sides, but never the brokerage/
        STT/exchange/GST/SEBI/stamp fees PaperBroker separately deducts
        from its own balance on every order (confirmed: self.balance does
        subtract them; the persisted journal pnl never did). Every win
        rate / profit factor / rolling-PF figure surfaced by this codebase
        has therefore been gross of fees, not net.

        Recomputed analytically here rather than persisted at entry time --
        _transaction_fees(side, qty, price) is a pure function of inputs
        already on hand at every pnl call site (entry_price/exit_price/
        qty), so there's nothing to look up or migrate. is_short=True for
        a SELL-to-open/BUY-to-close leg (credit_spread/iron_condor short
        legs); False (default) for the ordinary BUY-to-open/SELL-to-close
        single-leg case. Only correct for PAPER mode's own fee model --
        LIVE mode would need the broker's actual confirmed fee, a separate
        concern for whenever this system actually starts placing real
        orders (still paper-only as of this fix).
        """
        from src.paper_trading.paper_broker import PaperBroker
        entry_side = "SELL" if is_short else "BUY"
        exit_side  = "BUY" if is_short else "SELL"
        qty = abs(qty)
        return (
            PaperBroker._transaction_fees(entry_side, qty, entry_price)
            + PaperBroker._transaction_fees(exit_side, qty, exit_price)
        )

    @staticmethod
    def _find_non_crowded_strike_within_delta_tolerance(
        oi_data, opt: str, base_strike: float, interval: float,
        target_delta: float, underlying_price: float, dte: int, sigma: float,
        max_steps: int = 3, delta_tol: float = 0.08,
    ) -> Optional[float]:
        """
        Fixed 2026-08-21 (external review of credit_spread_v1/iron_condor_v1,
        "Credit Spread issue #1"): when the originally-computed short strike
        sits at a crowded OI level, this used to move exactly 1 interval
        further OTM unconditionally, with no check that the RESULTING delta
        was still close to the original target -- e.g. a 20-delta target
        could silently become an actual 14-delta or 25-delta strike,
        depending on strike interval/volatility surface, changing the
        position's real risk profile without anyone deciding that.

        Now searches up to max_steps further OTM intervals, recalculating
        the real Black-Scholes delta at each candidate (via the same
        bs_delta() used by find_delta_strike() itself) and returns the first
        one that's both non-crowded AND within delta_tol of target_delta.
        Returns None (fail closed -- the caller should skip the entry) if no
        acceptable strike is found in range, consistent with this
        codebase's convention for explicitly-chosen entry-risk parameters.
        """
        from src.market_data.nse_oi import is_strike_crowded
        from src.market_data.option_chain import bs_delta
        T = max(dte, 1) / 365.0
        direction = -1 if opt == "PE" else 1
        for step in range(1, max_steps + 1):
            candidate = base_strike + direction * step * interval
            if candidate <= 0:
                continue
            if is_strike_crowded(candidate, oi_data, opt):
                continue
            actual_delta = bs_delta(underlying_price, candidate, T, sigma, opt)
            if abs(abs(actual_delta) - abs(target_delta)) <= delta_tol:
                return candidate
        return None

    @staticmethod
    def _resolved_strike_delta_ok(
        strike: float, opt: str, target_delta: float,
        underlying_price: float, dte: int, sigma: float, delta_tol: float = 0.15,
    ) -> bool:
        """
        Fixed 2026-08-21 (external review): _resolve_contract() can itself
        silently snap a candidate strike to a different, actually-listed
        real strike (see its own docstring: "strike_to_use equals
        candidate_strike unless the cache had to snap to a different,
        actually-listed strike") -- this can happen on EVERY entry, not
        just the crowded-OI-avoidance path already delta-verified via
        _find_non_crowded_strike_within_delta_tolerance(). The FINAL, real
        short strike actually being traded was never re-checked against the
        original delta target -- a real, if usually small, gap between
        "what we computed" and "what we actually sold." Verifies the actual
        resolved strike's real Black-Scholes delta is still within
        delta_tol of the original target.

        EXPERIMENT (2026-10-09, explicit user instruction: "iron_condor &
        credit_spread are my main strategies... we need trades in
        iron_condor"): widened 0.08 -> 0.15. Confirmed live: GAIL's
        resolved put-short strike was rejected here right after clearing
        every other iron_condor_v1 gate (pool, ADX, event calendar,
        liquidity, wing-credit, expiry resolution) -- this delta-accuracy
        check was the next thing in line. Restore 0.08 after reviewing
        case-by-case losses.
        """
        from src.market_data.option_chain import bs_delta
        T = max(dte, 1) / 365.0
        actual_delta = bs_delta(underlying_price, strike, T, sigma, opt)
        return abs(abs(actual_delta) - abs(target_delta)) <= delta_tol

    def _audit_gate(self, strategy_name: str, gate: str) -> None:
        """Increment the (strategy, gate) counter -- see _signal_gate_stats'
        docstring in __init__. Called at each entry-gate checkpoint in
        _process_signal with the gate the candidate just reached/passed."""
        self._signal_gate_stats.setdefault(strategy_name, {})
        self._signal_gate_stats[strategy_name][gate] = (
            self._signal_gate_stats[strategy_name].get(gate, 0) + 1
        )

    def get_signal_audit_report(self) -> Dict[str, Dict[str, int]]:
        """Per-strategy, per-gate counts of how many candidate signals
        reached each entry gate since this process started. Read-only
        snapshot -- see _signal_gate_stats' docstring in __init__ for why
        this exists and its limitations (in-memory, resets on restart)."""
        return {k: dict(v) for k, v in self._signal_gate_stats.items()}

    async def _flush_gate_audit_snapshot(self) -> None:
        """
        Persist the current _signal_gate_stats snapshot to
        gate_audit_snapshot -- one row per (strategy, gate), called once per
        signal cycle (not once per candidate/gate-check -- that would be
        hundreds of writes/minute for no real benefit, since the in-memory
        counters below already accumulate the SAME information; this just
        checkpoints them so a restart or a "why didn't X trade this week"
        question doesn't depend on grepping raw logs).

        Added 2026-09-03 (external review): _signal_gate_stats already
        existed but was in-memory only. A failure here must never affect
        trading -- this is pure observability, logged and swallowed like
        every other non-critical background write in this file.
        """
        if not self._signal_gate_stats:
            return
        try:
            from src.database.connection import AsyncSessionLocal
            from src.database.models.gate_audit import GateAuditSnapshot
            from src.database.repositories.base import BaseRepository
            repo = BaseRepository(GateAuditSnapshot, AsyncSessionLocal)
            snapshot_time = now_ist().replace(tzinfo=None)
            for strategy_name, gates in self._signal_gate_stats.items():
                for gate, pass_count in gates.items():
                    await repo.create({
                        "snapshot_time": snapshot_time,
                        "strategy_name": strategy_name,
                        "gate":          gate,
                        "pass_count":    pass_count,
                    })
        except Exception as exc:
            logger.debug(f"[GateAudit] snapshot flush failed (non-critical): {exc}")

    @staticmethod
    def _classify_signal_error(exc: Exception, last_gate: Optional[str]) -> str:
        """
        Best-effort error category for an exception raised somewhere inside
        one _process_signal() call -- 2026-09-15, external review
        ("structured error classification"): "an exception can look like an
        ordinary rejected trade" without this. SignalDecisionTrace already
        solves the core complaint (final_decision="ERROR" is a distinct
        value from "REJECTED"); this adds a coarser WHAT-KIND-OF-error on
        top, packed into the existing `detail` field rather than a new
        column (avoids an Alembic migration for a refinement).

        Necessarily approximate, same accepted-limitation spirit as
        last_gate_reached itself: classification is derived from (a) the
        exception's own type/module (network/broker-shaped errors are
        identifiable regardless of when they hit) and (b) how far the
        diff-based trace got before failing (see _record_signal_trace) --
        not from tagging the actual raise site, which would mean
        instrumenting _process_signal's internals (deliberately avoided,
        see SignalDecisionTrace's model docstring).
        """
        exc_type = type(exc).__name__
        exc_module = type(exc).__module__ or ""
        if (
            isinstance(exc, (ConnectionError, TimeoutError, OSError))
            or "kite" in exc_module.lower() or "kiteconnect" in exc_module.lower()
            or "Kite" in exc_type or "Broker" in exc_type
        ):
            return "BROKER_ERROR"
        if last_gate is None:
            # Failed before even signal_generated -- market-data fetch/
            # parse, or a bug inside generate_signal() itself. Can't
            # distinguish the two without instrumenting _process_signal's
            # internals (see docstring above).
            return "DATA_OR_STRATEGY_ERROR"
        if last_gate in ("dte_passed", "rvol_passed", "adx_passed", "rs_passed", "mtf_passed",
                          "lot_size_passed", "vix_passed", "iv_rank_passed", "direction_passed",
                          "event_calendar_passed"):
            return "GATE_ERROR"
        if last_gate in ("lot_passed", "contract_resolved"):
            return "OPTION_CHAIN_ERROR"
        if last_gate == "margin_passed":
            return "RISK_ERROR"
        return "UNKNOWN_ERROR"

    def _compute_trade_quality_score(self) -> Optional[int]:
        """
        0-100 diagnostic score for the candidate _process_signal() just
        finished evaluating (REJECTED or ENTERED only -- see
        _record_signal_trace()'s caller). Added 2026-09-16 ("Trade Quality
        Layer" v1 of 3, external review round 2 Part 2).

        Reads self._last_signal_metrics, populated inline by the RVOL/ADX/
        RS/MTF checks in _process_signal() as each is actually reached --
        same scratch-dict pattern as _last_gate_rejection (see that
        attribute's docstring: only one _process_signal() call is ever in
        flight per engine instance, so there's no concurrent-overwrite
        risk). A candidate rejected early (e.g. at RVOL) never reaches
        ADX/RS/MTF, so those components score at a neutral midpoint rather
        than zero -- "never checked" is not the same as "failed."

        Deliberately NOT a gate: the PDF's own worked example uses a 55/100
        cutoff, but that number isn't backtested against this system's real
        candidates. Recording it on every REJECTED/ENTERED trace row lets
        score-vs-actual-outcome be studied first (paired with
        RejectedSignalOutcome's forward-return tracking) before any future
        decision to use it to block a trade outright.
        """
        m = self._last_signal_metrics
        if not m.get("signal"):
            return None

        adx = m.get("adx")
        adx_score = 12.0 if adx is None else max(0.0, min(25.0, (adx - 15.0) / 25.0 * 25.0))

        rvol = m.get("rvol")
        rvol_score = 10.0 if rvol is None else max(0.0, min(20.0, (rvol - 0.5) / 2.0 * 20.0))

        _REGIME_SCORE = {"TRENDING": 20.0, "VOLATILE": 12.0, "RANGE_BOUND": 10.0, "LOW_VOL": 10.0}
        regime_score = _REGIME_SCORE.get(m.get("regime"), 5.0)

        rs_rank = m.get("rs_rank")
        rs_total = m.get("rs_total")
        # BUY wants rank near 1 (strongest vs NIFTY); SELL wants rank near
        # rs_total (weakest vs NIFTY) -- mirror it onto the same 1=best scale.
        if rs_rank is not None and m.get("signal") == "SELL" and rs_total:
            rs_rank = rs_total - rs_rank + 1
        if rs_rank is None:
            rs_score = 10.0
        elif rs_rank <= 5:
            rs_score = 20.0
        elif rs_rank <= 10:
            rs_score = 15.0
        elif rs_rank <= 20:
            rs_score = 10.0
        else:
            rs_score = 5.0

        mtf_agree = m.get("mtf_agree")
        mtf_spread = m.get("mtf_spread_pct")
        if mtf_agree is None:
            mtf_score = 8.0
        elif mtf_agree:
            mtf_score = 15.0
        elif mtf_spread is not None and mtf_spread < 0.3:
            mtf_score = 7.0  # weak opposition, allowed through -- partial credit
        else:
            mtf_score = 0.0

        return round(adx_score + rvol_score + regime_score + rs_score + mtf_score)

    async def _record_signal_trace(
        self, strategy_name: str, symbol: str, regime: Optional[str],
        gates_before: Dict[str, int], exception: Optional[Exception] = None,
    ) -> None:
        """
        Persist ONE signal_decision_trace row for (strategy_name, symbol)
        this cycle -- WHY this specific candidate entered or got rejected,
        complementing GateAuditSnapshot's cumulative per-strategy counts.
        See SignalDecisionTrace's model docstring for the full design
        rationale (diff-based, not threaded through _process_signal).

        Called by the signal-cycle loop immediately around each
        _process_signal() call with a before-snapshot of
        self._signal_gate_stats[strategy_name] (copied BEFORE the call).
        Pure observability -- a failure here must never affect trading, same
        convention as _flush_gate_audit_snapshot().
        """
        try:
            gates_after = self._signal_gate_stats.get(strategy_name, {})
            reached = [
                g for g in gates_after
                if gates_after.get(g, 0) > gates_before.get(g, 0)
            ]
            # Trade Quality Score (2026-09-16) -- only meaningful for a real
            # BUY/SELL candidate that actually reached generate_signal();
            # _compute_trade_quality_score() itself returns None otherwise.
            # Computed once here (rather than per-branch) so both the
            # REJECTED branch's RejectedSignalOutcome row and the trace row
            # below use the identical value. See that method's docstring
            # for why this is observational, not a gate.
            quality_score = self._compute_trade_quality_score()
            if exception is not None:
                final_decision = "ERROR"
                last_gate = max(reached, key=_CANONICAL_GATE_ORDER.index) if reached else None
                _category = self._classify_signal_error(exception, last_gate)
                detail = f"[{_category}] {exception}"[:255]
            elif not reached:
                # Strategy didn't act on this symbol at all this cycle --
                # generate_signal() returned HOLD, the strategy is currently
                # paused, or market data wasn't live yet. Cannot distinguish
                # which without touching _process_signal's internals (see
                # model docstring's accepted limitation).
                final_decision, last_gate, detail = "NO_SIGNAL", None, None
            elif "trade_placed" in reached:
                final_decision, last_gate, detail = "ENTERED", "trade_placed", None
            else:
                final_decision = "REJECTED"
                last_gate = max(reached, key=_CANONICAL_GATE_ORDER.index)
                # Fixed 2026-09-16 (external review round 2, "make
                # SignalDecisionTrace more granular"): _last_gate_rejection
                # (set by the RVOL/ADX/RS/MTF threshold checks themselves,
                # right before their own `return` -- see _process_signal's
                # docstring on it) carries the actual value/threshold/reason
                # for the gate that just failed. Still a best-effort, not
                # every gate is instrumented (DTE/lot/contract/margin
                # rejections stay stage-only) -- see the model docstring's
                # accepted limitation for what's still missing.
                #
                # Fixed 2026-10-01 (external review, demonstrated with a real
                # end-to-end repro rather than taken on faith): this used to
                # additionally require _rej.get("gate") == last_gate before
                # trusting it -- but last_gate is, by this method's own
                # design and its own test suite (see
                # test_rejected_reports_the_last_single_leg_gate_reached),
                # always the LAST-PASSED gate (e.g. "dte_passed"), while
                # _rej["gate"] is always set to the gate that just FAILED
                # (e.g. "rvol_passed", one step further down the pipeline).
                # Those two names can never be equal by construction, so this
                # condition was always False -- `detail` has been silently
                # None for every rejected candidate, on every strategy, since
                # this feature was added, despite _last_gate_rejection itself
                # being populated correctly the whole time (confirmed via a
                # real _process_signal() -> _record_signal_trace() repro).
                # _last_gate_rejection is reset to None at the very top of
                # every _process_signal() call and only ever set by the exact
                # gate that terminates THIS candidate's processing this
                # cycle -- its mere presence here already IS the correct
                # signal, no name match needed.
                _rej = self._last_gate_rejection
                if _rej:
                    detail = f"{_rej['reason']} value={_rej['value']} threshold={_rej['threshold']}"[:255]
                else:
                    detail = None
                await self._record_rejected_outcome(strategy_name, symbol, last_gate, quality_score, regime=regime)
            if final_decision not in ("REJECTED", "ENTERED"):
                quality_score = None

            from src.database.connection import AsyncSessionLocal
            from src.database.models.signal_decision_trace import SignalDecisionTrace
            from src.database.repositories.base import BaseRepository
            repo = BaseRepository(SignalDecisionTrace, AsyncSessionLocal)
            await repo.create({
                "timestamp":         now_ist().replace(tzinfo=None),
                "strategy_name":     strategy_name,
                "symbol":            symbol,
                "regime":            regime,
                "final_decision":    final_decision,
                "last_gate_reached": last_gate,
                "detail":            detail,
                "quality_score":     quality_score,
            })
        except Exception as exc:
            logger.debug(f"[SignalTrace] record failed (non-critical): {exc}")

    # Added 2026-09-18 (user-authorized: "safest place to loosen the gates"
    # -> observe-only live trial before any real capital risk). Only
    # ema_crossover_v1 -- of the two regime-gated directional strategies,
    # it backtested meaningfully better on PAYTM's real history (50% win
    # rate vs momentum_v1's 37.5%), and its own thesis (the crossover
    # MOMENT, not a continuously-held trend) is naturally self-limiting in
    # frequency, unlike momentum_v1's "already-strong established trend"
    # thesis, which philosophically argues FOR staying regime-gated.
    _SHADOW_ELIGIBLE_STRATEGIES = {"ema_crossover_v1"}
    # How many consecutive days a symbol must hold its RS streak before a
    # regime-paused shadow candidate is worth recording -- matches the
    # scale of evidence that actually distinguished PAYTM (7 straight days)
    # from an ordinary stock; 3 is a deliberately conservative floor, not
    # tuned to any backtest.
    _SHADOW_MIN_STREAK_DAYS = 3

    async def _maybe_record_shadow_candidate(
        self, strategy, symbol: str, signal, regime: Optional[str],
    ) -> None:
        """
        Pure observability, zero interaction with real trading state: when
        a regime-paused, shadow-eligible strategy's generate_signal() fires
        a real BUY/SELL for a symbol currently on a sustained RS-rank streak
        (see RSRanker.get_sustained_streak()), record that this WOULD have
        been a real candidate if the regime gate weren't excluding this
        strategy right now. See ShadowSignalObservation's model docstring
        for the full design rationale.

        Deliberately stops here -- does NOT replicate the downstream
        engine-level gates (RVOL/RS/MTF/lot size/contract resolution/option
        quality) or call ANY state-mutating method. In particular, this
        must NEVER be extended to continue further into _process_signal's
        pipeline: _close_option_positions() (a real, order-placing
        reversal-exit call reached later in the real pipeline, before the
        DTE gate) is reachable from a live strategy.is_active=True path but
        must never be reached from a shadow observation. generate_signal()
        already reflects this strategy's own internal ADX/gap confirmation;
        for ema_crossover_v1's current config (rvol_hard_gate=False,
        require_rs=False, mtf_strict=False) none of the external engine
        gates this stops short of would actually block a real entry
        anyway, so this captures the real determining signal without the
        added risk of a second, parallel reimplementation of the entry
        pipeline that could drift from the real one or, worse, accidentally
        touch real position/order state.
        """
        if strategy.name not in self._SHADOW_ELIGIBLE_STRATEGIES:
            return
        signal_str = signal.value if hasattr(signal, "value") else str(signal)
        if signal_str not in ("BUY", "SELL"):
            return
        if not self.rs_ranker:
            return
        try:
            streaks = await self.rs_ranker.get_sustained_streak()
        except Exception:
            return
        info = streaks.get(symbol)
        if not info or info.get("count", 0) < self._SHADOW_MIN_STREAK_DAYS:
            return
        # A BUY needs sustained RELATIVE STRENGTH (top-N); a SELL needs
        # sustained relative WEAKNESS (bottom-N) -- a stock streaking on the
        # wrong side for this signal's direction isn't the PAYTM-shaped
        # case this exists to observe.
        expected_side = "top" if signal_str == "BUY" else "bottom"
        if info.get("side") != expected_side:
            return

        logger.info(
            f"[ShadowRS] {strategy.name} {symbol}: {signal_str} signal fired "
            f"while regime-paused ({regime}) -- {symbol} on a {info['count']}-day "
            f"{info['side']} RS streak. Would have been a real candidate if this "
            f"strategy's regime gate weren't excluding it right now. Recording "
            f"for review, no order placed."
        )
        try:
            from src.database.connection import AsyncSessionLocal
            from src.database.models.shadow_signal_observation import ShadowSignalObservation
            from src.database.repositories.base import BaseRepository
            repo = BaseRepository(ShadowSignalObservation, AsyncSessionLocal)
            await repo.create({
                "timestamp":      now_ist().replace(tzinfo=None),
                "strategy_name":  strategy.name,
                "symbol":         symbol,
                "signal":         signal_str,
                "regime":         regime,
                "rs_streak_days": info["count"],
                "rs_streak_side": info["side"],
            })
        except Exception as exc:
            logger.debug(f"[ShadowRS] record failed (non-critical): {exc}")

    # Added 2026-10-01 (live incident + external review PDF, confirmed
    # against the actual 09-28/09-29/09-30 logs): on each of those 3
    # trading days the regime sat in RANGE_BOUND (mostly BEARISH direction)
    # essentially the entire session, and ema_crossover_v1/momentum_v1
    # generated 121, 112, and 162 real CONFIRMED signals respectively (per
    # ema_crossover.py's own "SELL confirmed ... firing" / momentum.py's
    # "confirmed ... firing" log lines) -- every one discarded at the
    # is_active gate. _maybe_record_shadow_candidate() above only captured
    # 3, 1, and 0 of those (its RS-sustained-streak filter is a deliberately
    # narrow, specific hypothesis test -- see its own docstring -- not a
    # general evidence-gathering mechanism). That left over 95% of real
    # signals invisible to any analysis, including the very analysis needed
    # to judge whether loosening the regime gate would even be profitable.
    # Unlike the RS-streak trial, this records EVERY real signal from either
    # strategy while paused, independent of RS streak, into the SAME
    # RejectedSignalOutcome table/forward-price-tracking job already used
    # for real engine-gate rejections (rejected_at_gate="regime_paused") --
    # zero new backfill code, and /analytics/rejected-outcomes-summary
    # immediately gives a real win-rate-after-60-minutes number for this
    # gate once rows accumulate, exactly the evidence needed to decide
    # whether (and how) to loosen the gate -- see the PDF's own proposed
    # "Trade Quality" layer, which _compute_trade_quality_score() already
    # implements (ADX/RVOL/regime/RS all scored here; MTF deliberately
    # skipped -- a 15-min OHLC fetch for every paused signal is unjustified
    # cost for a purely-observational feature, and the scorer already
    # degrades MTF to a neutral midpoint when absent).
    _PAUSED_SIGNAL_OUTCOME_STRATEGIES = {"ema_crossover_v1", "momentum_v1"}

    async def _maybe_record_paused_signal_outcome(
        self, strategy, symbol: str, signal_str: Optional[str],
        market_data: Dict[str, Any], regime: Optional[str],
    ) -> None:
        """
        Pure observability, same safety property as
        _maybe_record_shadow_candidate(): never calls place_order() or any
        state-mutating method, zero interaction with real trading state.
        """
        if strategy.name not in self._PAUSED_SIGNAL_OUTCOME_STRATEGIES:
            return
        if signal_str not in ("BUY", "SELL"):
            return
        close = market_data.get("close")
        if close is None:
            return
        self._last_signal_metrics["signal"] = signal_str
        self._last_signal_metrics["close"] = close
        self._last_signal_metrics["regime"] = regime
        _rvol = float(market_data.get("rvol", 0))
        self._last_signal_metrics["rvol"] = _rvol if market_data.get("rvol_valid", False) else None
        _adx = float(market_data.get("adx14", 0))
        self._last_signal_metrics["adx"] = _adx if market_data.get("adx_valid", False) else None
        if self.rs_ranker:
            try:
                _rs_ranks = await self.rs_ranker.get_ranks()
                if _rs_ranks:
                    self._last_signal_metrics["rs_rank"] = next(
                        (e.get("rank") for e in _rs_ranks if e["symbol"] == symbol), None
                    )
                    self._last_signal_metrics["rs_total"] = len(_rs_ranks)
            except Exception:
                pass
        quality_score = self._compute_trade_quality_score()
        # Added 2026-10-01: market_direction (BULLISH/BEARISH/NEUTRAL) is
        # needed alongside regime for the "RANGE exception experiment" --
        # regime alone can't tell "RANGE_BOUND while NIFTY is bearish" apart
        # from "RANGE_BOUND while NIFTY is bullish". Read from the same
        # cached regime payload detect() just published this cycle -- see
        # MarketRegimeDetector.get_cached_market_direction()'s docstring.
        market_direction = None
        _regime_detector = getattr(self, "regime_detector", None)
        if _regime_detector:
            try:
                market_direction = await _regime_detector.get_cached_market_direction()
            except Exception:
                pass
        await self._record_rejected_outcome(
            strategy.name, symbol, "regime_paused", quality_score,
            regime=regime, market_direction=market_direction,
        )

    async def _record_rejected_outcome(
        self, strategy_name: str, symbol: str, last_gate: Optional[str],
        quality_score: Optional[int],
        regime: Optional[str] = None, market_direction: Optional[str] = None,
    ) -> None:
        """
        Write the initial RejectedSignalOutcome row for a just-rejected BUY/
        SELL candidate -- see that model's docstring for the full design.
        Pure observability, same "never affect trading" convention as
        _record_signal_trace() (called from inside its own try/except).

        Only a real directional candidate gets a row: signal/close must both
        be present in self._last_signal_metrics, which they are for every
        rejection from dte_passed onward (underlying_price is captured
        before the DTE check -- see _process_signal()). A handful of very
        early rejections (VOLATILE-regime BUY skip, daily order limit)
        return before that point and are silently skipped here -- there's no
        meaningful "what would have happened" baseline price for those.

        regime/market_direction (added 2026-10-01, migration b010): optional
        -- _record_signal_trace()'s REJECTED branch passes regime (already
        in scope there, no extra cost); market_direction is only populated
        by _maybe_record_paused_signal_outcome() (needs an extra Redis read,
        not worth paying on every ordinary gate rejection).
        """
        m = self._last_signal_metrics
        signal_str = m.get("signal")
        close = m.get("close")
        if not signal_str or close is None:
            return
        try:
            from src.database.connection import AsyncSessionLocal
            from src.database.models.rejected_signal_outcome import RejectedSignalOutcome
            from src.database.repositories.base import BaseRepository
            repo = BaseRepository(RejectedSignalOutcome, AsyncSessionLocal)
            await repo.create({
                "timestamp":          now_ist().replace(tzinfo=None),
                "strategy_name":      strategy_name,
                "symbol":             symbol,
                "signal":             signal_str,
                "rejected_at_gate":   last_gate,
                "quality_score":      quality_score,
                "close_at_rejection": close,
                "regime":             regime,
                "market_direction":   market_direction,
            })
        except Exception as exc:
            logger.debug(f"[RejectedOutcome] record failed (non-critical): {exc}")

    async def _backfill_rejected_outcomes(self) -> None:
        """
        Periodic job (see src/core/scheduler.py, every 5 min) filling in
        RejectedSignalOutcome's forward-price snapshots as each due offset
        (_REJECTED_OUTCOME_OFFSETS_MIN minutes after rejection) arrives.
        Uses the same live tick cache _get_market_data() reads elsewhere --
        no new data dependency, and only ever writes to this analytics
        table, never touches trading state. Rows older than
        _REJECTED_OUTCOME_GIVE_UP_MIN are marked complete regardless of gaps
        so a symbol whose live tick briefly dropped out during the tracking
        window doesn't get scanned forever.
        """
        from src.database.connection import AsyncSessionLocal
        from src.database.models.rejected_signal_outcome import RejectedSignalOutcome
        from src.database.repositories.base import BaseRepository
        repo = BaseRepository(RejectedSignalOutcome, AsyncSessionLocal)
        try:
            pending = await repo.filter(outcome_complete=False, limit=200)
        except Exception as exc:
            logger.debug(f"[RejectedOutcome] backfill scan failed (non-critical): {exc}")
            return

        now = now_ist().replace(tzinfo=None)
        for row in pending:
            try:
                age_min = (now - row.timestamp).total_seconds() / 60.0
                due_cols = [
                    f"close_{m}m" for m in self._REJECTED_OUTCOME_OFFSETS_MIN
                    if age_min >= m and getattr(row, f"close_{m}m") is None
                ]
                updates: Dict[str, Any] = {}
                if due_cols:
                    market_data = await self._get_market_data(row.symbol)
                    if market_data and market_data.get("close"):
                        _close = float(market_data["close"])
                        for col in due_cols:
                            updates[col] = _close
                all_filled = all(
                    (updates.get(f"close_{m}m") is not None or getattr(row, f"close_{m}m") is not None)
                    for m in self._REJECTED_OUTCOME_OFFSETS_MIN
                )
                if all_filled or age_min > self._REJECTED_OUTCOME_GIVE_UP_MIN:
                    updates["outcome_complete"] = True
                if updates:
                    await repo.update(row, updates)
            except Exception as exc:
                logger.debug(f"[RejectedOutcome] backfill row {row.id} failed (non-critical): {exc}")

    async def _process_signal(
        self, strategy, symbol: str, vix: Optional[float] = None,
        regime: Optional[str] = None,
    ) -> None:
        # Fixed 2026-09-16 (external review round 2, "make SignalDecisionTrace
        # more granular"): cleared at the top of every call (not just after a
        # trace record is built) so a rejection detail from a PREVIOUS
        # symbol's call can never leak into a later candidate that doesn't
        # hit any gate-failure branch itself (e.g. one that ends NO_SIGNAL
        # or ENTERED). Set by the RVOL/ADX/MTF threshold checks below, right
        # before their own `return` -- additive only, changes no condition
        # or control flow. See _record_signal_trace()'s consumption of this
        # for why it's a single scratch dict rather than a trace object
        # threaded through the whole function: only ONE _process_signal call
        # is ever in flight per engine instance (the signal cycle awaits
        # each symbol sequentially), so there's no concurrent-overwrite risk.
        self._last_gate_rejection: Optional[Dict[str, Any]] = None
        # Reset alongside _last_gate_rejection, same leakage concern -- see
        # _compute_trade_quality_score()'s docstring.
        self._last_signal_metrics: Dict[str, Any] = {}

        market_data = await self._get_market_data(symbol)
        if not market_data:
            return

        # Skip entirely while this symbol is still on the historical-data
        # bootstrap fallback (ltp_source == "zerodha_historical" — see
        # ltp_poller._enrich()) rather than genuine live ticks. Added
        # 2026-08-06: confirmed live that on 2026-08-03 this fallback lasted
        # from market open (09:15) through ~09:33 (18 min — longer than
        # _ENTRY_WARMUP_MINUTES=15), during which every symbol's "EMA" was
        # frozen on the prior trading day's closing price. Calling
        # generate_signal() during that window doesn't just risk a bad entry
        # (already blocked by the warmup for most of it) -- for stateful
        # strategies (EMACrossoverStrategy/MomentumStrategy track
        # prev_fast_ema/prev_slow_ema and pending-confirmation bar counts
        # across cycles) it silently seeds that state from frozen, non-moving
        # data. A real crossover was verified via Zerodha's own historical
        # data to have happened at 09:25:00 that morning on MARUTI/NESTLEIND
        # (both in ema_crossover_v1's pool) and was never detected -- this
        # closes that gap by not touching strategy state at all until data
        # is genuinely live, so the first real comparison is against a true
        # previous value instead of a stale frozen one.
        if market_data.get("ltp_source") == "zerodha_historical":
            return

        # EXPERIMENT (2026-11-18, data-driven): ema_crossover_v1's own ADX
        # gate needs to know the current regime to tighten in RANGE_BOUND --
        # see its "OR ADX rising" bypass's docstring for why. `market_data`
        # is a fresh dict from this cycle's Redis read (see
        # _get_market_data()), not a cached/shared reference, so adding this
        # key here is safe and doesn't leak into any other consumer.
        market_data["regime"] = regime

        signal = strategy.generate_signal(market_data)

        # Fixed 2026-09-03 (external review + live incident): the
        # strategy.is_active check used to sit BEFORE generate_signal(),
        # meaning a paused strategy (regime switch, StrategyMonitor
        # circuit-breaker, or a manual pause) never called generate_signal()
        # at all -- freezing EMACrossoverStrategy's/MomentumStrategy's
        # cross-cycle state (prev_fast_ema/prev_slow_ema, pending-
        # confirmation bar counts, pullback/breakout tracking) for the
        # entire pause window. A genuine crossover/pullback event completing
        # AND reversing during that window was permanently, silently missed
        # -- confirmed live 2026-09-03 during today's own ema_crossover_v1
        # pause/resume cycles. generate_signal() is now ALWAYS called
        # (observation continues), but a resulting signal is only acted on
        # -- entry gates, order placement, or the reversal-close path below
        # -- if the strategy is currently active (execution stays regime/
        # circuit-breaker gated). Routine position exits (stop-loss/target/
        # trailing-stop/underlying-based) are unaffected -- those run via
        # the separate, unconditional _check_open_option_exits(), not here.
        # Fixed 2026-08-20 (component review), widened 2026-09-24 (live
        # incident -- 3 straight days of zero trades during a regime pause
        # produced no alert): recorded regardless of what happens further
        # down (is_active gating, a collision guard, order rejected, etc.)
        # -- this measures "the strategy's own logic is still capable of
        # producing a real signal," the exact thing that silently broke for
        # 3 days in the original DTE-window incident. Must be updated BEFORE
        # the is_active check below, or a regime-paused strategy's date
        # freezes at pause time and _check_signal_staleness (which now also
        # watches paused strategies) would alert on a strategy that is
        # actually still signaling normally, just not acting on it. See
        # _check_signal_staleness()'s docstring.
        signal_str = signal.value if hasattr(signal, "value") else str(signal) if signal else None
        if signal_str and signal_str != "HOLD":
            self._last_signal_date[strategy.name] = now_ist().date().isoformat()

        if not strategy.is_active:
            await self._maybe_record_shadow_candidate(strategy, symbol, signal, regime)
            await self._maybe_record_paused_signal_outcome(strategy, symbol, signal_str, market_data, regime)
            # 2026-11-20: see _paused_confirmed_signals' __init__ comment.
            # Only regime pauses (not a StrategyMonitor circuit-breaker or a
            # manual pause -- those are deliberate "stop trading" decisions,
            # not a timing race) queue a replay candidate, and only a real
            # confirmed BUY/SELL (not HOLD). getattr(..., None) so fake-
            # engine test fixtures that don't construct this dict (it's not
            # part of any gate's contract, purely an internal optimization)
            # degrade to "no replay queue" instead of AttributeError.
            _replay_queue = getattr(self, "_paused_confirmed_signals", None)
            if _replay_queue is not None and signal_str in ("BUY", "SELL") and getattr(strategy, "paused_by", None) == "regime":
                _replay_queue[(strategy.name, symbol)] = {
                    "signal": signal_str, "timestamp": now_ist(),
                    "close": market_data.get("close"),
                }
            return
        # 2026-11-20: consume (pop, one-shot) any signal this strategy
        # confirmed for this symbol while it was last paused -- see
        # _paused_confirmed_signals' __init__ comment. Only promoted if
        # still within the grace window AND the underlying hasn't moved far
        # enough since confirmation to make the setup questionable (a basic
        # staleness sanity check, not a full re-validation -- generate_
        # signal() itself already re-confirmed everything about the CURRENT
        # bar; this only governs whether to ALSO act on the queued one).
        _MOMENTUM_SIGNAL_REPLAY_GRACE_MINUTES = 15
        _MOMENTUM_SIGNAL_REPLAY_MAX_DRIFT_PCT = 0.02
        _replay_queue = getattr(self, "_paused_confirmed_signals", None)
        _queued = _replay_queue.pop((strategy.name, symbol), None) if _replay_queue is not None else None
        if _queued and (not signal or signal == SignalType.HOLD):
            _age_min = (now_ist() - _queued["timestamp"]).total_seconds() / 60.0
            _queued_close = _queued.get("close")
            _current_close = market_data.get("close")
            _drift_ok = (
                _queued_close and _current_close and _queued_close > 0
                and abs(_current_close - _queued_close) / _queued_close <= _MOMENTUM_SIGNAL_REPLAY_MAX_DRIFT_PCT
            )
            if _age_min <= _MOMENTUM_SIGNAL_REPLAY_GRACE_MINUTES and _drift_ok:
                logger.info(
                    f"[{strategy.name}] {symbol} replaying a {_queued['signal']} "
                    f"confirmed {_age_min:.1f} min ago while paused, now that "
                    "the strategy is active again."
                )
                signal = _queued["signal"]
                signal_str = _queued["signal"]
        if not signal or signal == SignalType.HOLD:
            return

        logger.info(f"Signal [{strategy.name}] {signal_str} {symbol}")

        if signal_str in ("BULL_PUT_SPREAD", "BEAR_CALL_SPREAD"):
            await self._process_credit_spread(strategy, symbol, signal_str, market_data, vix=vix, regime=regime)
            return
        if signal_str == "IRON_CONDOR":
            await self._process_iron_condor(strategy, symbol, market_data, vix=vix, regime=regime)
            return
        if signal_str == "EXIT":
            await self._exit_all_options_for(symbol, strategy.name)
            return
        if signal_str not in ("BUY", "SELL"):
            return

        self._audit_gate(strategy.name, "signal_generated")
        self._last_signal_metrics["signal"] = signal_str
        self._last_signal_metrics["regime"] = regime

        # VOLATILE (VIX>20) crash-catching gate — added 2026-07-31. VIX is a
        # fear/uncertainty gauge, not a directional one: a spike overwhelmingly
        # correlates with sharp selloffs, not bull sprints, so only the PE
        # (bearish) side is allowed while VOLATILE is active. CE/long-call
        # entries stay blocked, same as before this regime was added to
        # REGIME_STRATEGY_MAP. See EMACrossoverStrategy.manage_position()'s
        # EMA-reversal exit and MomentumStrategy.adx_exit_threshold_volatile
        # for the matching tightened exit these positions get.
        if regime == "VOLATILE" and signal_str == "BUY":
            logger.info(
                f"[{strategy.name}] {symbol} BUY skipped — VOLATILE regime "
                "only allows PE (bearish/crash-catching) entries, no long calls."
            )
            return

        # EXPERIMENT (2026-10-15, explicit user instruction, data-driven):
        # block ema_crossover_v1 entries during hour 13 (1:00-2:00pm IST).
        # Confirmed on 104 trades since the gate-loosening experiment began
        # (be759a7 onward, all in RANGE_BOUND regime): hour=13 entries
        # accounted for Rs47,208 of the total Rs112,140 loss (42%) at a 15%
        # win rate, vs 39-42% for every other hour -- the single worst hour
        # by a wide margin. Survives removing the single biggest outlier
        # trade (IDEA, -Rs20,013). Caveat on record: concentrated in 2 of 5
        # sampled days rather than uniformly bad every day, and the entire
        # sample is RANGE_BOUND-only -- revisit if/when a TRENDING/VOLATILE
        # stretch provides fresh data.
        #
        # EXTENDED to momentum_v1 (2026-10-19, data-driven, same user
        # instruction to review each strategy separately): independent
        # 34-trade sample found the identical pattern -- 11/34 trades (a
        # third of all volume) fall in hour=13, at a 9.1% win rate,
        # accounting for Rs24,078 of the strategy's total Rs46,353 loss
        # (52%). Spans 5 different days and 8 different symbols; removing
        # the single worst trade still leaves -Rs15,870 at 10% win rate --
        # not an outlier artifact. Same RANGE_BOUND-only caveat applies.
        if strategy.name in ("ema_crossover_v1", "momentum_v1") and now_ist().hour == 13:
            logger.info(
                f"[{strategy.name}] {symbol} {signal_str} skipped — hour=13 "
                "(1-2pm IST) entry window excluded (data-driven trade review: "
                "worst-performing hour for this strategy)."
            )
            return

        # EXPERIMENT (2026-10-29, data-driven): see _ELEVATED_VIX_ENTRY_
        # CEILING's class-level docstring for the full evidence. Scoped to
        # ema_crossover_v1 only -- momentum_v1 showed 0% win at every VIX
        # bucket this same window (a ceiling wouldn't have helped it).
        # Fails OPEN (not closed) on vix=None: unlike credit_spread_v1/
        # iron_condor_v1's premium-selling thesis, this strategy has no
        # fundamental dependency on VIX -- a VIX-fetch outage should not
        # silently halt every ema_crossover_v1 entry over a brand-new,
        # single-episode protective check.
        if (
            strategy.name == "ema_crossover_v1"
            and vix is not None
            and vix >= self._ELEVATED_VIX_ENTRY_CEILING
        ):
            logger.info(
                f"[{strategy.name}] {symbol} {signal_str} skipped — VIX "
                f"{vix:.1f} >= {self._ELEVATED_VIX_ENTRY_CEILING:.1f} "
                "(data-driven: elevated-VIX entries concentrated this "
                "strategy's recent losses)."
            )
            self._last_gate_rejection = {
                "gate": "vix_passed", "value": round(vix, 2),
                "threshold": self._ELEVATED_VIX_ENTRY_CEILING, "reason": "VIX_TOO_HIGH",
            }
            # Fixed 2026-11-06 (user question: "why no CE trades today"):
            # _record_rejected_outcome() (called unconditionally for every
            # REJECTED candidate by _record_signal_trace() right after this
            # method returns) silently no-ops without signal/close in
            # _last_signal_metrics -- this ceiling returns before line
            # ~3278 would otherwise set them, so every VIX-ceiling rejection
            # was invisible to /analytics/rejected-outcomes, with no way to
            # retrospectively check whether a blocked BUY (CE) or SELL (PE)
            # would actually have worked out that day.
            self._last_signal_metrics["signal"] = signal_str
            self._last_signal_metrics["close"] = float(market_data.get("close", 0))
            return

        if self._max_daily_orders > 0 and self._today_order_count >= self._max_daily_orders:
            logger.warning(f"Daily order limit ({self._max_daily_orders}) reached.")
            return

        underlying_price = float(market_data.get("close", 0))
        if underlying_price <= 0:
            return
        self._last_signal_metrics["close"] = underlying_price

        option_type = "CE" if signal_str == "BUY" else "PE"
        opposite    = "PE" if option_type == "CE" else "CE"

        # Cross-strategy contract-collision guard — see _has_active_multi_leg_structure()'s
        # docstring for the live incident this closes.
        if self._has_active_multi_leg_structure(symbol):
            logger.info(
                f"[{strategy.name}] {symbol} skipped — already has an active "
                "credit_spread/iron_condor structure open (cross-strategy "
                "contract-collision guard)."
            )
            return

        # EXPERIMENT (2026-10-22, data-driven, explicit user instruction):
        # same-day re-entry block -- _exited_today already existed and is
        # checked by _process_credit_spread()/_process_iron_condor() before
        # a new entry, but was never wired up for the single-leg strategies
        # (ema_crossover_v1/momentum_v1) that share this function, despite
        # the exact same adverse-exit-blocks-same-day-re-entry comment on
        # its own declaration. Quick same-symbol re-entries (<=2hrs after
        # that symbol's own prior exit) were found to perform meaningfully
        # worse than each strategy's own baseline: momentum_v1 0% win rate
        # on 6 instances (-Rs12,050 combined, strategy's overall win rate
        # 14.8%), ema_crossover_v1 25.0% win rate on 20 instances
        # (-Rs26,843 combined, overall 34.3%) -- not a threshold tuned from
        # a statistical pattern, a documented existing guard that simply
        # never got connected to half the strategies that could use it.
        if (strategy.name, symbol) in self._exited_today:
            logger.info(
                f"[{strategy.name}] {symbol} skipped — already exited today, "
                "no re-entry (same-day re-entry block)."
            )
            return

        await self._close_option_positions(symbol, opposite, market_data, owner_strategy_name=strategy.name)
        if await self._has_open_option(symbol, option_type):
            return

        # Portfolio-wide cap on simultaneous single-leg long-option positions —
        # shared across ALL strategies that emit BUY/SELL (ema_crossover_v1 and,
        # since 2026-07-30, momentum_v1 too), since _single_leg_journals holds
        # every currently-open single-leg position regardless of which strategy
        # opened it. Intentionally shared, not per-strategy: this caps total
        # naked-long-option concentration, which is the same risk whichever
        # strategy generated it.
        _open_intraday = len(self._single_leg_journals)
        if _open_intraday >= self._max_concurrent_intraday:
            logger.info(
                f"[{strategy.name}] {symbol} skipped — {_open_intraday}/"
                f"{self._max_concurrent_intraday} intraday positions already open "
                "(concurrency cap)."
            )
            return

        # Added 2026-11-11 (NIFTY/BANKNIFTY added as extra ema_crossover_v1/
        # momentum_v1 candidates, explicit user instruction): NIFTY is the
        # only WEEKLY-expiry instrument in this system (BANKNIFTY lost its
        # weekly expiry in SEBI's November 2024 rule and reuses the monthly
        # path below unchanged, same as every stock) -- see
        # WEEKLY_EXPIRY_INDEX_SYMBOLS' docstring in core/constants.py.
        _is_weekly = symbol in WEEKLY_EXPIRY_INDEX_SYMBOLS
        if _is_weekly:
            # Deliberately a SEPARATE, much smaller setting than min_dte
            # below (tuned for a ~30-day monthly cycle) -- see
            # get_weekly_entry_expiry()'s own docstring for why reusing
            # min_dte=10 here would force skipping every near-week contract.
            min_dte = getattr(strategy, "weekly_min_dte", 1)
            max_dte = getattr(strategy, "max_dte", 999)
            expiry  = get_near_weekly_expiry()
            dte     = (expiry - now_ist().replace(tzinfo=None)).days
            if dte < min_dte:
                expiry = get_weekly_entry_expiry(min_dte)
                dte    = (expiry - now_ist().replace(tzinfo=None)).days
                logger.info(
                    f"[{strategy.name}] {symbol} near-week DTE < {min_dte} — "
                    f"rolling fresh entry to next week's expiry (DTE={dte})"
                )
        else:
            expiry   = get_near_month_expiry()
            dte      = (expiry - now_ist().replace(tzinfo=None)).days

            # DTE range filter — keeps us in the liquid, balanced-theta window
            min_dte = getattr(strategy, "min_dte", 0)
            max_dte = getattr(strategy, "max_dte", 999)

            # Fixed 2026-09-04 (live incident): single-leg entries used to
            # resolve expiry via get_near_month_expiry() alone, which only rolls
            # to next month once near-month DTE < 7 -- but fresh entries require
            # DTE >= min_dte (10 for both ema_crossover_v1/momentum_v1). For DTE
            # 7/8/9 every month, the near-month contract is still "current"
            # (>=7) but too close for a new position (<10), and nothing rolls it
            # forward -- a genuine ~3-trading-day dead zone every month where
            # neither strategy can open any new position, distinct from the
            # already-fixed max_dte-too-high symptom right AFTER a roll (see
            # test_single_leg_dte_dead_zone_2026_08_20.py). credit_spread_v1/
            # iron_condor_v1 already avoid this via get_entry_expiry(min_dte) --
            # applying the same fix here, matching that exact pattern.
            if dte < min_dte:
                expiry = get_entry_expiry(min_dte)
                dte    = (expiry - now_ist().replace(tzinfo=None)).days
                logger.info(
                    f"[{strategy.name}] {symbol} near-month DTE < {min_dte} — "
                    f"rolling fresh entry to next month's expiry (DTE={dte})"
                )

        if not (min_dte <= dte <= max_dte):
            logger.info(
                f"[{strategy.name}] DTE={dte} outside [{min_dte},{max_dte}] "
                f"— skipping entry for {symbol}"
            )
            return
        self._audit_gate(strategy.name, "dte_passed")

        # RVOL filter — require above-average volume (RVOL > 1.3) for momentum entries.
        # Low-volume breakouts have higher false-positive rates and wider bid-ask spreads.
        #
        # Fixed 2026-07-30: this was silently a no-op almost all session, every day,
        # from the live-tick redesign (2026-07-27) until now. RVOL's 20-period rolling
        # volume average is computed over a blended historical+live-tick bar series
        # (see ltp_poller._enrich()), but WebSocket ticks arrived in MODE_LTP (price
        # only, no volume — see zerodha_ticker.py), so every live-tick bar carried
        # volume=0. Once ~20 live bars existed (~100 min into the session), the entire
        # rolling window was zero-volume and rvol computed to exactly 0.0 — and since
        # this check only blocks when `_rvol > 0`, a value of exactly 0 always passed.
        # ZerodhaTicker now subscribes in MODE_QUOTE (real volume_traded per tick,
        # accumulated into per-bar volume by update_intraday_bar() in core/utils.py),
        # so rvol carries a genuine non-zero signal once live bars accumulate.
        # Fixed 2026-08-06: `if _rvol > 0` treated "insufficient data to
        # compute a real 20-period average yet" (rvol_valid=False, e.g. the
        # first ~100 min of every session) the SAME as "confirmed above
        # threshold" -- both silently passed. A volume-confirmation filter
        # that can't confirm volume shouldn't wave the entry through; it
        # should block until it can, like every other unconfirmed-data case.
        _rvol = float(market_data.get("rvol", 0))
        _rvol_valid = bool(market_data.get("rvol_valid", False))
        self._last_signal_metrics["rvol"] = _rvol if _rvol_valid else None
        # Fixed 2026-09-15 (live incident review): this validity gate used
        # to run unconditionally for every strategy, including ones with
        # rvol_checked_internally=True (momentum_v1's pullback+breakout
        # model) -- but the exemption comment a few lines below ("skip this
        # second gate entirely") only ever wrapped the THRESHOLD check, not
        # this validity check. `_rvol`/`_rvol_valid` here are the
        # still-forming CURRENT bar's RVOL (market_data["rvol"]/
        # ["rvol_valid"]) -- a completely different field from the
        # rvol_closed_bar/rvol_closed_bar_valid momentum_v1's own
        # generate_signal() already validated its breakout against (see
        # momentum.py's 2026-09-04 fix). A pullback+breakout that had
        # ALREADY fired -- a real, internally-confirmed signal, with the
        # strategy's own pullback state already consumed/reset -- could
        # still be silently discarded here if it happened to fire during
        # the plain RVOL's ~100-min daily warmup window, with no way to
        # retry (the strategy has no memory of the discarded signal once
        # its own state is cleared). Now exempted the same way the
        # threshold check below already is.
        if not _rvol_valid and not getattr(strategy, "rvol_checked_internally", False):
            # Fixed 2026-09-15 (user-reported live incident, PAYTM/BANDHANBNK
            # both discarded on 2026-09-15): this used to hard-block
            # regardless of rvol_hard_gate, inconsistent with the check just
            # below it -- for a strategy that already declared "RVOL isn't a
            # hard requirement for me" (ema_crossover_v1 sets
            # rvol_hard_gate=False specifically because a genuine EMA20/50
            # cross doesn't need above-average volume to be real -- see its
            # class docstring), a genuinely LOW RVOL was already treated as
            # a non-blocking confidence note, but an UNMEASURABLE RVOL
            # (the common case in the first ~100 min of every session) was
            # still treated as an unconditional hard block -- a stricter
            # standard for "unknown" than for "confirmed low", the wrong way
            # around. Now consistent: both cases respect rvol_hard_gate the
            # same way.
            if getattr(strategy, "rvol_hard_gate", True):
                logger.info(
                    f"[{strategy.name}] {symbol} skipped — RVOL not yet computable "
                    "(insufficient volume history; cannot confirm breakout strength)"
                )
                return
            logger.info(
                f"[{strategy.name}] {symbol} RVOL not yet computable "
                "(insufficient volume history) -- not a hard gate for this "
                "strategy, proceeding with lower confidence."
            )
        # Fixed 2026-08-20 (external review integration): strategy-overridable
        # via rvol_entry_threshold (defaults to the original 1.3 for anything
        # that doesn't set one, e.g. ema_crossover_v1) -- momentum_v1 raises
        # its own bar higher (see momentum.py's rvol_entry_threshold param
        # and its docstring for why: a bare RVOL>1.3 confirms a move is
        # ALREADY underway, "everybody's rushing in," which is more useful as
        # a late-entry warning than an edge).
        #
        # Fixed 2026-08-21 (external review, round 2): momentum_v1's
        # pullback+breakout model (see momentum.py's
        # _pullback_continuation_signal) already makes a richer, history-
        # aware two-tier RVOL decision internally as part of firing the
        # breakout signal -- a re-check here using a single flat threshold
        # would silently reject breakouts that legitimately passed at a
        # LOWER RVOL after a genuine volume contraction, while the
        # strategy's own pullback state has already been consumed (fired)
        # with no way to retry. Strategies that set rvol_checked_internally
        # skip this second gate entirely; everything else (ema_crossover_v1,
        # momentum_v1 with the legacy confirm-bars model) is unaffected.
        if not getattr(strategy, "rvol_checked_internally", False):
            _rvol_threshold = getattr(strategy, "rvol_entry_threshold", 1.3)
            if _rvol < _rvol_threshold:
                # Fixed 2026-08-21 (external review of ema_crossover_v1):
                # RVOL demoted from a hard gate to a non-blocking confidence
                # note for strategies that set rvol_hard_gate=False -- a
                # genuine EMA20/50 cross doesn't require above-average
                # volume to be real (the review's own example: a valid
                # cross at RVOL=0.95 was rejected outright). Default stays
                # True (hard gate, unchanged behavior) for anything that
                # doesn't opt out, e.g. momentum_v1.
                if getattr(strategy, "rvol_hard_gate", True):
                    logger.info(
                        f"[{strategy.name}] {symbol} skipped — RVOL={_rvol:.2f} < {_rvol_threshold} "
                        "(below-average volume; weak breakout confirmation)"
                    )
                    self._last_gate_rejection = {
                        "gate": "rvol_passed", "value": round(_rvol, 4),
                        "threshold": _rvol_threshold, "reason": "RVOL_BELOW_THRESHOLD",
                    }
                    return
                logger.info(
                    f"[{strategy.name}] {symbol} RVOL={_rvol:.2f} < {_rvol_threshold} "
                    "(below-average volume) -- not a hard gate for this strategy, "
                    "proceeding with lower confidence."
                )
        self._audit_gate(strategy.name, "rvol_passed")

        # ADX filter — require strong trend (ADX > 25) for EMA crossover momentum plays.
        # A crossover in a low-ADX environment is likely noise rather than a trend change.
        # Fixed 2026-08-06: same fail-open-on-missing-data issue as RVOL above.
        #
        # The adx_valid check stays universal (fail-closed for everyone,
        # regardless of adx_checked_internally) -- it's a data-availability
        # signal (insufficient history to compute ADX at all), not a
        # strategy-specific threshold decision.
        _adx_ema = float(market_data.get("adx14", 0))
        _adx_ema_valid = bool(market_data.get("adx_valid", False))
        self._last_signal_metrics["adx"] = _adx_ema if _adx_ema_valid else None
        if not _adx_ema_valid:
            logger.info(
                f"[{strategy.name}] {symbol} skipped — ADX not yet computable "
                "(insufficient history; cannot confirm trend strength)"
            )
            return
        # Fixed 2026-08-21 (external review of ema_crossover_v1): this flat
        # ADX>=25 threshold applied unconditionally to EVERY BUY/SELL,
        # AFTER generate_signal() had already fired -- the review's core
        # critique was that this discarded early, still-developing
        # crossovers ("a crossover is often the beginning of a trend; ADX
        # measures an already-developed one"). ema_crossover_v1 now does its
        # own looser, internal ADX gate (>=18 OR rising -- see
        # ema_crossover.py's generate_signal()) and sets
        # adx_checked_internally=True to skip this now-redundant flat
        # check. momentum_v1 already had its own stricter internal gate
        # (>=25, paired with adx_rising_required) since the 2026-08-20
        # redesign and sets the same flag for the same reason -- this flat
        # check was already fully redundant for it, just not yet marked so.
        if not getattr(strategy, "adx_checked_internally", False):
            if _adx_ema < 25:
                logger.info(
                    f"[{strategy.name}] {symbol} skipped — ADX={_adx_ema:.1f} < 25 "
                    "(trend not strong enough for momentum entry)"
                )
                self._last_gate_rejection = {
                    "gate": "adx_passed", "value": round(_adx_ema, 2),
                    "threshold": 25, "reason": "ADX_BELOW_THRESHOLD",
                }
                return
        self._audit_gate(strategy.name, "adx_passed")

        # Relative Strength filter (wired in 2026-07-30 — RSRanker was computing
        # and publishing ranks every cycle but nothing ever consulted them).
        # Trend-following works best on stocks already outperforming NIFTY (see
        # rs_ranker.py docstring: "Only the top-N by RS score are eligible for
        # trading").
        #
        # Fixed 2026-08-20 (external review): used to fail OPEN (allow the
        # trade) whenever ranks weren't available -- both on a genuine
        # exception and, every single morning, for the first few minutes
        # after market open before RSRanker's first cycle completes. Since
        # RS is an explicitly-chosen entry filter (not a refinement of an
        # already-validated decision), that's inconsistent with this
        # codebase's fail-closed convention for entry-blocking data (lot
        # size, contract resolution, margin, RVOL validity all already fail
        # closed) -- now blocks the entry instead of silently skipping
        # the filter. Trade-off: entries for both strategies are delayed
        # by however long RSRanker's first cycle takes each morning, same as
        # the existing RVOL-unavailable behavior already accepts.
        # Fixed 2026-08-21 (external review, section 11 -- "make ADX/RVOL/
        # RS/MTF requirements strategy-specific rather than globally
        # enforced"): RS was the one remaining shared-engine gate with no
        # per-strategy override, unlike RVOL (rvol_hard_gate) and MTF
        # (mtf_strict), which already got this treatment during
        # ema_crossover_v1's redesign the same week. require_rs defaults to
        # True (unchanged behavior for anything that doesn't opt out, e.g.
        # momentum_v1) -- ema_crossover_v1 sets it False, matching its
        # established "early trend transition, don't over-filter"
        # philosophy: an early crossover shouldn't need the stock to
        # ALREADY be a top-10 RS leader, which is itself a lagging
        # confirmation.
        # Fixed 2026-09-15 (external review, "symmetric RS ranking"): SELL
        # used to be entirely ungated here because RSRanker had no
        # symmetric "weakest stocks" list to check against -- RS filtering
        # for a bearish (put-buying) entry should look for stocks already
        # UNDERPERFORMING NIFTY, the mirror of "buy calls on strength," not
        # skip the filter altogether. RSRanker now publishes a bottom-N
        # (weakest-vs-NIFTY) list (see rs_ranker.py's rank()); SELL checks
        # against that instead of top-N, same fail-closed handling either way.
        # Added 2026-11-11: RS ranks a stock's strength RELATIVE TO NIFTY --
        # meaningless for NIFTY itself ("NIFTY's RS vs NIFTY") and not a
        # concept RSRanker computes for BANKNIFTY either (it only ranks
        # FNO_SYMBOLS stocks). Skipped entirely for index symbols rather than
        # failing closed on "symbol not found in ranks" -- this is a gate
        # that doesn't apply here, not a filter whose data is missing.
        if (
            signal_str in ("BUY", "SELL") and self.rs_ranker
            and getattr(strategy, "require_rs", True)
            and symbol not in INDEX_FNO_SYMBOLS
        ):
            try:
                _rs_ranks = await self.rs_ranker.get_ranks()
            except Exception as _rs_exc:
                logger.info(
                    f"[{strategy.name}] {symbol} skipped — RS ranks unavailable "
                    f"({_rs_exc}), failing closed on this entry filter."
                )
                return
            if not _rs_ranks:
                logger.info(
                    f"[{strategy.name}] {symbol} skipped — RS ranks not published "
                    "yet (RSRanker hasn't completed its first cycle), failing "
                    "closed on this entry filter."
                )
                return
            _rs_own_rank = next((e.get("rank") for e in _rs_ranks if e["symbol"] == symbol), None)
            self._last_signal_metrics["rs_rank"] = _rs_own_rank
            self._last_signal_metrics["rs_total"] = len(_rs_ranks)
            if signal_str == "BUY":
                _rs_top_syms = {e["symbol"] for e in _rs_ranks[:10]}
                if symbol not in _rs_top_syms:
                    logger.info(
                        f"[{strategy.name}] {symbol} skipped — not in RS top-10 "
                        "vs NIFTY (relative strength too weak for a long entry)"
                    )
                    self._last_gate_rejection = {
                        "gate": "rs_passed", "value": _rs_own_rank,
                        "threshold": "top-10", "reason": "NOT_IN_RS_TOP_10",
                    }
                    return
            else:
                _rs_bottom_syms = {e["symbol"] for e in _rs_ranks[-10:]}
                if symbol not in _rs_bottom_syms:
                    logger.info(
                        f"[{strategy.name}] {symbol} skipped — not in RS bottom-10 "
                        "vs NIFTY (relative strength too strong for a short entry)"
                    )
                    self._last_gate_rejection = {
                        "gate": "rs_passed", "value": _rs_own_rank,
                        "threshold": "bottom-10", "reason": "NOT_IN_RS_BOTTOM_10",
                    }
                    return
        self._audit_gate(strategy.name, "rs_passed")

        # Multi-timeframe confirmation — 15-min EMA direction must agree with 5-min signal.
        # A 5-min crossover against the 15-min trend is counter-trend and fails more often.
        #
        # Fixed 2026-08-20 (external review): used to fail OPEN (proceed
        # without the filter) on ANY exception -- Redis error, malformed
        # cache entry, JSON parse failure. Same fail-closed reasoning as the
        # RS filter above: this is an explicitly-chosen confirmation gate,
        # not a re-validated estimate, so "can't confirm" should block the
        # entry, not silently skip the check.
        #
        # Fixed 2026-09-15 (external review, "NO-DATA vs BAD-DATA
        # inconsistency"): a missing tick15 cache used to be treated as
        # "nothing to contradict yet, proceed" while a PRESENT-but-corrupt
        # or present-but-zero-EMA cache failed closed -- backwards from
        # every other "can't confirm" gate in this codebase (RS, RVOL
        # validity), which all treat missing data as unconfirmed, not as a
        # free pass. "No data" and "corrupt/incomplete data" both now fail
        # closed uniformly; in practice tick15 populates within the first
        # 1-2 poll cycles after startup (well inside the existing entry
        # warm-up window), so this should be a no-op most sessions -- the
        # asymmetry mattered only for the rare mid-day cache gap (a Redis
        # blip, a restart) that the exception path already caught, just
        # inconsistently with the missing-key case.
        _redis_mtf = getattr(self, "_redis", None)
        if _redis_mtf:
            try:
                _raw15 = await _redis_mtf.get(f"tick15:{symbol}")
            except Exception as _mtf_exc:
                logger.info(
                    f"[{strategy.name}] {symbol} skipped — 15-min MTF data "
                    f"unreadable ({_mtf_exc}), failing closed on this entry filter."
                )
                return
            if not _raw15:
                logger.info(
                    f"[{strategy.name}] {symbol} skipped — 15-min MTF data not yet "
                    "available, failing closed on this entry filter."
                )
                return
            try:
                _d15       = json.loads(_raw15)
                _ema20_15  = float(_d15.get("ema20", 0))
                _ema50_15  = float(_d15.get("ema50", 0))
                if _ema20_15 <= 0 or _ema50_15 <= 0:
                    logger.info(
                        f"[{strategy.name}] {symbol} skipped — 15-min EMA data not yet "
                        f"valid (ema20={_ema20_15}, ema50={_ema50_15}), failing closed "
                        "on this entry filter."
                    )
                    return
                _tf15_bull = _ema20_15 > _ema50_15
                _tf5_bull  = signal_str == "BUY"
                self._last_signal_metrics["mtf_agree"] = (_tf15_bull == _tf5_bull)
                self._last_signal_metrics["mtf_spread_pct"] = round(
                    abs(_ema20_15 - _ema50_15) / _ema50_15 * 100, 4
                )
                if _tf15_bull != _tf5_bull:
                    # Fixed 2026-08-21 (external review of
                    # ema_crossover_v1): binary reject-on-
                    # disagreement replaced with a graduated check
                    # for strategies that set mtf_strict=False --
                    # only a STRONGLY opposing 15m trend (spread
                    # magnitude >= mtf_strong_opposition_pct) still
                    # blocks the entry; a weakly opposing or turning
                    # 15m trend is allowed, since that's precisely
                    # the "higher timeframe weakening into a
                    # reversal" setup a crossover strategy should be
                    # able to catch. Default stays True (strict,
                    # unchanged behavior) for anything that doesn't
                    # opt out -- both single-leg strategies opt out
                    # as of 2026-09-15 (see momentum.py's matching fix).
                    if getattr(strategy, "mtf_strict", True):
                        logger.info(
                            f"[{strategy.name}] {symbol} skipped — "
                            f"15-min EMA trend ({'bullish' if _tf15_bull else 'bearish'}) "
                            f"contradicts 5-min signal ({signal_str})"
                        )
                        self._last_gate_rejection = {
                            "gate": "mtf_passed", "value": "bullish" if _tf15_bull else "bearish",
                            "threshold": signal_str, "reason": "MTF_STRICT_DISAGREEMENT",
                        }
                        return
                    _spread15_pct = abs(_ema20_15 - _ema50_15) / _ema50_15 * 100
                    _strong_opp = getattr(strategy, "mtf_strong_opposition_pct", 0.3)
                    if _spread15_pct >= _strong_opp:
                        logger.info(
                            f"[{strategy.name}] {symbol} skipped — "
                            f"15-min EMA trend ({'bullish' if _tf15_bull else 'bearish'}) "
                            f"STRONGLY contradicts 5-min signal ({signal_str}), "
                            f"spread={_spread15_pct:.2f}% >= {_strong_opp}%"
                        )
                        # This is the PDF's own worked example (external
                        # review round 2, section 7): MTF_STRONG_OPPOSITION
                        # with value=spread%, threshold=mtf_strong_opposition_pct%.
                        self._last_gate_rejection = {
                            "gate": "mtf_passed", "value": round(_spread15_pct, 4),
                            "threshold": _strong_opp, "reason": "MTF_STRONG_OPPOSITION",
                        }
                        return
                    logger.info(
                        f"[{strategy.name}] {symbol} 15-min trend "
                        f"({'bullish' if _tf15_bull else 'bearish'}) weakly opposes "
                        f"5-min signal ({signal_str}), spread={_spread15_pct:.2f}% "
                        f"< {_strong_opp}% -- allowing (possible reversal setup)."
                    )
            except Exception as _mtf_exc:
                logger.info(
                    f"[{strategy.name}] {symbol} skipped — 15-min MTF data "
                    f"unreadable ({_mtf_exc}), failing closed on this entry filter."
                )
                return
        self._audit_gate(strategy.name, "mtf_passed")

        lot_size = await self._get_lot_size(symbol)
        if not lot_size:
            logger.warning(
                f"[{strategy.name}] {symbol} skipped — no verified real lot size available "
                "(Redis cache miss and this is a live trading decision, not falling back to "
                "the static table). Fail-closed: won't trade this symbol until it's resolvable."
            )
            return
        self._audit_gate(strategy.name, "lot_passed")
        atr      = float(market_data.get("atr14", underlying_price * 0.01))
        iv_rank  = await self._get_iv_rank(symbol, underlying_price, atr, dte)
        strike_interval = await self._get_strike_interval(symbol, expiry)

        # Fixed 2026-08-20 (external review integration): strategy-overridable
        # strike selection -- ATM by default (unchanged for ema_crossover_v1),
        # but momentum_v1 sets entry_option_delta (~0.60) to buy slightly ITM
        # instead. Rationale from the review: ATM options are the most
        # sensitive to IV/theta/gamma noise relative to how much they actually
        # track the underlying; a real intrinsic-value cushion makes the
        # position behave more like the underlying itself, which is what a
        # trend-continuation thesis is actually betting on.
        _delta_target = getattr(strategy, "entry_option_delta", None)
        if _delta_target:
            from src.market_data.option_chain import atr_to_annualised_vol, find_delta_strike
            _atr_sigma = atr_to_annualised_vol(atr * _5MIN_ATR_SCALE, underlying_price)
            sigma  = await self._get_live_sigma(symbol, underlying_price, dte, strike_interval, expiry, _atr_sigma)
            target = _delta_target if option_type == "CE" else -_delta_target
            # enforce_min_otm=False: this path deliberately targets a
            # near-ITM strike (see the comment above) -- the default OTM
            # clamp (built for short spread/condor legs) would silently
            # push a delta~0.60 fit back out to OTM every time, since any
            # delta above 0.50 is ITM by definition. Fixed 2026-08-21.
            strike = find_delta_strike(underlying_price, target, option_type, dte, sigma, strike_interval, enforce_min_otm=False)
        else:
            strike = get_atm_strike(underlying_price, symbol, interval=strike_interval)
        resolved = await self._resolve_contract(symbol, expiry, strike, option_type)
        if resolved is None:
            logger.warning(
                f"[{strategy.name}] {symbol} skipped — no verified real contract available "
                "for the computed strike (fail-closed, not trading a guessed symbol)."
            )
            return
        strike, contract = resolved
        self._audit_gate(strategy.name, "contract_resolved")

        # Fixed 2026-08-06: this unconditionally used the crude ATR-heuristic
        # estimate at entry, while every exit path (_check_open_option_exits,
        # _close_option_positions, _exit_all_options_for) already tries a real
        # Zerodha quote first and only falls back to the same estimate — an
        # asymmetry that made recorded P&L largely reflect "how far off was
        # the entry guess from the real market price" rather than genuine
        # price movement of the same instrument. Confirmed live 2026-08-03
        # through 08-05: momentum_v1 showed repeated +190%-283% "wins" that
        # closed within ~1 minute of entry (a real option premium tripling in
        # 60s isn't plausible) alongside -30%-50% "losses" over longer holds
        # — both artifacts of the estimate-vs-real gap, not real trading
        # outcomes. credit_spread_v1/iron_condor_v1 entries never had this
        # bug (get_entry_prices_for_spread() already tries a real quote
        # first) — this brings single-leg entries in line with that same,
        # already-correct pattern.
        #
        # Fixed 2026-08-21 (external review): the ATR-estimate fallback
        # itself is still fine for EXIT decisions (see the exit paths named
        # above) since those place MARKET orders (ZerodhaBroker.place_order:
        # order_type = MARKET if is_exit_order else LIMIT) -- the estimate
        # only ever informed a HOLD/EXIT decision, the actual fill always
        # comes from the real market regardless. But this is an ENTRY, which
        # places a LIMIT order at exactly option_p -- trading on a crude
        # ATR-derived guess here doesn't just mis-price internal bookkeeping,
        # it can genuinely misprice a real limit order (fill far worse than
        # intended, or a bad-enough guess never fills at all while the
        # engine's own state has already moved on). Consistent with this
        # function's established fail-closed convention for other
        # explicitly-chosen entry-blocking data (lot size, contract
        # resolution, just above) -- skip the entry entirely rather than
        # place a real order on a guessed price.
        from src.market_data.option_chain import get_option_quote
        _real_p = await get_option_quote(contract, getattr(self, "_kite", None), getattr(self, "_redis", None))
        if not (_real_p and _real_p > 0):
            logger.warning(
                f"[{strategy.name}] {symbol} skipped — no real option quote available "
                f"for {contract} (fail-closed, not placing a LIMIT entry order on a "
                "guessed ATR-based price)."
            )
            return
        # EXPERIMENT (2026-12-14, live incident -- kill switch tripped on
        # "Max Daily Loss Reached"): traced the day's single biggest loss to
        # IDEA26DEC12PE entered at Rs0.79 (71,475-lot position, a two-minute
        # hold that still lost -Rs24,436). Checked the full history: 37
        # trades entered below Rs2 premium, across ALL FOUR strategies, sum
        # to -Rs2,48,238 -- over 30% of the entire system's lifetime
        # realized loss. Bucketed by entry price: <Rs1 averages -Rs6,748/
        # trade, Rs1-2 averages -Rs6,673/trade (5.3% win rate on 19 trades)
        # -- both categorically worse than every other band (Rs2-3 onward
        # averages -Rs764 to -Rs1,983). This matches PaperBroker's OWN
        # fill-simulation bucketing (_fill_simulation()'s docstring: <=Rs1.00
        # options get up to 15% extra slippage, <=Rs0.30 up to 30% -- cheap,
        # near-worthless options are modeled as genuinely illiquid for a
        # reason). A tiny absolute premium means a tiny absolute price move
        # is simultaneously a huge PERCENTAGE move (destabilizing every
        # %-based stop/target) and forces a correspondingly enormous lot
        # quantity to reach normal position sizing -- the combination is
        # what turned a 2-minute IDEA hold into a 5-figure loss. Applied to
        # all three entry paths (this one, credit_spread_v1's short leg,
        # iron_condor_v1's both short legs) since the pattern spans every
        # strategy equally.
        if _real_p < self._MIN_ENTRY_OPTION_PREMIUM:
            logger.warning(
                f"[{strategy.name}] {symbol} skipped — option premium Rs{_real_p:.2f} "
                f"< Rs{self._MIN_ENTRY_OPTION_PREMIUM:.2f} floor (too cheap/illiquid -- "
                "a tiny absolute price move becomes a destabilizing percentage swing)."
            )
            self._last_gate_rejection = {
                "gate": "option_quality_passed", "value": round(_real_p, 2),
                "threshold": self._MIN_ENTRY_OPTION_PREMIUM, "reason": "OPTION_PREMIUM_TOO_LOW",
            }
            return
        option_p = _real_p

        # Option-quality filter (2026-09-16, "Trade Quality Layer" v1 of 3,
        # external review round 2 Part 2): a directionally-correct signal can
        # still be a bad TRADE if the actual contract is illiquid -- a wide
        # bid-ask spread means a LIMIT order at option_p either won't fill or
        # fills far from the price this decision was based on. Strategy-
        # overridable (option_quality_check, default True) the same way
        # rvol_hard_gate/mtf_strict are. Deliberately fails OPEN only when
        # spread genuinely can't be computed (no live depth data -- e.g. an
        # illiquid contract with a one-sided or empty order book, which is
        # itself already a liquidity signal but not one this v1 scores) and
        # fails CLOSED only when it's computable and too wide -- see
        # get_option_quality_metrics()'s docstring for why this needs its
        # own fresh kite.quote() call rather than reusing get_option_quote().
        if getattr(strategy, "option_quality_check", True):
            from src.market_data.option_chain import get_option_quality_metrics
            _quality = await get_option_quality_metrics(contract, getattr(self, "_kite", None))
            _spread_pct = _quality.get("spread_pct") if _quality else None
            self._last_signal_metrics["option_spread_pct"] = _spread_pct
            self._last_signal_metrics["option_oi"] = _quality.get("oi") if _quality else None
            self._last_signal_metrics["option_volume"] = _quality.get("volume") if _quality else None
            if _spread_pct is not None and _spread_pct > self._OPTION_MAX_SPREAD_PCT:
                logger.info(
                    f"[{strategy.name}] {symbol} skipped — {contract} bid-ask spread "
                    f"{_spread_pct:.2f}% > {self._OPTION_MAX_SPREAD_PCT}% (illiquid contract, "
                    "LIMIT order unlikely to fill near the quoted price)."
                )
                self._last_gate_rejection = {
                    "gate": "option_quality_passed", "value": _spread_pct,
                    "threshold": self._OPTION_MAX_SPREAD_PCT, "reason": "OPTION_SPREAD_TOO_WIDE",
                }
                return
        self._audit_gate(strategy.name, "option_quality_passed")

        order = await self.order_manager.place_order(
            contract, "BUY", lot_size, option_p,
            strategy_name=strategy.name,
            iv_rank=iv_rank, vix=vix,
        )
        if order and order.order_status == "OPEN":
            self._audit_gate(strategy.name, "trade_placed")
            self._today_order_count += 1
            # Fixed 2026-08-06: was entry_price=option_p (the pre-slippage
            # quoted price) -- record the real PaperBroker fill instead, same
            # fix as the exit-side fill_price bug above, so entry_price
            # reflects what was actually paid rather than what was quoted a
            # moment before the simulated bid-ask slippage was applied.
            # float() cast: db_order.fill_price is Decimal (SQLAlchemy Numeric
            # column) -- see the 2026-08-12 fix note in _execute_single_leg_exit.
            _entry_fill = self._real_fill(order, option_p)
            # Fixed 2026-09-25 (audit finding): this was seeded from option_p
            # (the pre-fill LIMIT quote) BEFORE _entry_fill above was even
            # computed. A live BUY LIMIT order can only fill at-or-below its
            # limit price, so peak_premiums[contract] >= the real entry_p
            # (pos["avg_price"], read from _entry_fill) from the very first
            # tick -- an artificial "already up from entry" state that isn't
            # a real market move, which manage_position()'s trailing-stop/
            # breakeven checks (gated on peak > entry_premium) could act on.
            # Must seed from the same real-fill basis entry_p itself uses.
            self._peak_premiums[contract] = _entry_fill
            journal_id = await self._log_trade_open(
                strategy=strategy.name, underlying=symbol,
                structure_type="SINGLE_LEG", contracts=[contract],
                entry_price=_entry_fill, quantity=lot_size,
                market_data=market_data, iv_rank=iv_rank, vix=vix,
                dte=dte, entry_option_delta=_delta_target, regime=regime,
            )
            if journal_id:
                self._single_leg_journals[contract] = {
                    "journal_id":    journal_id,
                    "underlying":    symbol,
                    "strategy_name": strategy.name,
                    "date":          now_ist().date().isoformat(),
                    # Added 2026-10-21: feeds MomentumStrategy's stall exit
                    # (manage_position()) -- minutes_since_entry is computed
                    # from this at the call site each cycle. A no-op for
                    # strategies that don't check minutes_since_entry.
                    "entry_timestamp": now_ist().isoformat(),
                    # Regime at entry (not current regime at exit time) — the
                    # VOLATILE-specific tightened exit logic in manage_position()
                    # keys off this, so a crash-catching entry keeps its faster
                    # reversal exit for its whole life even if VIX later calms
                    # down mid-day.
                    "entry_regime":  regime,
                    # Fixed 2026-08-21 (external review, round 2 -- sections
                    # 20-21): feeds MomentumStrategy's underlying-based
                    # stop/target in manage_position(); a no-op for
                    # strategies that don't check these fields.
                    "entry_underlying_price": underlying_price,
                    # Fixed 2026-09-04 (live incident): `atr` here is the raw
                    # 5-min-bar ATR (market_data["atr14"]) -- momentum_v1's and
                    # ema_crossover_v1's underlying-based stop/target both
                    # consume this directly as `entry_atr` with NO scaling,
                    # unlike every other consumer of this same field (sigma
                    # computation two lines above via _5MIN_ATR_SCALE,
                    # estimate_option_premium(), regime_detector's ATR
                    # threshold), which all apply FIVE_MIN_ATR_DAILY_SCALE
                    # (~8.66x) before treating it as a "real" daily-scale
                    # price-move threshold. Unscaled, the stop/target land
                    # ~0.15-0.3% from entry -- ordinary tick noise blows
                    # through that within minutes, firing this "primary exit
                    # driver" (per momentum_v1's own docstring) almost
                    # immediately on nearly every entry, before either
                    # strategy's actual thesis has a chance to develop.
                    "entry_atr":              atr * _5MIN_ATR_SCALE,
                    # Running MFE/MAE (external review, round 2 -- sections
                    # 22-23), updated every exit-check cycle below and
                    # written to trade_journal at exit.
                    "mfe_underlying_pct": 0.0,
                    "mae_underlying_pct": 0.0,
                    "mfe_option_pct":     0.0,
                    "mae_option_pct":     0.0,
                }
                if self._ltp_poller:
                    self._ltp_poller.register_option_contracts([contract])
                await self._persist_state()
            await self._notify(
                f"ORDER PLACED\nStrategy: {strategy.name}\n"
                f"BUY {lot_size} {contract} @ Rs{option_p:.2f}\n"
                f"Underlying: {symbol} @ Rs{underlying_price:.2f} | DTE: {dte}\n"
                f"IV Rank: {f'{iv_rank:.2f}' if iv_rank is not None else 'N/A'} | "
                f"VIX: {f'{vix:.1f}' if vix else 'N/A'}"
            )

    async def _close_option_positions(
        self, underlying: str, option_type: str, market_data: Dict,
        owner_strategy_name: Optional[str] = None,
    ) -> None:
        """
        Reversal exit: closes an opposite-direction option on `underlying` before
        a fresh same-underlying entry opens. If owner_strategy_name is given, only
        closes positions actually opened by THAT strategy (per _single_leg_journals)
        — a position with no journal entry at all is closed regardless, as a safe
        fallback for legacy positions predating this check.

        Without this guard, one strategy's fresh opposite-direction signal would
        silently close ANOTHER strategy's open position on the same underlying,
        bypassing that strategy's own SL/TP/trailing-stop logic entirely. This
        was harmless while ema_crossover_v1 was the only strategy using this path
        (a strategy reversing its own position), but became a real cross-strategy
        interaction risk once momentum_v1 started sharing it too — e.g. momentum_v1
        holding a PE that's tracking toward its trailing stop could get force-closed
        by an unrelated ema_crossover_v1 CE signal on the same stock, crystallizing
        momentum_v1's P&L at a moment momentum_v1's own exit rules never chose.
        """
        from src.market_data.option_chain import get_option_quote
        positions = await self._safe_get_positions()
        expiry = get_near_month_expiry()
        dte    = (expiry - now_ist().replace(tzinfo=None)).days
        atr    = float(market_data.get("atr14", 0))
        opposite_type = option_type  # the type being closed (PE or CE)
        for pos in positions:
            contract = pos.get("symbol", "")
            qty      = pos.get("quantity", 0)
            if qty <= 0 or not (contract.startswith(underlying) and contract.endswith(option_type)):
                continue
            # Looked up unconditionally now (was only computed inside the
            # owner_strategy_name filter branch) -- needed either way to
            # pass the correct strategy_name to place_order(), since a
            # CLOSING order's product type must match the ORIGINAL
            # position's at Zerodha (see ZerodhaBroker._product_for()).
            _owner = self._single_leg_journals.get(contract, {}).get("strategy_name")
            if owner_strategy_name is not None and _owner is not None and _owner != owner_strategy_name:
                continue
            entry_p = float(pos.get("avg_price") or 0)
            _live_p = await get_option_quote(contract, getattr(self, "_kite", None), getattr(self, "_redis", None))
            exit_p = _live_p if (_live_p and _live_p > 0) else (estimate_option_premium(atr, dte) if atr > 0 else entry_p)

            # Fixed 2026-08-21 (deep review): check a prior cycle's still-
            # unresolved PENDING_VERIFICATION order before resubmitting --
            # see _resolve_pending_exit_order()'s docstring.
            _rev_order = None
            _pending_id = _pending_exits(self).get(contract)
            if _pending_id is not None:
                state, pend_order = await self._resolve_pending_exit_order(_pending_id)
                if state == "still_pending":
                    continue
                _pending_exits(self).pop(contract, None)
                await self._persist_state()
                if state == "resolved_ok":
                    _rev_order = pend_order
                # resolved_bad or none -> fall through, submit fresh below

            if _rev_order is None:
                _rev_order = await self.order_manager.place_order(
                    contract, "SELL", abs(qty), exit_p, is_exit_order=True, strategy_name=_owner,
                )
                if _rev_order is not None and getattr(_rev_order, "order_status", "") == "PENDING_VERIFICATION":
                    _pending_exits(self)[contract] = _rev_order.id
                    await self._persist_state()
                    logger.warning(f"REVERSAL EXIT PENDING_VERIFICATION [{contract}]: outcome unknown — will re-check next cycle")
                    continue

            # Fixed 2026-08-20 (deep review): this path used to treat the
            # position as closed unconditionally, even if the broker SELL
            # itself was rejected/failed -- fabricating a journal close and
            # releasing capital while the real position stayed open and
            # un-monitored. Mirrors the order_status check _execute_single_leg_exit
            # already had (line ~1278). Fixed 2026-08-21: PENDING_VERIFICATION
            # (genuinely unknown outcome) is now handled above instead of
            # being treated as a successful close by this check.
            if not (_rev_order and _rev_order.order_status not in ("REJECTED_BY_RISK", "FAILED")):
                logger.error(f"REVERSAL EXIT FAILED [{contract}]: order rejected or failed — position left open, will retry next cycle")
                continue
            self._peak_premiums.pop(contract, None)
            self._peak_profits.pop(contract, None)
            # Fixed 2026-08-07: sixth instance of the fill_price bug fixed
            # earlier today (single-leg/spread/condor exits, square-off,
            # exit_all_options_for) -- pnl was computed from exit_p (the
            # quote/estimate fed INTO place_order()), and place_order()'s
            # return value was discarded entirely, never reading the real
            # PaperBroker fill.
            # float() cast: see 2026-08-12 fix note in _execute_single_leg_exit.
            _rev_fill_p = self._real_fill(_rev_order, exit_p)
            logger.info(f"REVERSAL EXIT: SELL {contract} @ Rs{_rev_fill_p:.2f}")
            jrnl = self._single_leg_journals.pop(contract, None)
            if jrnl:
                # Fixed 2026-11-05 (external review finding): see
                # _leg_round_trip_fees()'s docstring -- pnl was gross of
                # both orders' real fees.
                pnl = (_rev_fill_p - entry_p) * abs(qty) - self._leg_round_trip_fees(qty, entry_p, _rev_fill_p)
                # Fixed 2026-10-15 (user-flagged, found during the
                # ema_crossover_v1 trade review): this was the one exit path
                # that never passed underlying_mfe_pct/mae_pct/option_mfe_pct/
                # mae_pct through to _log_trade_close() -- every OTHER exit
                # path (_execute_single_leg_exit, EOD square-off, EXIT-signal
                # close) reads these same 4 fields off `jrnl`
                # (mfe_underlying_pct/mae_underlying_pct/mfe_option_pct/
                # mae_option_pct, tracked continuously per-cycle) and passes
                # them through -- this one silently left every reversal-exit
                # row at its entry-time-seeded 0.0 default. Confirmed live:
                # all 15 reversal-exit trades in the Oct 8-15 sample showed
                # exactly 0.0 for all 4 fields regardless of real hold time
                # (9-305 minutes) or symbol, making that whole 15-trade/
                # 0%-win bucket unanalyzable until now.
                await self._log_trade_close(
                    journal_id=jrnl.get("journal_id"),
                    exit_price=_rev_fill_p,
                    pnl=pnl,
                    exit_reason=f"Reversal exit ({opposite_type} signal)",
                    market_data=market_data,
                    underlying_mfe_pct=jrnl.get("mfe_underlying_pct"),
                    underlying_mae_pct=jrnl.get("mae_underlying_pct"),
                    option_mfe_pct=jrnl.get("mfe_option_pct"),
                    option_mae_pct=jrnl.get("mae_option_pct"),
                )
                self.risk_manager.release_deployed_capital(
                    jrnl.get("strategy_name", "ema_crossover_v1"), entry_p * abs(qty),
                )
                await self._persist_state()

    async def _process_credit_spread(
        self,
        strategy,
        symbol: str,
        spread_type: str,
        market_data: Dict[str, Any],
        vix: Optional[float] = None,
        regime: Optional[str] = None,
    ) -> None:
        if symbol in self._active_spreads:
            return
        if symbol in self._active_condors:
            return  # already have a condor on this underlying — conflicting structures
        # Cross-strategy contract-collision guard — see
        # _has_open_single_leg_position()'s docstring for the live incident this closes.
        if self._has_open_single_leg_position(symbol):
            logger.info(
                f"[CreditSpread] {symbol} skipped — already has an open "
                "single-leg position on this underlying (cross-strategy "
                "contract-collision guard)."
            )
            return
        if (strategy.name, symbol) in self._exited_today:
            logger.debug(f"[CreditSpread] {symbol} skipped — already exited today, no re-entry.")
            return
        if self._max_daily_orders > 0 and self._today_order_count >= self._max_daily_orders:
            return

        underlying_price = float(market_data.get("close", 0))
        if underlying_price <= 0:
            return

        from src.market_data.nse_oi import get_oi_data, pcr_allows_spread
        from src.market_data.option_chain import (
            atr_to_annualised_vol, find_delta_strike, get_entry_prices_for_spread,
        )
        expiry   = get_near_month_expiry()
        now      = now_ist()
        dte      = (expiry - now.replace(tzinfo=None)).days
        min_dte  = getattr(strategy, "min_dte", 7)
        if dte < min_dte:
            logger.info(
                f"[CreditSpread] {symbol} skipped — DTE={dte} < min_dte={min_dte}, too close to expiry"
            )
            return
        self._audit_gate(strategy.name, "dte_passed")

        # DTE floor logic:
        #   Fresh entries need DTE ≥ 21 — enough theta runway for 2+ weeks of decay before
        #   the min_dte=7 exit fires. At DTE 25 → enter; at DTE 18 → already in position.
        #   Re-entries after a profitable same-day close use a lower floor (DTE ≥ 14) since
        #   we proved the position was directionally correct and collected premium once already.
        #   If the near-month contract itself is short on runway for a *fresh* entry, roll
        #   straight to next month instead of going dark until the 7-day exit rollover —
        #   otherwise every symbol is unenterable for ~2 weeks before each monthly expiry.
        _ENTRY_MIN_DTE   = 21
        _REENTRY_MIN_DTE = 14
        if symbol in self._profit_closed_today:
            if dte < _REENTRY_MIN_DTE:
                logger.info(
                    f"[CreditSpread] {symbol} skipped re-entry — DTE={dte} < {_REENTRY_MIN_DTE} "
                    "re-entry floor (profit closed today)."
                )
                return
            logger.info(
                f"[CreditSpread] {symbol} re-entering after same-day profit close (DTE={dte})"
            )
        elif dte < _ENTRY_MIN_DTE:
            expiry = get_entry_expiry(_ENTRY_MIN_DTE)
            dte    = (expiry - now.replace(tzinfo=None)).days
            logger.info(
                f"[CreditSpread] {symbol} near-month DTE < {_ENTRY_MIN_DTE} — "
                f"rolling fresh entry to next month's expiry (DTE={dte})"
            )

        # No new entries after 14:30 IST — at least one exit-check cycle before
        # the 15:20 EOD window, and avoids rushed afternoon entries.
        #
        # Fixed 2026-08-27 (live monitoring gap): this used to be DEBUG --
        # invisible with the server's LOG_LEVEL=INFO. Confirmed live: with
        # this silent, candidates kept firing every cycle from
        # generate_signal() with zero visible explanation for why nothing
        # ever happened downstream, indistinguishable from a genuine bug
        # without reading the code directly. Correct, intended behavior,
        # but needs to be observable.
        #
        # TIGHTENED 14:30 -> 11:00 (2026-12-10, user asked for data-driven
        # ways to tilt credit_spread_v1 further toward profitable): hour-
        # of-day breakdown across all 37 lifetime trades shows a sharp,
        # consistent split -- hour=9 (market-open entries, 21 trades) is
        # 85.7% win, +Rs84,209 alone; hour=10 (4 trades) is also net
        # positive, +Rs10,966. Every hour from 11 onward, combined, is a
        # net LOSER (12 trades, -Rs27,006) despite one locally-positive
        # hour (12) within that span -- hour=13 alone is 0% win on 2
        # trades, -Rs15,597. Plausible mechanism: this strategy's pool
        # scoring picks its best candidate fresh each cycle, so the
        # earliest cycles of the day get first pick of the full day's
        # opportunity set; entries surviving into an already-skimmed,
        # later-cycle pool are structurally lower-conviction leftovers, not
        # a time-of-day effect on the market itself. Individual hour
        # buckets past 10am are thin (3-6 trades each) -- the aggregate
        # "after 10am" split (25 good vs 12 bad trades) is the real
        # evidence, not any single hour's number alone.
        _ENTRY_CUTOFF_HOUR, _ENTRY_CUTOFF_MIN = 11, 0
        if (now.replace(tzinfo=None).hour, now.replace(tzinfo=None).minute) >= (_ENTRY_CUTOFF_HOUR, _ENTRY_CUTOFF_MIN):
            logger.info(f"[CreditSpread] {symbol} skipped — past entry cutoff 11:00 IST.")
            return

        # D: SL frequency circuit breaker — block re-entry after 2+ adverse exits in 5 days.
        # Prevents repeatedly entering a stock that's in a sustained adverse trend.
        _redis_cb = getattr(self, "_redis", None)
        if _redis_cb:
            _sl_freq = await _redis_cb.get(f"sl_freq:{symbol}")
            if _sl_freq and int(_sl_freq) >= 2:
                logger.info(
                    f"[CreditSpread] {symbol} blocked — {_sl_freq} adverse SL exit(s) "
                    "in last 5 days (circuit breaker). Will unblock automatically."
                )
                return

        # H: Sector concentration check — max 2 open structures per sector.
        # Prevents correlated sector blow-ups (e.g. all pharma positions hit simultaneously).
        _sym_sector = FNO_SECTORS.get(symbol)
        if _sym_sector:
            _sector_count = sum(
                1 for s in list(self._active_spreads) + list(self._active_condors)
                if FNO_SECTORS.get(s) == _sym_sector
            )
            if _sector_count >= MAX_SECTOR_POSITIONS:
                logger.info(
                    f"[CreditSpread] {symbol} ({_sym_sector}) skipped — "
                    f"{_sector_count}/{MAX_SECTOR_POSITIONS} positions already open in sector."
                )
                return

        lot_size   = await self._get_lot_size(symbol)
        if not lot_size:
            logger.warning(
                f"[CreditSpread] {symbol} skipped — no verified real lot size available "
                "(fail-closed, not falling back to the static table for a live trading decision)."
            )
            return
        self._audit_gate(strategy.name, "lot_size_passed")
        # 2 lots for credit_spread_v1/iron_condor_v1 (2026-08-28) -- see
        # STRATEGY_LOT_MULTIPLIER's docstring. Every downstream quantity
        # (order size, margin check, capital_at_risk, journal, GTT
        # backstop) derives from lot_size below, so this one multiplication
        # is sufficient.
        lot_size  *= STRATEGY_LOT_MULTIPLIER.get(strategy.name, 1)
        atr        = float(market_data.get("atr14", underlying_price * 0.01))
        interval   = await self._get_strike_interval(symbol, expiry)
        _atr_sigma = atr_to_annualised_vol(atr * _5MIN_ATR_SCALE, underlying_price)
        sigma      = await self._get_live_sigma(symbol, underlying_price, dte, interval, expiry, _atr_sigma)
        # Fixed 2026-08-21 (deep review): moved after _get_live_sigma() so
        # the real market IV (not the ATR-derived historical-vol proxy) can
        # feed the IV-rank history/gate -- see _get_iv_rank()'s docstring.
        iv_rank    = await self._get_iv_rank(symbol, underlying_price, atr, dte, live_sigma=sigma)

        # VIX + IV Rank gates — only sell premium when it is worth selling
        from src.market_data.option_chain import vix_allows_selling, iv_rank_allows_selling
        if not vix_allows_selling(vix):
            # Fixed 2026-08-28 (code review): vix_allows_selling() now fails
            # closed on vix=None, so this branch can be reached with vix
            # itself being None -- the old f"{vix:.1f}" would crash on that
            # (previously unreachable, since None used to fail OPEN and
            # skip this branch entirely).
            if vix is None:
                logger.info(f"[CreditSpread] {symbol} skipped — VIX unavailable (fail-closed, can't confirm premium is worth selling).")
                self._last_gate_rejection = {
                    "gate": "vix_passed", "value": None, "threshold": 12.0, "reason": "VIX_UNAVAILABLE",
                }
            else:
                logger.info(
                    f"[CreditSpread] {symbol} skipped — VIX={vix:.1f} too low "
                    f"(need ≥12.0 for rich premium). Not worth selling spreads."
                )
                self._last_gate_rejection = {
                    "gate": "vix_passed", "value": round(vix, 2), "threshold": 12.0, "reason": "VIX_TOO_LOW",
                }
            return
        self._audit_gate(strategy.name, "vix_passed")
        if not iv_rank_allows_selling(iv_rank):
            if iv_rank is None:
                logger.info(f"[CreditSpread] {symbol} skipped — IV Rank unavailable (fail-closed, can't confirm premium is worth selling).")
                self._last_gate_rejection = {
                    "gate": "iv_rank_passed", "value": None, "threshold": 0.30, "reason": "IV_RANK_UNAVAILABLE",
                }
            else:
                logger.info(
                    f"[CreditSpread] {symbol} skipped — IV Rank={iv_rank:.2f} too low "
                    f"(need ≥0.30). Premium too cheap."
                )
                self._last_gate_rejection = {
                    "gate": "iv_rank_passed", "value": round(iv_rank, 2), "threshold": 0.30, "reason": "IV_RANK_TOO_LOW",
                }
            return
        self._audit_gate(strategy.name, "iv_rank_passed")

        # OI/PCR sentiment — logged for visibility, not gated. Fixed 2026-08-07:
        # consolidated redundant direction-confirmation gates -- VWAP, PCR, and
        # market breadth were 3 independent checks all re-asking "does the
        # broader market agree with this spread's direction", each required to
        # pass on top of the strategy's own EMA-based signal and the ADX
        # trend-strength gate. Requiring all three external confirmations to
        # independently agree shrank the joint pass rate multiplicatively even
        # on genuinely good setups (found live: zero credit_spread_v1/
        # iron_condor_v1 trades in 2.5+ weeks despite the base signal and ADX
        # gate being satisfied repeatedly). VWAP remains the sole blocking
        # direction-confirmation below -- most directly tied to this specific
        # stock's actual intraday price action, vs. PCR/breadth which are
        # broader-market proxies. oi_data itself is still fetched -- also used
        # by the crowded-strike check further down.
        redis = getattr(self, "_redis", None)
        oi_data = await get_oi_data(symbol, redis, kite=self._kite) if redis else None
        if oi_data and not pcr_allows_spread(oi_data.get("pcr"), spread_type):
            logger.debug(
                f"[CreditSpread] {symbol} PCR={oi_data['pcr']:.2f} opposes {spread_type} "
                "(logged only, no longer blocking -- see 2026-08-07 gate consolidation)"
            )

        # VWAP trend confirmation — session_vwap (added 2026-07-30) is a genuine
        # intraday VWAP built from only today's live-tick bars, matching what the
        # log messages below actually claim ("intraday bearish/bullish momentum").
        # Before this, `vwap` (still available, now used only as a fallback) was a
        # multi-day cumulative figure over ~750 5-min bars — a medium-term anchor,
        # not the intraday one this check was described as. Falls back to the
        # multi-day vwap only in the bootstrap edge case (no live bars yet).
        price_vwap = market_data.get("session_vwap")
        vwap = float(price_vwap if price_vwap else market_data.get("vwap", underlying_price))
        if vwap > 0:
            _vwap_buffer = 0.005  # 0.5% buffer — ignore tiny VWAP deviations
            if spread_type == "BULL_PUT_SPREAD" and underlying_price < vwap * (1 - _vwap_buffer):
                logger.info(
                    f"[CreditSpread] {symbol} BULL_PUT skipped — price Rs{underlying_price:.2f} "
                    f"below VWAP Rs{vwap:.2f} (intraday bearish momentum)"
                )
                self._last_gate_rejection = {
                    "gate": "direction_passed", "value": round(underlying_price, 2),
                    "threshold": round(vwap, 2), "reason": "BULL_PUT_BELOW_VWAP",
                }
                return
            if spread_type == "BEAR_CALL_SPREAD" and underlying_price > vwap * (1 + _vwap_buffer):
                logger.info(
                    f"[CreditSpread] {symbol} BEAR_CALL skipped — price Rs{underlying_price:.2f} "
                    f"above VWAP Rs{vwap:.2f} (intraday bullish momentum)"
                )
                self._last_gate_rejection = {
                    "gate": "direction_passed", "value": round(underlying_price, 2),
                    "threshold": round(vwap, 2), "reason": "BEAR_CALL_ABOVE_VWAP",
                }
                return
        self._audit_gate(strategy.name, "direction_passed")

        # Market breadth — logged for visibility, not gated (2026-08-07 gate
        # consolidation, see PCR comment above). breadth > 0.65: market
        # advancing; breadth < 0.35: market declining.
        _breadth_cs = None
        _redis_cs   = getattr(self, "_redis", None)
        if _redis_cs:
            try:
                _b_raw = await _redis_cs.get("market:breadth")
                if _b_raw:
                    _breadth_cs = json.loads(_b_raw).get("breadth")
            except Exception:
                pass
        if _breadth_cs is not None:
            if spread_type == "BEAR_CALL_SPREAD" and _breadth_cs > 0.65:
                logger.debug(
                    f"[CreditSpread] {symbol} BEAR_CALL: market breadth {_breadth_cs:.1%} > 65% "
                    "(broad market advancing, logged only, no longer blocking)"
                )
            if spread_type == "BULL_PUT_SPREAD" and _breadth_cs < 0.35:
                logger.debug(
                    f"[CreditSpread] {symbol} BULL_PUT: market breadth {_breadth_cs:.1%} < 35% "
                    "(broad market declining, logged only, no longer blocking)"
                )

        # ADX filter — credit spreads need a moderate directional trend (ADX 15–30).
        # ADX < 15: no trend, stock is ranging → condor territory not spread territory.
        # ADX > 30: trend too strong → risk of blowthrough on short strike.
        # Fixed 2026-08-06: `if _adx_cs > 0` treated "can't confirm ADX yet"
        # (insufficient history) as "assume we're in the safe [15,30] zone" --
        # block instead, consistent with every other unconfirmed-data case.
        _adx_cs = float(market_data.get("adx14", 0))
        _adx_cs_valid = bool(market_data.get("adx_valid", False))
        if not _adx_cs_valid:
            logger.info(
                f"[CreditSpread] {symbol} skipped — ADX not yet computable "
                "(insufficient history; cannot confirm trend is in the safe zone)"
            )
            self._last_gate_rejection = {
                "gate": "adx_passed", "value": None, "threshold": "15-30", "reason": "ADX_UNAVAILABLE",
            }
            return
        # EXPERIMENT (2026-10-08, explicit user instruction): band widened
        # 15-30 -> 5-45, then further to 0-70 after ASIANPAINT (ADX=47) was
        # the first clean credit_spread_v1 candidate of the day and still
        # got blocked just over the 45 ceiling.
        #
        # Reviewed 2026-11-06 (case-by-case loss review, 13 trades then):
        # ceiling restored 70 -> 45, a deliberate midpoint. That review
        # could only slice the data into a single ADX[30,45) bucket --
        # flagged then as "revisit once more trades accumulate past 45."
        #
        # REVISITED 2026-12-03 (user asked to investigate credit_spread_v1's
        # declining rolling PF before it hit the explicit 1.0 tripwire --
        # 2.39 lifetime had slid to 1.23 rolling over the prior 2 weeks). At
        # 26 trades with ADX data, the finer-grained picture the Nov 6
        # review couldn't see yet: ADX[25,40) is this strategy's best
        # range by far (10 trades, 80% win, +Rs31,527) -- NOT part of the
        # problem. The damage is concentrated specifically in ADX[40,45),
        # the current ceiling's own top sliver: 11 trades (the single
        # largest bucket, 42% of all ADX-tagged trades), 45% win, -Rs33,734
        # net -- including this strategy's single worst loss ever (LT,
        # ADX=44.2, -Rs24,671, short put blown through -207%) and its
        # worst BEAR_CALL loss (FORCEMOT, ADX=40.7, -Rs12,120). Both
        # directions (BULL_PUT and BEAR_CALL) lose in this specific band,
        # ruling out a direction-specific explanation -- an already-extended
        # trend this close to the ceiling is prone to a sharp reversal
        # through the short strike, the same lesson already learned for
        # ema_crossover_v1's own ADX ceiling. Ceiling tightened 45 -> 40,
        # precisely targeting the newly-resolved bad sub-band while leaving
        # the strategy's best range (25-40) untouched. The floor (currently
        # 0, effectively dead code below since ADX can't be negative) shows
        # a weaker, smaller signal in the same data (ADX<25: 5 trades, 60%
        # win, -Rs5,191) -- NOT changed this round, too thin a sample to
        # act on with any confidence.
        if _adx_cs < 0:
            logger.info(
                f"[CreditSpread] {symbol} skipped — ADX={_adx_cs:.1f} < 0 "
                "(no trend; condor regime)"
            )
            self._last_gate_rejection = {
                "gate": "adx_passed", "value": round(_adx_cs, 2), "threshold": 0, "reason": "ADX_TOO_LOW_CONDOR_TERRITORY",
            }
            return
        if _adx_cs > 40:
            logger.info(
                f"[CreditSpread] {symbol} skipped — ADX={_adx_cs:.1f} > 40 "
                "(trend too strong; blowthrough risk)"
            )
            self._last_gate_rejection = {
                "gate": "adx_passed", "value": round(_adx_cs, 2), "threshold": 40, "reason": "ADX_TOO_HIGH_BLOWTHROUGH_RISK",
            }
            self._last_signal_metrics["signal"] = "BULL_PUT" if "PUT" in spread_type else "BEAR_CALL"
            self._last_signal_metrics["close"] = underlying_price
            return
        self._audit_gate(strategy.name, "adx_passed")

        # Event/earnings calendar filter — block entries within 3 trading days.
        # Earnings and RBI events cause IV crush and gap risk that destroys spread edge.
        from src.market_data.event_calendar import has_event_within_days as _has_event
        # EXPERIMENT (2026-10-08, explicit user instruction): window shrunk
        # 5 -> 1 -> 0 trading days (this week's dense Q2 earnings calendar was
        # catching nearly every candidate at 1 day).
        #
        # Reviewed 2026-11-09 (then-vs-now gate review, explicit user
        # instruction: "0 -> 3", a deliberate midpoint, not a full restore
        # to 5): this gate's impact couldn't be verified retroactively the
        # way the ADX ceiling and min-credit floor were -- the event
        # calendar is a live-scraped Redis cache of upcoming events only,
        # with no historical record of what it showed on any past date, so
        # there's no way to check whether any of era 2's losing trades had
        # an earnings/RBI print inside the original 5-day window. 3 is a
        # precautionary compromise given that uncertainty, not a
        # data-backed number like the other two gates restored the same day.
        if await _has_event(symbol, getattr(self, "_redis", None), days=3):
            logger.info(
                f"[CreditSpread] {symbol} skipped — earnings or NSE event within 3 days"
            )
            self._last_gate_rejection = {
                "gate": "event_calendar_passed", "value": True, "threshold": False, "reason": "EVENT_WITHIN_3_DAYS",
            }
            return
        self._audit_gate(strategy.name, "event_calendar_passed")

        if spread_type == "BULL_PUT_SPREAD":
            opt          = "PE"
            short_strike = find_delta_strike(underlying_price, -0.20, "PE", dte, sigma, interval)
            long_strike  = find_delta_strike(underlying_price, -0.10, "PE", dte, sigma, interval)
            if long_strike >= short_strike:
                long_strike = short_strike - 2 * interval
            if underlying_price <= short_strike:
                logger.info(f"[CreditSpread] {symbol} skipped — price Rs{underlying_price:.2f} already at/below short put Rs{short_strike}")
                return
        else:
            opt          = "CE"
            short_strike = find_delta_strike(underlying_price,  0.20, "CE", dte, sigma, interval)
            long_strike  = find_delta_strike(underlying_price,  0.10, "CE", dte, sigma, interval)
            if long_strike <= short_strike:
                long_strike = short_strike + 2 * interval
            if underlying_price >= short_strike:
                logger.info(f"[CreditSpread] {symbol} skipped — price Rs{underlying_price:.2f} already at/above short call Rs{short_strike}")
                return

        # Resolve against the real, listed Zerodha contract (validates/corrects
        # the computed strike, uses the real tradingsymbol string). Fail-closed
        # (2026-08-14): None means the cache couldn't verify this contract --
        # skip the entry rather than trade a computed guess.
        resolved = await self._resolve_contract(symbol, expiry, short_strike, opt)
        if resolved is None:
            logger.warning(f"[CreditSpread] {symbol} skipped — no verified real contract for short strike {short_strike}.")
            return
        short_strike, short_contract = resolved
        resolved = await self._resolve_contract(symbol, expiry, long_strike, opt)
        if resolved is None:
            logger.warning(f"[CreditSpread] {symbol} skipped — no verified real contract for long strike {long_strike}.")
            return
        long_strike, long_contract = resolved

        # Avoid selling at crowded OI strikes (high OI = frequently tested)
        from src.market_data.nse_oi import is_strike_crowded
        if is_strike_crowded(short_strike, oi_data, opt):
            # Fixed 2026-08-21 (external review): search for a non-crowded
            # strike that ALSO keeps the real delta close to the original
            # 20-delta target, rather than blindly moving 1 interval and
            # letting delta drift unchecked -- see
            # _find_non_crowded_strike_within_delta_tolerance()'s docstring.
            _target_delta = -0.20 if opt == "PE" else 0.20
            _new_strike = self._find_non_crowded_strike_within_delta_tolerance(
                oi_data, opt, short_strike, interval, _target_delta,
                underlying_price, dte, sigma,
            )
            if _new_strike is None:
                logger.info(
                    f"[CreditSpread] {symbol} skipped — short strike {short_strike} is "
                    f"crowded OI and no non-crowded alternative within delta tolerance "
                    f"of target {_target_delta} was found nearby."
                )
                return
            logger.info(
                f"[CreditSpread] {symbol} short strike {short_strike} is crowded OI — "
                f"moved to {_new_strike} (delta-verified within tolerance of {_target_delta})"
            )
            short_strike = _new_strike
            resolved = await self._resolve_contract(symbol, expiry, short_strike, opt)
            if resolved is None:
                logger.warning(f"[CreditSpread] {symbol} skipped — no verified real contract for OI-bumped short strike {short_strike}.")
                return
            short_strike, short_contract = resolved
            # Re-validate spread geometry after OI bump
            if spread_type == "BULL_PUT_SPREAD":
                if long_strike >= short_strike:
                    long_strike = short_strike - 2 * interval
            else:  # BEAR_CALL_SPREAD
                if long_strike <= short_strike:
                    long_strike = short_strike + 2 * interval
            resolved = await self._resolve_contract(symbol, expiry, long_strike, opt)
            if resolved is None:
                logger.warning(f"[CreditSpread] {symbol} skipped — no verified real contract for re-validated long strike {long_strike}.")
                return
            long_strike, long_contract = resolved

        # Fixed 2026-08-21 (external review): re-verify the FINAL, actually-
        # resolved short strike's real delta against the original target --
        # covers both paths above (the ordinary resolve and the crowded-OI
        # one), since _resolve_contract() can itself silently snap to a
        # different real, listed strike than what was delta-targeted/
        # verified (see _resolved_strike_delta_ok()'s docstring). Fail
        # closed, matching this function's convention elsewhere.
        _short_target_delta = -0.20 if opt == "PE" else 0.20
        if not self._resolved_strike_delta_ok(short_strike, opt, _short_target_delta, underlying_price, dte, sigma):
            logger.warning(
                f"[CreditSpread] {symbol} skipped — resolved short strike {short_strike} "
                f"drifted outside delta tolerance of target {_short_target_delta} after "
                "contract-cache resolution."
            )
            return
        self._audit_gate(strategy.name, "contract_resolved")

        # Fixed 2026-09-04 (live incident): the ATR-fallback branch inside
        # get_entry_prices_for_spread() (used when a leg's real live quote is
        # unavailable) needs the ACTUAL number of strike-intervals each leg
        # sits OTM -- without these, it silently defaulted to
        # short_otm_intervals=0 (treats the short leg as ATM) and
        # long_otm_intervals=2, regardless of where delta-targeting actually
        # placed these strikes (typically several intervals OTM, further
        # depending on volatility/strike grid). That overstated the short
        # leg's estimated premium (and understated the long leg's, relative
        # to its real OTM distance), inflating the reported net credit and
        # mis-pricing the long leg's real BUY limit order. iron_condor_v1's
        # sibling call site was already given this treatment; this one never
        # was. Computed from the real, resolved strikes now in scope.
        _short_otm = round(abs(short_strike - underlying_price) / interval) if interval else 0
        _long_otm  = round(abs(long_strike - underlying_price) / interval) if interval else 2
        _entry_prices = await get_entry_prices_for_spread(
            symbol, short_contract, long_contract,
            kite=self._kite, redis=getattr(self, "_redis", None),
            atr=atr, dte=dte,
            short_otm_intervals=_short_otm, long_otm_intervals=_long_otm,
        )
        if _entry_prices is None:
            logger.warning(
                f"[CreditSpread] {symbol} skipped — short/long leg quotes inverted or "
                "unreliable (fail-closed, not placing a LIMIT order on a guessed price)."
            )
            return
        short_p, long_p = _entry_prices

        # EXPERIMENT (2026-12-14, live incident) -- see _process_signal()'s
        # matching comment and _MIN_ENTRY_OPTION_PREMIUM's docstring for the
        # full data. The short leg is what this check matters for -- it's
        # the one actually SOLD, and a too-cheap short premium is exactly
        # the "tiny absolute price move becomes a destabilizing percentage
        # swing" pattern the data showed.
        if short_p < self._MIN_ENTRY_OPTION_PREMIUM:
            logger.info(
                f"[CreditSpread] {symbol} skipped — short leg premium Rs{short_p:.2f} "
                f"< Rs{self._MIN_ENTRY_OPTION_PREMIUM:.2f} floor (too cheap/illiquid)."
            )
            self._last_gate_rejection = {
                "gate": "option_quality_passed", "value": round(short_p, 2),
                "threshold": self._MIN_ENTRY_OPTION_PREMIUM, "reason": "OPTION_PREMIUM_TOO_LOW",
            }
            return

        if not await self._check_multi_leg_liquidity(strategy, "CreditSpread", [short_contract, long_contract]):
            return
        self._audit_gate(strategy.name, "option_quality_passed")

        net_credit = round(short_p - long_p, 2)
        total_credit = net_credit * lot_size

        # HV/IV ratio — logged for visibility, not gated. Fixed 2026-08-07: this
        # was a THIRD independent "is premium rich enough to sell" check on top
        # of VIX>=12 (market-wide) and IV Rank>=0.30 (stock-specific vs its own
        # history) -- all three asking essentially the same question from
        # different angles. Three multiplicative richness gates shrank the
        # joint pass rate without adding much information beyond what VIX + IV
        # Rank already capture; see the 2026-08-07 gate-consolidation note on
        # the PCR check above for the fuller rationale and the live evidence
        # (zero credit_spread_v1 trades in 2.5+ weeks).
        if short_p > 0 and _atr_sigma > 0:
            from src.market_data.option_chain import implied_vol as _iv_fn
            _T = max(dte, 1) / 365.0
            _market_iv = _iv_fn(short_p, underlying_price, short_strike, _T, opt)
            if _market_iv is not None and _market_iv > 0:
                _iv_hv_ratio = _market_iv / _atr_sigma
                if _iv_hv_ratio < 1.1:
                    logger.debug(
                        f"[CreditSpread] {symbol} IV/HV={_iv_hv_ratio:.2f} < 1.10: "
                        f"market IV ({_market_iv:.1%}) not rich enough vs realized HV ({_atr_sigma:.1%}) "
                        "(logged only, no longer blocking)"
                    )
                else:
                    logger.debug(
                        f"[CreditSpread] {symbol} IV/HV={_iv_hv_ratio:.2f} "
                        f"(IV={_market_iv:.1%} / HV={_atr_sigma:.1%}) — premium selling edge confirmed"
                    )

        # Fee viability check — 2 entry + 2 exit orders × ₹20 brokerage = ₹80 minimum fees.
        # Require at least ₹350 net credit so fees (₹80–120 round trip) don't eat the trade.
        MIN_SPREAD_NET_CREDIT = 350.0
        if total_credit < MIN_SPREAD_NET_CREDIT:
            logger.info(
                f"[CreditSpread] {symbol} skipped — net credit ₹{total_credit:.0f} "
                f"too low (min ₹{MIN_SPREAD_NET_CREDIT:.0f} after fees). "
                f"SELL@{short_p} BUY@{long_p} x {lot_size} lots."
            )
            self._last_gate_rejection = {
                "gate": "min_credit", "value": round(total_credit, 2),
                "threshold": MIN_SPREAD_NET_CREDIT, "reason": "NET_CREDIT_BELOW_FEE_FLOOR",
            }
            # Fixed 2026-11-06 (same fix as this function's ADX>70 gate above).
            self._last_signal_metrics["signal"] = (
                "BULL_PUT" if "PUT" in spread_type else "BEAR_CALL"
            )
            self._last_signal_metrics["close"] = underlying_price
            return

        # Risk/reward check: net credit must be ≥ MIN_CREDIT_PCT_OF_WING of wing width.
        # A ₹50 spread collecting only ₹5 has a 1:9 risk/reward — not viable.
        # At the original 20% floor: a ₹50 wing must collect ≥₹10 (1:4 R/R).
        #
        # EXPERIMENT (2026-10-09, explicit user instruction: "loosen it a
        # little bit"): lowered 0.20 -> 0.10, a deliberately modest cut (not
        # the aggressive multi-x jumps used for the other gates this
        # session) -- this is a risk/reward floor, not a liquidity or
        # contract-resolution check, so a smaller nudge was asked for.
        #
        # Reviewed 2026-11-09 (then-vs-now gate review, explicit user
        # instruction: "0.10 -> 0.15", a deliberate midpoint, not a full
        # restore to 0.20): of era 2's 13 real trades since this floor
        # loosened, 12 (92%) only existed because of this exact cut -- their
        # true credit/wing_width ratio sat in the 10-20% band the original
        # 20% floor would have blocked. That bucket alone was net -Rs29,694
        # (every big loss: FORCEMOT, RELIANCE, AXISBANK, ONGC, COALINDIA,
        # WIPRO). The one trade that would have cleared the ORIGINAL 20%
        # floor anyway (PATANJALI, ratio=30.4%) was also the single biggest
        # winner in this strategy's history, +Rs13,136. 0.15 keeps slightly
        # more volume than a full revert while cutting the thinnest
        # (10-15%) end of the loosened band entirely.
        spread_width_pts = abs(short_strike - long_strike)
        MIN_CREDIT_PCT_OF_WING = 0.15
        if net_credit < spread_width_pts * MIN_CREDIT_PCT_OF_WING:
            logger.info(
                f"[CreditSpread] {symbol} skipped — net credit ₹{net_credit:.2f} < "
                f"{MIN_CREDIT_PCT_OF_WING:.0%} of wing width ({spread_width_pts} pts × "
                f"{MIN_CREDIT_PCT_OF_WING:.0%} = ₹{spread_width_pts * MIN_CREDIT_PCT_OF_WING:.2f}). "
                f"R/R too poor."
            )
            self._last_gate_rejection = {
                "gate": "min_credit", "value": round(net_credit, 2),
                "threshold": round(spread_width_pts * MIN_CREDIT_PCT_OF_WING, 2), "reason": "RISK_REWARD_TOO_POOR",
            }
            # Fixed 2026-11-06 (same fix as this function's ADX>70 gate above).
            self._last_signal_metrics["signal"] = (
                "BULL_PUT" if "PUT" in spread_type else "BEAR_CALL"
            )
            self._last_signal_metrics["close"] = underlying_price
            return

        # Margin check — in live mode verify we have enough balance before placing.
        # Fixed 2026-09-04 (thorough cross-check of all strategies): comment
        # corrected -- this is the GROSS wing width, not max loss (max loss
        # = wing width - net_credit, computed correctly a few lines below as
        # _capital_at_risk). Not netting the credit here is intentionally
        # conservative (over-requires margin, never under-requires it), so
        # this was a comment/behavior mismatch, not a bug -- just describing
        # the wrong figure.
        spread_width   = abs(short_strike - long_strike)
        required_margin = spread_width * lot_size   # gross wing width (conservative; does not net credit)
        if not await self._check_available_margin(required_margin):
            logger.warning(
                f"[CreditSpread] {symbol} skipped — insufficient margin "
                f"(need ~Rs{required_margin:,.0f})"
            )
            self._last_gate_rejection = {
                "gate": "margin_passed", "value": None, "threshold": round(required_margin, 2),
                "reason": "INSUFFICIENT_MARGIN",
            }
            return
        self._audit_gate(strategy.name, "margin_passed")

        # Max-loss figure for the per-strategy capital budget check (risk layer 5)
        # — passed explicitly since the short leg below is a SELL (see
        # RiskManager.validate_trade's capital_at_risk docstring for why the
        # default computation can't see it).
        _capital_at_risk = (spread_width - net_credit) * lot_size

        logger.info(
            f"[CreditSpread] {spread_type} {symbol} | SELL {short_contract}@Rs{short_p} "
            f"BUY {long_contract}@Rs{long_p} credit=Rs{net_credit}x{lot_size}=Rs{total_credit:.0f} "
            f"DTE={dte} IV_rank={iv_rank} PCR={oi_data['pcr'] if oi_data else 'N/A'}"
        )

        short_order = await self.order_manager.place_order(
            short_contract, "SELL", lot_size, short_p,
            is_spread_leg=False, strategy_name=strategy.name,
            iv_rank=iv_rank, vix=vix, capital_at_risk=_capital_at_risk,
        )
        if not short_order or short_order.order_status != "OPEN":
            logger.warning(f"[CreditSpread] Short leg rejected: {short_contract}")
            if short_order and short_order.order_status == "REJECTED_BY_RISK":
                self._exited_today.add((strategy.name, symbol))  # stop retrying every minute
            return

        long_order = await self.order_manager.place_order(
            long_contract, "BUY", lot_size, long_p,
            is_spread_leg=True, strategy_name=strategy.name,
        )
        if not long_order or long_order.order_status != "OPEN":
            logger.error(f"[CreditSpread] Long leg failed: {long_contract}. Unwinding short.")
            from src.market_data.option_chain import get_option_quote as _gq
            _unwind_p = await _gq(short_contract, getattr(self, "_kite", None), getattr(self, "_redis", None)) or short_p
            _unwind_order = await self.order_manager.place_order(
                short_contract, "BUY", lot_size, _unwind_p,
                is_spread_leg=True, is_exit_order=True,
            )
            _bad_uw = {"REJECTED", "REJECTED_BY_RISK", "CANCELLED", "FAILED"}
            if _unwind_order is None or getattr(_unwind_order, "order_status", "") in _bad_uw:
                logger.critical(
                    f"[CreditSpread] UNWIND FAILED for {short_contract} — "
                    f"naked short may remain open. MANUAL INTERVENTION REQUIRED."
                )
                await self._notify(
                    f"CRITICAL: CreditSpread unwind FAILED\n"
                    f"Contract: {short_contract}\nSymbol: {symbol}\n"
                    f"Action required: manually close BUY {lot_size} {short_contract}"
                )
                # Do NOT add to _exited_today so operator can investigate
            else:
                self._exited_today.add((strategy.name, symbol))
            return
        self._audit_gate(strategy.name, "trade_placed")

        self._today_order_count += 2

        # Fixed 2026-08-13: entry-side counterpart of the exit-side fill-price
        # fix earlier today (see _check_spread_exits). short_p/long_p are the
        # pre-trade QUOTES fed into place_order() -- the orders above already
        # carry the real fill_price (place_order() reconciles it synchronously,
        # "fixed 2026-08-07"), but it was never read here. Used for both the
        # journal's entry_price (P&L reporting) and short_premium/long_premium
        # (which drive every SL/profit-target check and the exit pnl calc in
        # _check_spread_exits) -- so a stale quote baseline wasn't just a
        # reporting error, it skewed live exit decisions on open positions.
        # net_credit stays quote-based below for _capital_at_risk symmetry
        # (add_deployed_capital at entry / release_deployed_capital at exit
        # must use the same basis, and that's a pre-trade risk budget, not a
        # P&L figure).
        short_fill = self._real_fill(short_order, short_p)
        long_fill  = self._real_fill(long_order,  long_p)

        # Added 2026-08-21 (external review): "the critical number for a
        # credit spread is credit/max_loss" -- data collection only, not a
        # gate (the 20%-of-wing-width check above already gates on this
        # same ratio's near-equivalent; this stores the precise figure for
        # later expectancy analysis across the actual traded distribution).
        _credit_to_max_loss = (
            round(net_credit / (spread_width - net_credit) * 100, 2)
            if (spread_width - net_credit) > 0 else None
        )
        _daily_atr = self.rs_ranker.get_daily_atr_pct(symbol) if getattr(self, "rs_ranker", None) else None

        # Added 2026-08-21 (second-opinion review, P1 #8): actual entry
        # Greeks/IV/wing width, computed from the FINAL resolved strikes
        # and real fills -- pure data collection for later analysis, not a
        # gate. Single-sided (credit_spread_v1 only trades one side) --
        # populates the PE columns for a BULL_PUT_SPREAD or the CE columns
        # for a BEAR_CALL_SPREAD, leaving the other side NULL.
        #
        # Fixed 2026-08-28 (metrics-calculation audit): this had no
        # try/except, unlike almost everywhere else in this file -- and it
        # runs AFTER both legs are already filled at the broker. An
        # exception here (bs_delta/implied_vol are pure math but not
        # exception-proof against a degenerate strike/price) would have
        # propagated up and skipped _log_trade_open() below entirely --
        # a real, live position with no journal entry, no deployed-capital
        # tracking, and no GTT backstop. This is analytics data collection,
        # not a trade decision, so it fails open to None/unpopulated
        # Greeks rather than risking the position itself going untracked.
        _greeks_kwargs = dict(put_wing_width=None, call_wing_width=None,
                              put_short_delta=None, call_short_delta=None,
                              put_long_delta=None, call_long_delta=None,
                              put_iv=None, call_iv=None)
        try:
            from src.market_data.option_chain import bs_delta, implied_vol as _implied_vol_fn
            _T_entry = max(dte, 1) / 365.0
            _short_delta_val = bs_delta(underlying_price, short_strike, _T_entry, sigma, opt)
            _long_delta_val  = bs_delta(underlying_price, long_strike,  _T_entry, sigma, opt)
            _short_iv_val = _implied_vol_fn(short_fill, underlying_price, short_strike, _T_entry, opt)
            if opt == "PE":
                _greeks_kwargs.update(put_short_delta=_short_delta_val, put_long_delta=_long_delta_val,
                                       put_iv=_short_iv_val, put_wing_width=spread_width)
            else:
                _greeks_kwargs.update(call_short_delta=_short_delta_val, call_long_delta=_long_delta_val,
                                       call_iv=_short_iv_val, call_wing_width=spread_width)
        except Exception as _greeks_exc:
            logger.warning(
                f"[CreditSpread] {symbol}: entry Greeks/IV computation failed "
                f"(position already filled, journaling continues without them) — {_greeks_exc}"
            )

        journal_id = await self._log_trade_open(
            strategy=strategy.name, underlying=symbol,
            structure_type=spread_type,
            contracts=[short_contract, long_contract],
            entry_price=round(short_fill - long_fill, 2), quantity=lot_size,
            market_data=market_data, iv_rank=iv_rank, vix=vix, regime=regime,
            daily_atr_pct=_daily_atr, credit_to_max_loss_pct=_credit_to_max_loss,
            **_greeks_kwargs,
        )
        # Track deployed capital by actual max loss (width - net credit), not just
        # the long/hedge leg's premium — found this was previously never called at
        # entry at all (only reconciled once daily at market open from overnight
        # positions — see on_market_open), so the per-strategy budget check
        # (risk_manager.validate_trade layer 5) was silently a no-op for every
        # same-day credit spread entry. Max loss is also a far more accurate risk
        # figure than hedge-leg premium: a wide spread's long leg can cost almost
        # the same regardless of width, while the real capital at risk scales
        # directly with width.
        #
        # Fixed 2026-08-21 (second-opinion review): _capital_at_risk (used
        # for the PRE-TRADE risk_manager.validate_trade() gate a few lines
        # above, via capital_at_risk=_capital_at_risk) is necessarily
        # quote-based -- fills don't exist yet at that point. But the
        # RESERVATION booked here happens AFTER short_fill/long_fill are
        # known, so there's no reason to keep using the pre-trade estimate
        # for it -- recompute from the real fills so the deployed-capital
        # figure reflects actual economic risk, not entry-slippage-skewed
        # quotes. _check_spread_exits' matching release_deployed_capital
        # call now uses the same real-fill basis (spread["short_premium"] -
        # spread["long_premium"], which already store short_fill/long_fill)
        # so add/release stay symmetric.
        _capital_at_risk_actual = (spread_width - (short_fill - long_fill)) * lot_size
        self.risk_manager.add_deployed_capital(strategy.name, _capital_at_risk_actual)

        # I: place exchange-level GTT backstop on the short leg (live mode only).
        # If server crashes entirely, this fires at Zerodha when price hits 2.5× entry.
        # Uses the real fill (see short_fill above), not the quote, so the
        # trigger level reflects what was actually paid.
        #
        # Fixed 2026-08-21 (external review): this used to run AFTER
        # publishing to _active_spreads (with gtt_id=None, updated
        # afterward) -- that ordering left a real async-timing gap. A
        # CONCURRENT exit-check cycle (_check_spread_exits, on its own
        # independent timer) could see the newly-registered spread mid-GTT-
        # placement, run a normal exit for it, and call
        # _cancel_gtt(gtt_id=None, ...) -- a no-op, since the id didn't
        # exist yet -- so the real GTT placed moments later at Zerodha
        # would be left orphaned: uncancelled, for a position the engine no
        # longer tracks. If that stray GTT later triggered, it would place
        # a real, completely unexpected BUY order. Placing the GTT FIRST
        # and publishing the complete dict (gtt_id already resolved) in one
        # atomic assignment closes this window entirely.
        _gtt_id = await self._place_gtt_backstop(short_contract, lot_size, short_fill)

        # Fixed 2026-08-20 (deep review): inserting a new key here used to run
        # unlocked, while the independently-scheduled 10-second exit-only job
        # iterates this exact dict under _exit_cycle_lock. If that iteration
        # was suspended at an await inside its loop body (e.g. get_option_quote)
        # right as this insert landed, resuming it raises "dictionary changed
        # size during iteration", silently aborting the SL/profit/breach check
        # for every OTHER spread still left in that pass. The lock only ever
        # protected exits against each other, not against a concurrent entry.
        async with self._exit_cycle_lock:
            self._active_spreads[symbol] = {
                "spread_type":    spread_type,
                "short_contract": short_contract, "long_contract":  long_contract,
                "short_strike":   short_strike,   "long_strike":    long_strike,
                "option_type":    opt,
                "short_premium":  short_fill,      "long_premium":   long_fill,
                "net_credit":     net_credit,     "lot_size":       lot_size,
                "journal_id":     journal_id,
                "strategy_name":  strategy.name,
                "expiry_date":    expiry.isoformat(),
                "entry_date":     now_ist().replace(tzinfo=None).date().isoformat(),
                "entry_vix":      vix or 0.0,    # E: stored for VIX spike threshold adjustment
                "gtt_id":         _gtt_id,
            }
        if self._ltp_poller:
            self._ltp_poller.register_option_contracts([short_contract, long_contract])

        await self._persist_state()

        await self._notify(
            f"CREDIT SPREAD OPENED\n"
            f"Strategy: {strategy.name} | {spread_type}\n"
            f"Underlying: {symbol} @ Rs{underlying_price:.2f} | DTE: {dte}\n"
            f"SELL {short_contract} @ Rs{short_p:.2f} (delta~0.20)\n"
            f"BUY  {long_contract}  @ Rs{long_p:.2f}  (delta~0.10)\n"
            f"Net credit: Rs{net_credit:.2f} x {lot_size} = Rs{net_credit*lot_size:,.2f}\n"
            f"Max profit: Rs{net_credit*lot_size:,.2f} | "
            f"Max loss: Rs{(spread_width - net_credit)*lot_size:,.2f}\n"
            f"IV Rank: {f'{iv_rank:.2f}' if iv_rank is not None else 'N/A'} | "
            f"VIX: {f'{vix:.1f}' if vix else 'N/A'}"
        )

    async def _resolve_pending_exit_order(self, pending_order_id: Optional[int]):
        """
        Fixed 2026-08-21 (deep review): every exit call site used to treat
        any order_status other than REJECTED/REJECTED_BY_RISK/CANCELLED/
        FAILED as "closed successfully" -- including PENDING_VERIFICATION,
        which order_manager.place_order() deliberately returns when a
        client-side timeout occurs AND the broker-side reconciliation check
        itself also fails to confirm anything (genuinely unknown outcome,
        see place_order()'s own docstring). Treating that as a successful
        close popped the position from tracking, released capital, and
        journaled an exit at the pre-trade quote -- if the order later
        actually failed at the broker, the real position stayed open,
        unmonitored, with the journal showing a fictitious exit.

        Not treating it as closed isn't enough on its own, though: naively
        retrying (calling place_order() again next cycle) would submit a
        genuinely NEW order with its own broker-side idempotency tag --
        Zerodha has no way to dedupe that against the still-unresolved
        PENDING_VERIFICATION order, risking two real closing orders for the
        same leg if the first one actually did go through. So callers store
        the PENDING_VERIFICATION order's id instead of resubmitting, and
        pass it back in here on the next cycle to check whether
        order_manager's own _retry_pending_verification_orders() (already
        running every cycle via expire_stale_orders()) has since resolved
        it -- resubmission only happens once the order is confirmed to have
        genuinely failed, not merely because we're still waiting to find out.

        Returns ("still_pending", order), ("resolved_ok", order),
        ("resolved_bad", order), or ("none", None) if there was nothing to
        check (no pending id, or the order row is gone).
        """
        if pending_order_id is None:
            return "none", None
        order = await self.order_manager.order_repo.get_by_id(pending_order_id)
        if order is None:
            return "none", None
        if order.order_status == "PENDING_VERIFICATION":
            return "still_pending", order
        if order.order_status in ("REJECTED", "REJECTED_BY_RISK", "CANCELLED", "FAILED"):
            return "resolved_bad", order
        return "resolved_ok", order

    async def _check_contract_still_real(
        self, underlying: str, expiry: datetime, legs: List[Tuple[str, float, str]],
    ) -> None:
        """
        Added 2026-11-12 (live incident: ONGC's open credit_spread found
        trading on strikes 222.5/215, neither a real listed NSE contract --
        see self._contract_mismatch_alerted's docstring in __init__ for the
        full incident and why this only alerts, never force-closes).

        legs: (leg_label, stored_strike, option_type) tuples, e.g.
        [("short", spread["short_strike"], opt), ("long", spread["long_strike"], opt)].
        Reuses get_real_contract() -- the SAME validation entries are
        supposed to pass at entry time -- rather than inventing new
        matching logic: if it now resolves a DIFFERENT strike than what's
        stored, the stored one was never real (or stopped being real,
        though NSE strikes are not actually removed mid-contract-life in
        practice -- "never was" is the realistic case). A cache miss (no
        data for this symbol/expiry at all) is inconclusive, not a
        mismatch -- skipped, not alerted.
        """
        if underlying in self._contract_mismatch_alerted:
            return
        redis = getattr(self, "_redis", None)
        if not redis:
            return
        from src.market_data.option_chain import get_real_contract
        for leg_label, stored_strike, option_type in legs:
            try:
                real = await get_real_contract(underlying, expiry, stored_strike, option_type, redis)
            except Exception:
                continue
            if real is None:
                continue
            _, real_strike = real
            if real_strike != stored_strike:
                self._contract_mismatch_alerted.add(underlying)
                logger.critical(
                    f"CONTRACT MISMATCH: {underlying} {leg_label} leg's stored strike "
                    f"{stored_strike} is not a real listed NSE strike -- the real-contract "
                    f"cache resolves this expiry/option-type to {real_strike} instead."
                )
                await self._notify(
                    f"CONTRACT MISMATCH ALERT\n{underlying} ({leg_label} leg): stored strike "
                    f"{stored_strike} isn't a real NSE-listed contract -- real cache says "
                    f"{real_strike}. This position will still exit via normal stop-loss/"
                    "DTE logic (premium estimated from the underlying, since no real quote "
                    "exists for it), but its final P&L will be theoretical, not market-real."
                )
                return

    async def _check_spread_exits(self, active_strategies: Dict[str, Any]) -> None:
        if not self._active_spreads:
            return

        # Fallback only -- each spread's real dte is computed per-iteration
        # below from its own stored expiry_date (see the 2026-08-20 fix note
        # in the loop).
        expiry = get_near_month_expiry()
        profit_closes: List[str] = []
        adverse_closes: List[str] = []

        cs_strategy = next(
            (s for s in active_strategies.values()
             if s.__class__.__name__ == "CreditSpreadStrategy"), None
        )

        for underlying, spread in self._active_spreads.items():
            try:
                # Fixed 2026-11-05 (external review finding #3): this used to
                # skip the ENTIRE position on missing underlying data, before
                # ever attempting each leg's own option quote -- a transient
                # underlying-feed gap could block premium-based stop/target
                # checks that don't actually need the underlying at all, even
                # though the option contracts themselves were still quotable.
                # The single-leg path (_check_open_option_exits()) was
                # already fixed this way on 2026-09-xx; mirrors that exact
                # pattern (same _stale_data_since/_stale_data_alerted
                # trackers, keyed by underlying -- general-purpose, not
                # single-leg-specific) instead of re-inventing one. Every
                # downstream read of market_data below already goes through
                # .get() with a safe default, and the one check that
                # genuinely needs the underlying (strike breach) already
                # guards on `current_price > 0` -- substituting {} here was
                # enough to let everything else degrade gracefully instead
                # of bailing out wholesale.
                _raw_market_data = await self._get_market_data(underlying)
                _now_naive = now_ist().replace(tzinfo=None)
                if _raw_market_data is None:
                    _since = self._stale_data_since.setdefault(underlying, _now_naive)
                    _stale_secs = (_now_naive - _since).total_seconds()
                    if (
                        _stale_secs >= self._STALE_DATA_ALERT_SECONDS
                        and underlying not in self._stale_data_alerted
                    ):
                        self._stale_data_alerted.add(underlying)
                        logger.critical(
                            f"Market data for {underlying} has been stale for "
                            f"{_stale_secs:.0f}s while a credit_spread_v1 position is open."
                        )
                        await self._notify(
                            f"DATA STALENESS ALERT\n{underlying}: market data stale for "
                            f"{_stale_secs:.0f}s+ while a credit_spread_v1 position is open.\n"
                            "Premium-based stop/target exits are still running off each "
                            "leg's own option quote where available; underlying-based "
                            "breach checks are paused until fresh data returns."
                        )
                else:
                    self._stale_data_since.pop(underlying, None)
                    self._stale_data_alerted.discard(underlying)
                market_data = _raw_market_data or {}

                # Fixed 2026-08-20 (deep review): dte used to be the module-level
                # near-month expiry's DTE for every spread, but a spread rolled to
                # NEXT month at entry (get_entry_expiry(), when near-month DTE was
                # already < entry_min_dte) has a real expiry that
                # get_near_month_expiry() won't reflect for up to ~2 weeks (it
                # only rolls forward once DTE < 7). For that whole window this
                # spread's DTE floor, DTE-tiered profit thresholds, and delta
                # calc's time-to-expiry were all computed off the wrong, too-small
                # DTE -- risking force-closing a healthy position weeks early.
                try:
                    spread_expiry = datetime.fromisoformat(spread["expiry_date"])
                except (KeyError, ValueError, TypeError):
                    spread_expiry = expiry
                dte = (spread_expiry - now_ist().replace(tzinfo=None)).days

                current_price = float(market_data.get("close", 0))
                atr = float(market_data.get("atr14", 0))
                opt = spread["option_type"]

                await self._check_contract_still_real(
                    underlying, spread_expiry,
                    [("short", spread["short_strike"], opt), ("long", spread["long_strike"], opt)],
                )

                # Try real Kite LTP first (same source as entry pricing via get_entry_prices_for_spread).
                # BS fallback uses 5-min ATR which underestimates annualised vol by ~8×, causing
                # exits to show near-zero option prices and triggering fake "max profit" exits.
                from src.market_data.option_chain import get_option_quote
                kite  = getattr(self, "_kite",  None)
                redis = getattr(self, "_redis", None)
                short_ltp = await get_option_quote(spread["short_contract"], kite, redis)
                long_ltp  = await get_option_quote(spread["long_contract"],  kite, redis)

                if short_ltp and short_ltp > 0:
                    cur_short = short_ltp
                elif current_price > 0:
                    cur_short = estimate_option_premium(atr, dte, underlying_price=current_price, strike=spread["short_strike"], option_type=opt)
                else:
                    cur_short = spread["short_premium"]

                if long_ltp and long_ltp > 0:
                    cur_long = long_ltp
                elif current_price > 0:
                    cur_long = estimate_option_premium(atr, dte, underlying_price=current_price, strike=spread["long_strike"], option_type=opt)
                else:
                    cur_long = spread["long_premium"]

                min_dte     = getattr(cs_strategy, "min_dte", 7) if cs_strategy else 7
                exit_reason: Optional[str] = None

                # C: near-expiry restore — force close immediately on first cycle after restart
                if underlying in self._close_on_first_cycle:
                    exit_reason = f"Near-expiry forced close (restored expiry={spread.get('expiry_date')})"
                elif dte < min_dte:
                    exit_reason = f"DTE={dte} < {min_dte}"

                if exit_reason is None and current_price > 0:
                    ss = spread["short_strike"]
                    if spread["spread_type"] == "BULL_PUT_SPREAD" and current_price < ss:
                        exit_reason = f"Put breach: {underlying} Rs{current_price:.2f} < short Rs{ss}"
                    elif spread["spread_type"] == "BEAR_CALL_SPREAD" and current_price > ss:
                        exit_reason = f"Call breach: {underlying} Rs{current_price:.2f} > short Rs{ss}"

                # E: VIX spike → tighten thresholds before normal manage_position check.
                # If VIX has risen 50%+ from entry, IV expansion works against short options —
                # take 60% profit early and use 1.5× SL instead of waiting for full 2× SL.
                # Fixed 2026-11-05 (external review finding #6): both profit-
                # target checks below (VIX-spike profit, DTE-tiered profit)
                # used to fire purely off the SHORT leg's own premium decay --
                # the short leg hitting 40%/its DTE-tiered target doesn't mean
                # the SPREAD is profitable, since the long leg could have lost
                # more than the short leg gained in the meantime. Confirmed
                # this is a real, not just theoretical, gap: the matching
                # iron_condor check (same pattern, fixed the same day) had
                # already been observed live closing at a net LOSS while its
                # own exit_reason said "75%+ profit" (COALINDIA/ITC, 2026-10-20).
                # Stop-loss/breach/DTE-expiry exits above are deliberately
                # UNCHANGED -- those are risk exits, correctly triggered by a
                # single leg's own threat regardless of the other leg.
                _net_spread_pnl = (spread["short_premium"] - cur_short) - (spread["long_premium"] - cur_long)

                if exit_reason is None:
                    _entry_vix = spread.get("entry_vix", 0.0)
                    if _entry_vix > 0:
                        _cur_vix = await self._get_cached_vix()
                        if _cur_vix and _cur_vix >= _entry_vix * 1.5:
                            if cur_short >= spread["short_premium"] * 1.5:
                                exit_reason = (
                                    f"VIX spike SL (entry {_entry_vix:.1f}→now {_cur_vix:.1f}): "
                                    f"short ₹{cur_short:.2f} ≥ 1.5× — exiting early"
                                )
                            elif cur_short <= spread["short_premium"] * 0.40 and _net_spread_pnl > 0:
                                pnl_pct = (spread["short_premium"] - cur_short) / spread["short_premium"] * 100
                                exit_reason = (
                                    f"VIX spike profit (entry {_entry_vix:.1f}→now {_cur_vix:.1f}): "
                                    f"60% captured ({pnl_pct:.1f}%), net spread Rs{_net_spread_pnl:.2f} — exiting early"
                                )

                # DTE-tiered profit target — accept less profit as gamma risk rises near expiry.
                # Base tier (DTE > 21) comes from the strategy's own profit_close_pct so tuning
                # that parameter actually changes behavior (it previously didn't — the engine
                # hardcoded 0.25 here, matching iron condor's already-correct pattern below).
                # DTE 15–21: 65% profit; DTE 8–14: 55% profit; DTE ≤ 7 is caught by min_dte above.
                if exit_reason is None:
                    _dte_profit_pct = getattr(cs_strategy, "profit_close_pct", 0.25) if cs_strategy else 0.25
                    if dte <= 14:
                        _dte_profit_pct = max(_dte_profit_pct, 0.45)
                    elif dte <= 21:
                        _dte_profit_pct = max(_dte_profit_pct, 0.35)
                    if cur_short <= spread["short_premium"] * _dte_profit_pct and _net_spread_pnl > 0:
                        _captured = round((1 - cur_short / spread["short_premium"]) * 100, 1)
                        exit_reason = (
                            f"DTE-tiered profit (DTE={dte}): "
                            f"{_captured}% captured, net spread Rs{_net_spread_pnl:.2f} — target {100 - int(_dte_profit_pct * 100)}%"
                        )

                if exit_reason is None and cs_strategy:
                    result = cs_strategy.manage_position(
                        {"short_premium": spread["short_premium"]}, cur_short
                    )
                    if result == "EXIT":
                        pnl_pct = (spread["short_premium"] - cur_short) / spread["short_premium"] * 100
                        exit_reason = (
                            f"{cs_strategy.name} short Rs{spread['short_premium']:.2f} "
                            f"-> Rs{cur_short:.2f} ({pnl_pct:+.1f}%)"
                        )

                # Delta-based exit — short leg delta > 0.40 signals the strike is under threat.
                # Fixed 2026-08-28 (metrics-calculation audit): this used to always price
                # delta off the ATR-derived historical-vol proxy, even though the ENTRY
                # side was upgraded 2026-08-21 to prefer live market IV (_get_live_sigma())
                # specifically because the ATR proxy was found unsuitable for IV-labeled
                # gates. A real vol skew/spike between entry and now (exactly the scenario
                # this exit check exists to catch) was invisible to it. Same fail-open
                # pattern as _get_live_sigma() itself: real market IV when available, ATR
                # proxy as the fallback, never silently skipped.
                if exit_reason is None and current_price > 0:
                    try:
                        from src.market_data.option_chain import atr_to_annualised_vol, bs_delta
                        _atr_sig = atr_to_annualised_vol(atr * _5MIN_ATR_SCALE, current_price) if atr > 0 else 0.0
                        _interval = await self._get_strike_interval(underlying, spread_expiry)
                        _sig = await self._get_live_sigma(underlying, current_price, dte, _interval, spread_expiry, _atr_sig)
                        if _sig > 0:
                            _T = max(dte, 1) / 365.0
                            _delta = bs_delta(
                                current_price, spread["short_strike"], _T, _sig, spread["option_type"]
                            )
                            if _delta is not None and abs(_delta) > 0.40:
                                exit_reason = (
                                    f"Delta breach: short δ={_delta:.2f} (|δ|>0.40, "
                                    f"strike {spread['short_strike']} at risk)"
                                )
                    except Exception as _de:
                        logger.debug(f"[DeltaExit] {underlying}: delta check error — {_de}")

                if exit_reason is None:
                    continue

                lot = spread["lot_size"]
                # is_exit_order=True is required here, not just is_spread_leg=True --
                # risk_manager.validate_trade() only bypasses the kill switch/circuit
                # breaker for is_exit_order (layer 0); is_spread_leg alone still hits
                # that check (intentional for entry hedge legs, wrong for a genuine
                # exit). Without this, a tripped kill switch or daily-loss circuit
                # breaker would block the system from closing an existing credit
                # spread via its normal exit path -- exactly when it most needs to
                # (found 2026-08-06).
                #
                # Fixed 2026-08-20 (deep review): a rejected sibling leg used to
                # just `continue` (correctly not fabricating a close), but the
                # NEXT retry re-sent orders for BOTH legs again -- including the
                # one that already closed, which is now flat, so re-buying/
                # re-selling it opened a brand-new unintended position instead of
                # a no-op. _close_leg() remembers a leg that already closed
                # (either this cycle or a previous partial attempt, via
                # spread["_short_exit_fill"]/["_long_exit_fill"]) and never
                # resubmits an order for it.
                _leg_positions = await self._safe_get_positions()
                # _safe_get_positions() fails OPEN to [] on a broker fetch error
                # (see its own docstring/flag) -- an empty list there means
                # "unknown", not "confirmed flat". Only trust the "already
                # closed" shortcut below when the fetch actually succeeded;
                # otherwise every leg would look flat and get silently skipped
                # instead of retried, which is worse than the bug being fixed.
                _pos_known = getattr(self, "_broker_position_state_known", True)
                _pos_qty = {p.get("symbol", ""): p.get("quantity", 0) for p in _leg_positions}
                _bad = {"REJECTED", "REJECTED_BY_RISK", "CANCELLED", "FAILED"}

                async def _close_leg(contract: str, side: str, quote_price: float, fill_key: str, pending_key: str):
                    stored = spread.get(fill_key)
                    if stored is not None:
                        return stored, True
                    if _pos_known and _pos_qty.get(contract, 0) == 0:
                        # Already flat at the broker (e.g. closed by the GTT
                        # backstop or a manual admin close) -- nothing to submit.
                        return quote_price, True
                    # Fixed 2026-08-21 (deep review): a prior cycle's order for
                    # this leg may still be PENDING_VERIFICATION -- check its
                    # CURRENT resolved status instead of blindly resubmitting
                    # (see _resolve_pending_exit_order()'s docstring for why a
                    # naive resubmit here risks a duplicate closing order).
                    _pending_id = spread.get(pending_key)
                    if _pending_id is not None:
                        state, pend_order = await self._resolve_pending_exit_order(_pending_id)
                        if state == "still_pending":
                            return None, False
                        spread.pop(pending_key, None)
                        if state == "resolved_ok":
                            return self._real_fill(pend_order, quote_price), True
                        # resolved_bad or none -> fall through, submit fresh below
                    order = await self.order_manager.place_order(
                        contract, side, lot, quote_price, is_spread_leg=True, is_exit_order=True,
                    )
                    if order is not None and getattr(order, "order_status", "") == "PENDING_VERIFICATION":
                        spread[pending_key] = order.id
                        return None, False
                    if order is None or getattr(order, "order_status", "") in _bad:
                        return None, False
                    return self._real_fill(order, quote_price), True

                _short_fill, _short_ok = await _close_leg(spread["short_contract"], "BUY",  cur_short, "_short_exit_fill", "_short_exit_pending_id")
                _long_fill,  _long_ok  = await _close_leg(spread["long_contract"],  "SELL", cur_long,  "_long_exit_fill",  "_long_exit_pending_id")

                if not (_short_ok and _long_ok):
                    if _short_ok:
                        spread["_short_exit_fill"] = _short_fill
                        # Fixed 2026-09-15 (deep review): the exchange-side
                        # GTT backstop is placed on the SHORT leg only (see
                        # _place_gtt_backstop's docstring). If the short leg
                        # just closed here but the long leg's exit got
                        # rejected, the position stays tracked (correctly)
                        # for retry next cycle -- but the GTT on the now-flat
                        # short contract was left armed until the full-success
                        # branch below, reached only once BOTH legs close.
                        # If the sibling long leg's rejection persists for
                        # multiple cycles while the underlying keeps moving,
                        # the stale GTT can fire on its own at the exchange,
                        # opening a brand-new position this engine never
                        # tracks, journals, or monitors. Cancel it here, the
                        # moment the leg it guards goes flat, not only on
                        # full structure close.
                        await self._cancel_gtt(spread.get("gtt_id"), spread.get("short_contract", ""))
                        spread["gtt_id"] = None
                    if _long_ok:
                        spread["_long_exit_fill"] = _long_fill
                    # Fixed 2026-08-21 (deep review): always persist here, not
                    # only when a leg fill was stored -- a leg that just went
                    # PENDING_VERIFICATION mutates spread[pending_key] in
                    # place (see _close_leg) with neither _short_ok nor
                    # _long_ok true, so the old `if _short_ok or _long_ok`
                    # gate could skip persisting it; losing that id across a
                    # restart would make the next cycle blindly resubmit
                    # instead of checking the outstanding order first.
                    await self._persist_state()
                    logger.warning(
                        f"[CreditSpread] Exit orders for {underlying} partially rejected — "
                        f"keeping position in tracking to retry next cycle."
                    )
                    continue

                spread.pop("_short_exit_fill", None)
                spread.pop("_long_exit_fill", None)

                # Fixed 2026-08-13: net_pnl/exit_price used to be computed from
                # cur_short/cur_long -- the pre-trade QUOTE fed into place_order(),
                # not the real fill. Confirmed live 2026-08-13: a real TITAN
                # BULL_PUT_SPREAD closed with recorded pnl=Rs7,638.75 (quote-based)
                # vs the real fill-based pnl of Rs7,390.25 -- a Rs248.50
                # overstatement from slippage the record never reflected.
                # _short_fill/_long_fill above are already real fills (from
                # _close_leg -> _real_fill(), or a previous cycle's stored real
                # fill) -- not the quote.
                _slippage = abs(_short_fill - cur_short) + abs(_long_fill - cur_long)

                # Fixed 2026-11-05 (external review finding): see
                # _leg_round_trip_fees()'s docstring -- net_pnl was gross of
                # both legs' real entry+exit fees. Short leg is SELL-to-
                # open/BUY-to-close; long leg is the ordinary BUY-to-open/
                # SELL-to-close direction.
                _spread_fees = (
                    self._leg_round_trip_fees(lot, spread["short_premium"], _short_fill, is_short=True)
                    + self._leg_round_trip_fees(lot, spread["long_premium"], _long_fill, is_short=False)
                )
                net_pnl = (
                    (spread["short_premium"] - _short_fill)
                    - (spread["long_premium"]  - _long_fill)
                ) * lot - _spread_fees

                # Must match the max-loss figure add_deployed_capital() used at entry
                # (see _process_credit_spread) — not just the long leg's premium.
                # Fixed 2026-08-21 (second-opinion review): uses the real-fill
                # basis (short_premium/long_premium, the actual entry fills)
                # instead of the quote-based net_credit -- matches entry's
                # add_deployed_capital(), which now reserves against the same
                # real-fill figure. Keeping add/release symmetric on the SAME
                # basis is what matters here; using stale quote-based net_credit
                # for release while entry now reserves fill-based would leak or
                # over-release capital on every single trade.
                _spread_width = abs(spread["short_strike"] - spread["long_strike"])
                self.risk_manager.release_deployed_capital(
                    spread.get("strategy_name", "credit_spread_v1"),
                    (_spread_width - (spread["short_premium"] - spread["long_premium"])) * lot,
                )

                await self._log_trade_close(
                    journal_id=spread.get("journal_id"),
                    exit_price=round(_short_fill - _long_fill, 2),
                    pnl=net_pnl, exit_reason=exit_reason,
                    market_data=market_data,
                    total_slippage_pts=round(_slippage, 4) if _slippage > 0 else None,
                )
                if self._ltp_poller:
                    self._ltp_poller.unregister_option_contracts(
                        [spread["short_contract"], spread["long_contract"]]
                    )
                await self._notify(
                    f"CREDIT SPREAD CLOSED\n"
                    f"Underlying: {underlying}\nReason: {exit_reason}\n"
                    f"Short: sold Rs{spread['short_premium']:.2f}, closed Rs{_short_fill:.2f}\n"
                    f"Long:  paid Rs{spread['long_premium']:.2f}, sold Rs{_long_fill:.2f}\n"
                    f"Net PnL: Rs{net_pnl:,.2f}"
                )

                # D: increment SL frequency counter for adverse exits (circuit breaker)
                #
                # Fixed 2026-08-28 (code review): was string-matching
                # exit_reason for keywords ("breach", "SL:", etc.) -- missed
                # manage_position()'s own stop-loss exit, whose reason text
                # is f"{name} short RsX -> RsY (pnl%)" with none of those
                # substrings. Since the DTE-tiered profit check above almost
                # always resolves before manage_position() is ever reached,
                # that stop-loss branch is realistically the ONLY thing
                # manage_position() fires live -- so the exact exit type
                # this circuit breaker exists to catch (repeated stop-losses
                # on the same symbol) never tripped it. Same fix, same
                # reasoning, and the exact same real-P&L basis already
                # adopted a few lines below for profit_closes/adverse_closes
                # re-entry bucketing (see that comment) -- migrating this
                # check to match closes the one place that was missed.
                _is_adverse = net_pnl < 0
                if _is_adverse:
                    _r = getattr(self, "_redis", None)
                    if _r:
                        _sl_key   = f"sl_freq:{underlying}"
                        _sl_count = int(await _r.incr(_sl_key))
                        if _sl_count == 1:
                            await _r.expire(_sl_key, 5 * 86400)
                        logger.info(
                            f"[CircuitBreaker] {underlying}: adverse exit #{_sl_count} "
                            f"in 5-day window"
                        )

                # I: cancel GTT backstop now that position is closed normally
                await self._cancel_gtt(spread.get("gtt_id"), spread.get("short_contract", ""))

                # C: remove from near-expiry set
                self._close_on_first_cycle.discard(underlying)

                # Route to profit or adverse bucket for re-entry eligibility — by realized
                # P&L, not by scanning exit_reason text. A plain DTE-floor timeout ("DTE=6
                # < 7") matches no adverse keyword even when the position lost money, which
                # previously let losing trades qualify for the lenient same-day re-entry
                # floor meant for genuine wins.
                if net_pnl < 0:
                    adverse_closes.append(underlying)
                else:
                    profit_closes.append(underlying)
            except Exception as exc:
                # Fixed 2026-08-21 (deep review): this loop had no per-
                # underlying exception isolation, unlike every other
                # iteration loop in this file (entry loop, single-leg exit
                # loop) -- an unexpected exception while processing ONE
                # spread (a bad quote, an order-placement call raising
                # instead of returning) used to propagate out of the whole
                # loop, silently skipping the SL/target/breach check for
                # every OTHER open spread this cycle -- and since this is
                # called from three sites including the 10-second fast-exit
                # job, a deterministically-failing symbol could repeat this
                # every cycle indefinitely: total, silent loss of exit
                # monitoring across every open spread.
                logger.error(f"[CreditSpread] Exit check failed for {underlying} -- "
                             f"continuing with other spreads: {exc}")
                continue

        for sym in adverse_closes:
            _strat = self._active_spreads[sym].get("strategy_name", "credit_spread_v1")
            del self._active_spreads[sym]
            self._exited_today.add((_strat, sym))
        for sym in profit_closes:
            del self._active_spreads[sym]
            self._profit_closed_today.add(sym)   # allow same-day re-entry with lower DTE floor
            logger.info(f"[CreditSpread] {sym} → profit_closed_today (re-entry eligible at DTE≥14)")
        if adverse_closes or profit_closes:
            await self._persist_state()

    async def _process_iron_condor(
        self,
        strategy,
        symbol: str,
        market_data: Dict[str, Any],
        vix: Optional[float] = None,
        regime: Optional[str] = None,
    ) -> None:
        if symbol in self._active_condors:
            return
        if symbol in self._active_spreads:
            return  # don't stack condor on top of existing spread for same underlying
        # Cross-strategy contract-collision guard — see
        # _has_open_single_leg_position()'s docstring for the live incident this closes.
        if self._has_open_single_leg_position(symbol):
            logger.info(
                f"[IronCondor] {symbol} skipped — already has an open "
                "single-leg position on this underlying (cross-strategy "
                "contract-collision guard)."
            )
            return
        if (strategy.name, symbol) in self._exited_today:
            logger.debug(f"[IronCondor] {symbol} skipped — already exited today, no re-entry.")
            return
        if self._max_daily_orders > 0 and self._today_order_count >= self._max_daily_orders:
            return

        underlying_price = float(market_data.get("close", 0))
        if underlying_price <= 0:
            return

        from src.market_data.option_chain import atr_to_annualised_vol, find_delta_strike
        expiry   = get_near_month_expiry()
        now      = now_ist()
        dte      = (expiry - now.replace(tzinfo=None)).days
        min_dte  = getattr(strategy, "min_dte", 7)
        if dte < min_dte:
            logger.info(
                f"[IronCondor] {symbol} skipped — DTE={dte} < min_dte={min_dte}, too close to expiry"
            )
            return
        self._audit_gate(strategy.name, "dte_passed")

        # Same DTE floor logic as credit spreads:
        #   Fresh entries need DTE ≥ 21. Re-entries after same-day profit close need DTE ≥ 14.
        #   If the near-month contract is short on runway for a fresh entry, roll straight to
        #   next month rather than going dark until the 7-day exit rollover kicks in.
        _ENTRY_MIN_DTE   = 21
        _REENTRY_MIN_DTE = 14
        if symbol in self._profit_closed_today:
            if dte < _REENTRY_MIN_DTE:
                logger.info(
                    f"[IronCondor] {symbol} skipped re-entry — DTE={dte} < {_REENTRY_MIN_DTE} "
                    "re-entry floor (profit closed today)."
                )
                return
            logger.info(
                f"[IronCondor] {symbol} re-entering after same-day profit close (DTE={dte})"
            )
        elif dte < _ENTRY_MIN_DTE:
            expiry = get_entry_expiry(_ENTRY_MIN_DTE)
            dte    = (expiry - now.replace(tzinfo=None)).days
            logger.info(
                f"[IronCondor] {symbol} near-month DTE < {_ENTRY_MIN_DTE} — "
                f"rolling fresh entry to next month's expiry (DTE={dte})"
            )

        # No new entries after 14:30 IST — at least one exit-check cycle before
        # the 15:20 EOD window, and avoids rushed afternoon entries.
        #
        # Fixed 2026-08-27 (live monitoring gap): same fix as
        # _process_credit_spread's identical cutoff -- was DEBUG, invisible
        # at LOG_LEVEL=INFO, made correct/intended behavior indistinguishable
        # from a genuine bug during live monitoring.
        _ENTRY_CUTOFF_HOUR, _ENTRY_CUTOFF_MIN = 14, 30
        if (now.replace(tzinfo=None).hour, now.replace(tzinfo=None).minute) >= (_ENTRY_CUTOFF_HOUR, _ENTRY_CUTOFF_MIN):
            logger.info(f"[IronCondor] {symbol} skipped — past entry cutoff 14:30 IST.")
            return

        # D: SL frequency circuit breaker
        _redis_cb_ic = getattr(self, "_redis", None)
        if _redis_cb_ic:
            _sl_freq_ic = await _redis_cb_ic.get(f"sl_freq:{symbol}")
            if _sl_freq_ic and int(_sl_freq_ic) >= 2:
                logger.info(
                    f"[IronCondor] {symbol} blocked — {_sl_freq_ic} adverse SL exit(s) "
                    "in last 5 days (circuit breaker). Will unblock automatically."
                )
                return

        # H: Sector concentration check
        _sym_sector_ic = FNO_SECTORS.get(symbol)
        if _sym_sector_ic:
            _sector_count_ic = sum(
                1 for s in list(self._active_spreads) + list(self._active_condors)
                if FNO_SECTORS.get(s) == _sym_sector_ic
            )
            if _sector_count_ic >= MAX_SECTOR_POSITIONS:
                logger.info(
                    f"[IronCondor] {symbol} ({_sym_sector_ic}) skipped — "
                    f"{_sector_count_ic}/{MAX_SECTOR_POSITIONS} positions already open in sector."
                )
                return

        lot_size   = await self._get_lot_size(symbol)
        if not lot_size:
            logger.warning(
                f"[IronCondor] {symbol} skipped — no verified real lot size available "
                "(fail-closed, not falling back to the static table for a live trading decision)."
            )
            return
        self._audit_gate(strategy.name, "lot_size_passed")
        # 2 lots for credit_spread_v1/iron_condor_v1 (2026-08-28) -- see
        # STRATEGY_LOT_MULTIPLIER's docstring. Every downstream quantity
        # (order size, margin check, capital_at_risk, journal, GTT
        # backstop) derives from lot_size below, so this one multiplication
        # is sufficient.
        lot_size  *= STRATEGY_LOT_MULTIPLIER.get(strategy.name, 1)
        atr        = float(market_data.get("atr14", underlying_price * 0.01))
        interval   = await self._get_strike_interval(symbol, expiry)
        _atr_sigma = atr_to_annualised_vol(atr * _5MIN_ATR_SCALE, underlying_price)
        sigma      = await self._get_live_sigma(symbol, underlying_price, dte, interval, expiry, _atr_sigma)
        # Fixed 2026-08-21 (deep review): moved after _get_live_sigma() so
        # the real market IV (not the ATR-derived historical-vol proxy) can
        # feed the IV-rank history/gate -- see _get_iv_rank()'s docstring.
        iv_rank    = await self._get_iv_rank(symbol, underlying_price, atr, dte, live_sigma=sigma)

        # VIX + IV Rank gates — only sell premium when it is worth selling
        from src.market_data.option_chain import vix_allows_selling, iv_rank_allows_selling
        if not vix_allows_selling(vix):
            # Fixed 2026-08-28 (code review): same fail-closed fix as the
            # credit_spread call site -- vix=None is now reachable here too.
            if vix is None:
                logger.info(f"[IronCondor] {symbol} skipped — VIX unavailable (fail-closed, can't confirm premium is worth selling).")
                self._last_gate_rejection = {
                    "gate": "vix_passed", "value": None, "threshold": 12.0, "reason": "VIX_UNAVAILABLE",
                }
            else:
                logger.info(
                    f"[IronCondor] {symbol} skipped — VIX={vix:.1f} too low "
                    f"(need ≥12.0 for rich premium). Not worth selling condors."
                )
                self._last_gate_rejection = {
                    "gate": "vix_passed", "value": round(vix, 2), "threshold": 12.0, "reason": "VIX_TOO_LOW",
                }
            return
        self._audit_gate(strategy.name, "vix_passed")

        # EXPERIMENT (2026-10-29, data-driven): new ceiling, on top of (not
        # a replacement for) the vix_allows_selling() floor just above --
        # see _ELEVATED_VIX_ENTRY_CEILING's class-level docstring for the
        # full evidence. vix is guaranteed non-None here (the floor check
        # above already returned on None), so no fail-open/closed choice
        # needed.
        if vix >= self._ELEVATED_VIX_ENTRY_CEILING:
            logger.info(
                f"[IronCondor] {symbol} skipped — VIX={vix:.1f} >= "
                f"{self._ELEVATED_VIX_ENTRY_CEILING:.1f} (data-driven: elevated-VIX "
                "entries accounted for nearly all of this strategy's recent "
                "regime-shift losses)."
            )
            self._last_gate_rejection = {
                "gate": "vix_passed", "value": round(vix, 2),
                "threshold": self._ELEVATED_VIX_ENTRY_CEILING, "reason": "VIX_TOO_HIGH",
            }
            # 2026-11-06: outcome-tracking fields -- see ema_crossover_v1's VIX-ceiling site for the rationale.
            self._last_signal_metrics["signal"] = "CONDOR"
            self._last_signal_metrics["close"] = underlying_price
            return

        if not iv_rank_allows_selling(iv_rank):
            if iv_rank is None:
                logger.info(f"[IronCondor] {symbol} skipped — IV Rank unavailable (fail-closed, can't confirm premium is worth selling).")
                self._last_gate_rejection = {
                    "gate": "iv_rank_passed", "value": None, "threshold": 0.30, "reason": "IV_RANK_UNAVAILABLE",
                }
            else:
                logger.info(
                    f"[IronCondor] {symbol} skipped — IV Rank={iv_rank:.2f} too low "
                    f"(need ≥0.30). Premium too cheap."
                )
                self._last_gate_rejection = {
                    "gate": "iv_rank_passed", "value": round(iv_rank, 2), "threshold": 0.30, "reason": "IV_RANK_TOO_LOW",
                }
            return
        self._audit_gate(strategy.name, "iv_rank_passed")

        # EXPERIMENT (2026-11-18, data-driven, explicit user instruction):
        # iron_condor_v1 is a market-NEUTRAL structure, but RANGE_BOUND
        # classification (ATR%/EMA-spread% only) doesn't rule out the
        # broader market already having a directional lean -- 44% of this
        # strategy's 27 lifetime closed trades (12) exited via "Regime
        # shift: TRENDING post-entry", and PUT-wing failures lost 6.4x more
        # per trade than CALL-wing failures (avg -Rs12,402 vs -Rs1,925).
        # Strike selection itself is confirmed symmetric (same delta
        # targets/crowded-strike handling for both wings, see below) --
        # this isn't a code asymmetry, it's condors being sold into a market
        # that was already leaning bearish. market_direction is already
        # computed and Redis-cached every cycle by MarketRegimeDetector (the
        # same cheap read _maybe_record_paused_signal_outcome() already
        # uses) -- reusing it, not adding a new indicator. Fails closed on
        # missing data, matching this file's established convention for
        # every other explicitly-chosen entry-blocking filter (lot size,
        # contract resolution, margin, VIX/IV rank above).
        _regime_detector_ic = getattr(self, "regime_detector", None)
        _market_direction_ic = None
        if _regime_detector_ic:
            try:
                _market_direction_ic = await _regime_detector_ic.get_cached_market_direction()
            except Exception:
                pass
        if _market_direction_ic is None:
            logger.info(
                f"[IronCondor] {symbol} skipped — market_direction unavailable "
                "(fail-closed, can't confirm the market is genuinely neutral)."
            )
            self._last_gate_rejection = {
                "gate": "market_direction_passed", "value": None,
                "threshold": "not BEARISH", "reason": "MARKET_DIRECTION_UNAVAILABLE",
            }
            return
        if _market_direction_ic == "BEARISH":
            logger.info(
                f"[IronCondor] {symbol} skipped — market_direction=BEARISH "
                "(data-driven: condors sold into an already-bearish-leaning "
                "market account for most of this strategy's regime-shift losses)."
            )
            self._last_gate_rejection = {
                "gate": "market_direction_passed", "value": _market_direction_ic,
                "threshold": "not BEARISH", "reason": "MARKET_DIRECTION_BEARISH",
            }
            return
        self._audit_gate(strategy.name, "market_direction_passed")

        # OI/PCR neutrality check — iron condors need a non-directional market.
        # Fixed 2026-08-07: consolidated redundant neutrality-confirmation gates
        # -- PCR neutral and market breadth neutral were 2 independent checks
        # both re-asking "is the broader market non-directional", on top of the
        # strategy's own low_vol_threshold+flat_EMA signal and the ADX<20 gate.
        # Kept PCR (stock-specific options positioning for THIS underlying) as
        # the sole blocking confirmation -- more directly relevant to whether
        # this specific stock stays inside its wings than a market-wide average.
        # Market breadth is now logged only, below. See the matching
        # credit_spread_v1 gate-consolidation note for the fuller rationale and
        # live evidence (zero iron_condor_v1 trades in 3+ weeks).
        from src.market_data.nse_oi import get_oi_data, is_strike_crowded
        redis = getattr(self, "_redis", None)
        oi_data = await get_oi_data(symbol, redis, kite=self._kite) if redis else None
        pcr = market_data.get("pcr") or (oi_data.get("pcr") if oi_data else None)
        # EXPERIMENT (2026-10-08, explicit user instruction): band widened
        # 0.7-1.4 -> 0.3-3.0 to stop blocking entries on PCR. Restore after review.
        if pcr is not None and (pcr < 0.3 or pcr > 3.0):
            logger.info(
                f"[IronCondor] {symbol} skipped — PCR={pcr:.2f} is extreme "
                f"(need 0.3–3.0 for neutral condor). Market too directional."
            )
            self._last_gate_rejection = {
                "gate": "direction_passed", "value": round(pcr, 2), "threshold": "0.3-3.0", "reason": "PCR_TOO_DIRECTIONAL",
            }
            return
        self._audit_gate(strategy.name, "direction_passed")

        # Market breadth — logged for visibility, not gated (see PCR comment above).
        _breadth_ic = None
        _redis_ic2  = getattr(self, "_redis", None)
        if _redis_ic2:
            try:
                _b_raw_ic = await _redis_ic2.get("market:breadth")
                if _b_raw_ic:
                    _breadth_ic = json.loads(_b_raw_ic).get("breadth")
            except Exception:
                pass
        if _breadth_ic is not None and (_breadth_ic < 0.35 or _breadth_ic > 0.65):
            logger.debug(
                f"[IronCondor] {symbol} market breadth {_breadth_ic:.1%} outside neutral "
                "zone 35-65% (logged only, no longer blocking)"
            )

        # ADX filter — iron condors require low trend strength (ADX < 20).
        # ADX ≥ 20 indicates a developing trend that could breach either wing.
        # Fixed 2026-08-06: `if _adx_ic > 0` treated "can't confirm ADX yet"
        # as "assume the market is calm enough" -- block instead, consistent
        # with every other unconfirmed-data case.
        _adx_ic = float(market_data.get("adx14", 0))
        _adx_ic_valid = bool(market_data.get("adx_valid", False))
        if not _adx_ic_valid:
            logger.info(
                f"[IronCondor] {symbol} skipped — ADX not yet computable "
                "(insufficient history; cannot confirm market is range-bound)"
            )
            self._last_gate_rejection = {
                "gate": "adx_passed", "value": None, "threshold": 20, "reason": "ADX_UNAVAILABLE",
            }
            return
        # EXPERIMENT (2026-10-08, explicit user instruction): ceiling raised
        # 20 -> 40 -> 70 to stop blocking entries on ADX (matching
        # credit_spread_v1's same further loosening). Restore 20 after review.
        if _adx_ic >= 70:
            logger.info(
                f"[IronCondor] {symbol} skipped — ADX={_adx_ic:.1f} >= 70 "
                "(market trending; range-bound thesis invalid)"
            )
            self._last_gate_rejection = {
                "gate": "adx_passed", "value": round(_adx_ic, 2), "threshold": 70, "reason": "ADX_TOO_HIGH_TRENDING",
            }
            return
        self._audit_gate(strategy.name, "adx_passed")

        # Event/earnings calendar filter — block entries within 5 trading days.
        from src.market_data.event_calendar import has_event_within_days as _has_event_ic
        # EXPERIMENT (2026-10-08, explicit user instruction): see matching
        # comment in _process_credit_spread() above -- shrunk further to 0.
        # Restore 5 after review.
        if await _has_event_ic(symbol, getattr(self, "_redis", None), days=0):
            logger.info(
                f"[IronCondor] {symbol} skipped — earnings or NSE event within 5 days"
            )
            self._last_gate_rejection = {
                "gate": "event_calendar_passed", "value": True, "threshold": False, "reason": "EVENT_WITHIN_5_DAYS",
            }
            return
        self._audit_gate(strategy.name, "event_calendar_passed")

        # Delta-based: short ~0.20, hedge ~0.10 on each wing
        put_short_strike  = find_delta_strike(underlying_price, -0.20, "PE", dte, sigma, interval)
        put_long_strike   = find_delta_strike(underlying_price, -0.10, "PE", dte, sigma, interval)
        call_short_strike = find_delta_strike(underlying_price,  0.20, "CE", dte, sigma, interval)
        call_long_strike  = find_delta_strike(underlying_price,  0.10, "CE", dte, sigma, interval)

        if put_long_strike  >= put_short_strike:
            put_long_strike  = put_short_strike  - 2 * interval
        if call_long_strike <= call_short_strike:
            call_long_strike = call_short_strike + 2 * interval

        # Crowded-strike avoidance for both short legs. Fixed 2026-08-21
        # (external review, same fix as credit_spread_v1's "issue #1"):
        # search for a non-crowded strike that ALSO keeps the real delta
        # close to the original 20-delta target, instead of blindly moving
        # 1 interval and letting delta drift unchecked.
        if is_strike_crowded(put_short_strike, oi_data, "PE"):
            _new_put_short = self._find_non_crowded_strike_within_delta_tolerance(
                oi_data, "PE", put_short_strike, interval, -0.20,
                underlying_price, dte, sigma,
            )
            if _new_put_short is None:
                logger.info(
                    f"[IronCondor] {symbol} skipped — put short strike {put_short_strike} is "
                    f"crowded OI and no non-crowded alternative within delta tolerance was found."
                )
                return
            logger.info(
                f"[IronCondor] {symbol} put short strike {put_short_strike} is crowded OI — "
                f"moved to {_new_put_short} (delta-verified)"
            )
            put_short_strike = _new_put_short
            if put_long_strike >= put_short_strike:
                put_long_strike = put_short_strike - 2 * interval
        if is_strike_crowded(call_short_strike, oi_data, "CE"):
            _new_call_short = self._find_non_crowded_strike_within_delta_tolerance(
                oi_data, "CE", call_short_strike, interval, 0.20,
                underlying_price, dte, sigma,
            )
            if _new_call_short is None:
                logger.info(
                    f"[IronCondor] {symbol} skipped — call short strike {call_short_strike} is "
                    f"crowded OI and no non-crowded alternative within delta tolerance was found."
                )
                return
            logger.info(
                f"[IronCondor] {symbol} call short strike {call_short_strike} is crowded OI — "
                f"moved to {_new_call_short} (delta-verified)"
            )
            call_short_strike = _new_call_short
            if call_long_strike <= call_short_strike:
                call_long_strike = call_short_strike + 2 * interval

        if underlying_price <= put_short_strike or underlying_price >= call_short_strike:
            logger.info(
                f"[IronCondor] {symbol} skipped — price Rs{underlying_price:.2f} is outside "
                f"short strikes [{put_short_strike}–{call_short_strike}], would breach immediately."
            )
            return

        # Resolve against the real, listed Zerodha contract for each leg (see
        # _resolve_contract's docstring). Fail-closed (2026-08-14): None means
        # the cache couldn't verify this leg -- skip the whole structure rather
        # than trade a computed guess for any one leg.
        _leg_specs = [
            ("put_short", put_short_strike, "PE"), ("put_long", put_long_strike, "PE"),
            ("call_short", call_short_strike, "CE"), ("call_long", call_long_strike, "CE"),
        ]
        _resolved_legs = {}
        for _leg_name, _leg_strike, _leg_opt in _leg_specs:
            _r = await self._resolve_contract(symbol, expiry, _leg_strike, _leg_opt)
            if _r is None:
                logger.warning(f"[IronCondor] {symbol} skipped — no verified real contract for {_leg_name} strike {_leg_strike}.")
                return
            _resolved_legs[_leg_name] = _r
        put_short_strike,  psc = _resolved_legs["put_short"]
        put_long_strike,   plc = _resolved_legs["put_long"]
        call_short_strike, csc = _resolved_legs["call_short"]
        call_long_strike,  clc = _resolved_legs["call_long"]

        # Fixed 2026-08-21 (external review): re-verify BOTH short legs'
        # FINAL, actually-resolved deltas against their original targets --
        # _resolve_contract() can itself silently snap to a different real,
        # listed strike than what was delta-targeted/verified (see
        # _resolved_strike_delta_ok()'s docstring). Fail closed for the
        # whole structure, matching this function's convention elsewhere.
        if not self._resolved_strike_delta_ok(put_short_strike, "PE", -0.20, underlying_price, dte, sigma):
            logger.warning(
                f"[IronCondor] {symbol} skipped — resolved put short strike {put_short_strike} "
                "drifted outside delta tolerance of target -0.20 after contract-cache resolution."
            )
            return
        if not self._resolved_strike_delta_ok(call_short_strike, "CE", 0.20, underlying_price, dte, sigma):
            logger.warning(
                f"[IronCondor] {symbol} skipped — resolved call short strike {call_short_strike} "
                "drifted outside delta tolerance of target 0.20 after contract-cache resolution."
            )
            return
        self._audit_gate(strategy.name, "contract_resolved")

        # Fetch real Kite LTPs for all 4 legs — same as credit spread entry.
        # ATR estimates are CE/PE-blind (put_short_p == call_short_p always), which
        # causes immediate SL fires when the exit check sees real market prices.
        from src.market_data.option_chain import get_entry_prices_for_spread
        _kite  = getattr(self, "_kite",  None)
        _redis = getattr(self, "_redis", None)
        # Fixed 2026-09-04 (live incident): these were hardcoded to
        # short_otm_intervals=1/long_otm_intervals=3, matching this
        # strategy's config-declared short_offset=1/hedge_width=2 -- but
        # actual strike selection above is 100% delta-targeted
        # (find_delta_strike(), short_offset/hedge_offset are unused dead
        # parameters), so the real OTM distance can differ from these
        # hardcoded assumptions depending on volatility/strike grid. Computed
        # from the real, resolved strikes now in scope instead, matching the
        # fix just applied to credit_spread_v1's identical call site.
        _put_short_otm  = round(abs(put_short_strike  - underlying_price) / interval) if interval else 1
        _put_long_otm   = round(abs(put_long_strike   - underlying_price) / interval) if interval else 3
        _call_short_otm = round(abs(call_short_strike - underlying_price) / interval) if interval else 1
        _call_long_otm  = round(abs(call_long_strike  - underlying_price) / interval) if interval else 3
        _put_prices = await get_entry_prices_for_spread(
            symbol, psc, plc, _kite, _redis, atr, dte,
            short_otm_intervals=_put_short_otm, long_otm_intervals=_put_long_otm,
        )
        _call_prices = await get_entry_prices_for_spread(
            symbol, csc, clc, _kite, _redis, atr, dte,
            short_otm_intervals=_call_short_otm, long_otm_intervals=_call_long_otm,
        )
        if _put_prices is None or _call_prices is None:
            logger.warning(
                f"[IronCondor] {symbol} skipped — put or call wing quotes inverted or "
                "unreliable (fail-closed, not placing a LIMIT order on a guessed price)."
            )
            return
        put_short_p, put_long_p = _put_prices
        call_short_p, call_long_p = _call_prices

        # EXPERIMENT (2026-12-14, live incident) -- see _process_signal()'s
        # matching comment and _MIN_ENTRY_OPTION_PREMIUM's docstring for the
        # full data. Checked on BOTH short legs independently -- either one
        # being too cheap/illiquid is the same "tiny absolute price move
        # becomes a destabilizing percentage swing" pattern the data showed
        # (confirmed live: POWERGRID's put short leg at Rs1.01 was this
        # strategy's single worst loss ever, -Rs40,554).
        if put_short_p < self._MIN_ENTRY_OPTION_PREMIUM or call_short_p < self._MIN_ENTRY_OPTION_PREMIUM:
            _cheap_leg, _cheap_p = (
                ("put", put_short_p) if put_short_p < call_short_p else ("call", call_short_p)
            )
            logger.info(
                f"[IronCondor] {symbol} skipped — {_cheap_leg} short leg premium "
                f"Rs{_cheap_p:.2f} < Rs{self._MIN_ENTRY_OPTION_PREMIUM:.2f} floor "
                "(too cheap/illiquid)."
            )
            self._last_gate_rejection = {
                "gate": "option_quality_passed", "value": round(_cheap_p, 2),
                "threshold": self._MIN_ENTRY_OPTION_PREMIUM, "reason": "OPTION_PREMIUM_TOO_LOW",
            }
            return

        if not await self._check_multi_leg_liquidity(strategy, "IronCondor", [psc, plc, csc, clc]):
            return
        self._audit_gate(strategy.name, "option_quality_passed")

        net_credit   = round((put_short_p - put_long_p) + (call_short_p - call_long_p), 2)
        total_credit = net_credit * lot_size

        # Fee viability check — 4 entry + 4 exit orders × ₹20 brokerage = ₹160 minimum fees.
        # Require at least ₹600 net credit so fees (₹160–250 round trip) don't eat the trade.
        MIN_CONDOR_NET_CREDIT = 600.0
        if total_credit < MIN_CONDOR_NET_CREDIT:
            logger.info(
                f"[IronCondor] {symbol} skipped — net credit ₹{total_credit:.0f} "
                f"too low (min ₹{MIN_CONDOR_NET_CREDIT:.0f} after fees). "
                f"PS@{put_short_p} PL@{put_long_p} CS@{call_short_p} CL@{call_long_p} x {lot_size} lots."
            )
            self._last_gate_rejection = {
                "gate": "min_credit", "value": round(total_credit, 2),
                "threshold": MIN_CONDOR_NET_CREDIT, "reason": "NET_CREDIT_BELOW_FEE_FLOOR",
            }
            return

        # Risk/reward check: each wing's net credit must be ≥ MIN_WING_CREDIT_PCT
        # of that wing's width. A 50-point wing collecting only 4 points per
        # share gives 1:11.5 risk/reward at the original 20% floor — not viable.
        #
        # EXPERIMENT (2026-10-09, explicit user instruction: "loosen it a
        # little bit"): see matching comment in _process_credit_spread()
        # above -- same deliberately modest 0.20 -> 0.10 cut.
        # EXPERIMENT (2026-10-16, explicit user instruction: "we want trades
        # in iron_condor... what more can we do?"): nudged 0.10 -> 0.07,
        # iron_condor_v1 only (credit_spread_v1's matching
        # MIN_CREDIT_PCT_OF_WING left at 0.10 -- it's already profitable,
        # 31.9 rolling PF, no case for loosening its own risk/reward floor).
        # ONGC/TITAN/DRREDDY were repeatedly missing the 0.10 floor by small
        # amounts (e.g. Rs0.21-0.30 vs Rs0.50 needed on ONGC; Rs14.52-14.95
        # vs Rs15.00 on TITAN) as the market ticked, cycle after cycle.
        # Restore 0.20 after reviewing case-by-case losses.
        put_wing_width  = abs(put_short_strike  - put_long_strike)
        call_wing_width = abs(call_short_strike - call_long_strike)
        put_wing_credit  = put_short_p  - put_long_p
        call_wing_credit = call_short_p - call_long_p
        MIN_WING_CREDIT_PCT = 0.07
        if put_wing_credit < put_wing_width * MIN_WING_CREDIT_PCT:
            logger.info(
                f"[IronCondor] {symbol} skipped — put wing credit ₹{put_wing_credit:.2f} < "
                f"{MIN_WING_CREDIT_PCT:.0%} of wing ({put_wing_width} pts × "
                f"{MIN_WING_CREDIT_PCT:.0%} = ₹{put_wing_width * MIN_WING_CREDIT_PCT:.2f})."
            )
            self._last_gate_rejection = {
                "gate": "min_credit", "value": round(put_wing_credit, 2),
                "threshold": round(put_wing_width * MIN_WING_CREDIT_PCT, 2), "reason": "PUT_WING_RISK_REWARD_TOO_POOR",
            }
            return
        if call_wing_credit < call_wing_width * MIN_WING_CREDIT_PCT:
            logger.info(
                f"[IronCondor] {symbol} skipped — call wing credit ₹{call_wing_credit:.2f} < "
                f"{MIN_WING_CREDIT_PCT:.0%} of wing ({call_wing_width} pts × "
                f"{MIN_WING_CREDIT_PCT:.0%} = ₹{call_wing_width * MIN_WING_CREDIT_PCT:.2f})."
            )
            self._last_gate_rejection = {
                "gate": "min_credit", "value": round(call_wing_credit, 2),
                "threshold": round(call_wing_width * MIN_WING_CREDIT_PCT, 2), "reason": "CALL_WING_RISK_REWARD_TOO_POOR",
            }
            return

        # Margin check — condor requires margin for the wider of the two wings
        wing_spread     = max(abs(put_short_strike - put_long_strike), abs(call_short_strike - call_long_strike))
        required_margin = wing_spread * lot_size
        if not await self._check_available_margin(required_margin):
            logger.warning(
                f"[IronCondor] {symbol} skipped — insufficient margin "
                f"(need ~Rs{required_margin:,.0f})"
            )
            self._last_gate_rejection = {
                "gate": "margin_passed", "value": None, "threshold": round(required_margin, 2),
                "reason": "INSUFFICIENT_MARGIN",
            }
            return
        self._audit_gate(strategy.name, "margin_passed")

        # Max-loss figure for the per-strategy capital budget check (risk layer 5)
        # — passed explicitly on the first (SELL) leg only, same rationale as
        # _process_credit_spread's capital_at_risk.
        _capital_at_risk = (wing_spread - net_credit) * lot_size

        legs = [
            (psc, "SELL", put_short_p,  False),
            (plc, "BUY",  put_long_p,   True),
            (csc, "SELL", call_short_p, True),
            (clc, "BUY",  call_long_p,  True),
        ]
        placed = []
        for contract, side, price, is_leg in legs:
            kwargs: Dict[str, Any] = dict(is_spread_leg=is_leg, strategy_name=strategy.name)
            if not is_leg:
                kwargs["iv_rank"] = iv_rank
                kwargs["vix"]     = vix
                kwargs["capital_at_risk"] = _capital_at_risk
            order = await self.order_manager.place_order(contract, side, lot_size, price, **kwargs)
            if not order or order.order_status != "OPEN":
                logger.error(f"[IronCondor] Leg failed: {side} {contract}. Unwinding {len(placed)} leg(s).")
                if order and order.order_status == "REJECTED_BY_RISK":
                    self._exited_today.add((strategy.name, symbol))  # risk manager blocked it — stop retrying today
                from src.market_data.option_chain import get_option_quote as _gq
                _bad_uw = {"REJECTED", "REJECTED_BY_RISK", "CANCELLED", "FAILED"}
                # Fixed 2026-08-28 (code review): PENDING_VERIFICATION was
                # missing here -- order_manager.place_order() returns it
                # specifically when a client-side timeout meant the fill
                # outcome could NOT be verified against the broker (see
                # place_order()'s own docstring), a genuinely unknown state,
                # not a confirmed success. It fell through this check as
                # neither None nor in _bad_uw, so an unconfirmed unwind was
                # silently counted as closed -- the one status this check
                # exists to catch. Deliberately NOT touching plain "OPEN"
                # here: that's the same accepted-and-trusted status this
                # codebase treats as success at every other order-placement
                # site (the entry path above, _check_condor_exits's
                # _close_leg), not something to second-guess in just this
                # one spot.
                _uncertain_uw = {"PENDING_VERIFICATION"}
                _failed_unwinds = []
                for (c, s, p, _l, _o) in placed:
                    rev = "BUY" if s == "SELL" else "SELL"
                    _unwind_p = await _gq(c, getattr(self, "_kite", None), getattr(self, "_redis", None)) or p
                    _uw = await self.order_manager.place_order(
                        c, rev, lot_size, _unwind_p, is_spread_leg=True, is_exit_order=True,
                    )
                    _uw_status = getattr(_uw, "order_status", "")
                    if _uw is None or _uw_status in _bad_uw:
                        _failed_unwinds.append(f"{rev} {c}")
                    elif _uw_status in _uncertain_uw:
                        _failed_unwinds.append(f"{rev} {c} [UNCONFIRMED — verify manually, do not assume closed]")
                if _failed_unwinds:
                    logger.critical(
                        f"[IronCondor] UNWIND FAILED for {symbol} legs: {_failed_unwinds} — "
                        f"naked position(s) may remain open. MANUAL INTERVENTION REQUIRED."
                    )
                    await self._notify(
                        f"CRITICAL: IronCondor unwind FAILED\n"
                        f"Symbol: {symbol}\nFailed legs: {', '.join(_failed_unwinds)}\n"
                        f"Action required: manually close the listed contracts"
                    )
                return
            placed.append((contract, side, price, is_leg, order))
        self._audit_gate(strategy.name, "trade_placed")

        self._today_order_count += 4

        # Fixed 2026-08-13: entry-side counterpart of the exit-side fill-price
        # fix earlier today (see _check_condor_exits) and of the matching
        # credit-spread entry fix above -- psc/plc/csc/clc prices are
        # pre-trade QUOTES, not the real fill_price the orders above already
        # carry. net_credit stays quote-based for _capital_at_risk symmetry
        # (see _process_credit_spread's note).
        _fills = {c: self._real_fill(o, p) for c, _s, p, _l, o in placed}
        put_short_fill,  put_long_fill  = _fills[psc], _fills[plc]
        call_short_fill, call_long_fill = _fills[csc], _fills[clc]

        # Added 2026-08-21 (external review) -- same rationale as the
        # matching credit-spread addition above.
        _credit_to_max_loss = (
            round(net_credit / (wing_spread - net_credit) * 100, 2)
            if (wing_spread - net_credit) > 0 else None
        )
        _daily_atr = self.rs_ranker.get_daily_atr_pct(symbol) if getattr(self, "rs_ranker", None) else None

        # Added 2026-08-21 (second-opinion review, P1 #8): actual entry
        # Greeks/IV/wing width for BOTH wings independently -- iron_condor_v1
        # trades both sides, unlike credit_spread_v1. Computed from the
        # FINAL resolved strikes and real fills.
        #
        # Fixed 2026-08-28 (metrics-calculation audit): same missing-
        # try/except fix as _process_credit_spread's matching block above --
        # see its comment for the full reasoning. Fails open to None/
        # unpopulated Greeks rather than risking all 4 already-filled legs
        # going unjournaled.
        _put_short_delta_val = _put_long_delta_val = None
        _call_short_delta_val = _call_long_delta_val = None
        _put_iv_val = _call_iv_val = None
        try:
            from src.market_data.option_chain import bs_delta, implied_vol as _implied_vol_fn
            _T_entry = max(dte, 1) / 365.0
            _put_short_delta_val  = bs_delta(underlying_price, put_short_strike,  _T_entry, sigma, "PE")
            _put_long_delta_val   = bs_delta(underlying_price, put_long_strike,   _T_entry, sigma, "PE")
            _call_short_delta_val = bs_delta(underlying_price, call_short_strike, _T_entry, sigma, "CE")
            _call_long_delta_val  = bs_delta(underlying_price, call_long_strike,  _T_entry, sigma, "CE")
            _put_iv_val  = _implied_vol_fn(put_short_fill,  underlying_price, put_short_strike,  _T_entry, "PE")
            _call_iv_val = _implied_vol_fn(call_short_fill, underlying_price, call_short_strike, _T_entry, "CE")
        except Exception as _greeks_exc_c:
            logger.warning(
                f"[IronCondor] {symbol}: entry Greeks/IV computation failed "
                f"(position already filled, journaling continues without them) — {_greeks_exc_c}"
            )

        journal_id  = await self._log_trade_open(
            strategy=strategy.name, underlying=symbol,
            structure_type="IRON_CONDOR", contracts=[psc, plc, csc, clc],
            entry_price=round(put_short_fill + call_short_fill - put_long_fill - call_long_fill, 2),
            quantity=lot_size,
            market_data=market_data, iv_rank=iv_rank, vix=vix, regime=regime,
            daily_atr_pct=_daily_atr, credit_to_max_loss_pct=_credit_to_max_loss,
            put_short_delta=_put_short_delta_val, call_short_delta=_call_short_delta_val,
            put_long_delta=_put_long_delta_val, call_long_delta=_call_long_delta_val,
            put_iv=_put_iv_val, call_iv=_call_iv_val,
            put_wing_width=put_wing_width, call_wing_width=call_wing_width,
        )
        # Track deployed capital by actual max loss, not just the long/hedge legs'
        # premium — same fix and rationale as _process_credit_spread. Max loss for
        # an iron condor is bounded by whichever wing is wider (price can't be
        # simultaneously above the call strikes and below the put strikes, so only
        # one wing is ever actually breached), minus total net credit collected.
        #
        # Fixed 2026-08-21 (second-opinion review): same fix as
        # _process_credit_spread -- _capital_at_risk (used for the
        # PRE-TRADE risk gate above) is necessarily quote-based, but this
        # reservation happens AFTER all 4 fills are known, so recompute
        # from the real fills. _check_condor_exits' matching
        # release_deployed_capital call uses the same real-fill basis so
        # add/release stay symmetric.
        _fill_net_credit = (put_short_fill - put_long_fill) + (call_short_fill - call_long_fill)
        _capital_at_risk_actual = (wing_spread - _fill_net_credit) * lot_size
        self.risk_manager.add_deployed_capital(strategy.name, _capital_at_risk_actual)

        # I: GTT backstops on both short legs (live mode only) -- real fills,
        # not quotes.
        #
        # Fixed 2026-08-21 (external review): moved BEFORE publishing to
        # _active_condors -- same race and fix as _process_credit_spread's
        # matching change. Publishing first (gtt_id=None, filled in
        # afterward) left a window where a concurrent _check_condor_exits
        # cycle could see the newly-registered condor and run a normal exit
        # with _cancel_gtt(gtt_id=None, ...) -- a no-op -- orphaning the
        # real GTT placed moments later at Zerodha for a position the
        # engine no longer tracks.
        _put_gtt  = await self._place_gtt_backstop(psc, lot_size, put_short_fill)
        _call_gtt = await self._place_gtt_backstop(csc, lot_size, call_short_fill)

        # Fixed 2026-08-20 (deep review): same entry/exit dict-mutation race
        # fixed in _process_credit_spread -- see its comment above.
        async with self._exit_cycle_lock:
            self._active_condors[symbol] = {
                "put_short_contract":  psc,  "put_long_contract":   plc,
                "call_short_contract": csc,  "call_long_contract":  clc,
                "put_short_strike":    put_short_strike,  "put_long_strike":   put_long_strike,
                "call_short_strike":   call_short_strike, "call_long_strike":  call_long_strike,
                "put_short_premium":   put_short_fill,  "put_long_premium":  put_long_fill,
                "call_short_premium":  call_short_fill, "call_long_premium": call_long_fill,
                "net_credit":          net_credit,   "lot_size":          lot_size,
                "journal_id":          journal_id,
                "strategy_name":       strategy.name,
                "expiry_date":         expiry.isoformat(),
                "entry_date":          now_ist().replace(tzinfo=None).date().isoformat(),
                "entry_vix":           vix or 0.0,  # E: stored for VIX spike threshold adjustment
                "put_short_gtt_id":    _put_gtt,
                "call_short_gtt_id":   _call_gtt,
            }
        if self._ltp_poller:
            self._ltp_poller.register_option_contracts([psc, plc, csc, clc])

        await self._persist_state()

        await self._notify(
            f"IRON CONDOR OPENED\n"
            f"Strategy: {strategy.name}\n"
            f"Underlying: {symbol} @ Rs{underlying_price:.2f} | DTE: {dte}\n"
            f"PUT  wing: SELL {psc}@Rs{put_short_p:.2f}(d~-0.20) BUY {plc}@Rs{put_long_p:.2f}(d~-0.10)\n"
            f"CALL wing: SELL {csc}@Rs{call_short_p:.2f}(d~0.20)  BUY {clc}@Rs{call_long_p:.2f}(d~0.10)\n"
            f"Net credit: Rs{net_credit:.2f} x {lot_size} = Rs{net_credit*lot_size:,.2f}\n"
            f"IV Rank: {f'{iv_rank:.2f}' if iv_rank is not None else 'N/A'} | "
            f"VIX: {f'{vix:.1f}' if vix else 'N/A'}"
        )

    async def _check_condor_exits(self, active_strategies: Dict[str, Any]) -> None:
        if not self._active_condors:
            return

        # Fallback only -- each condor's real dte is computed per-iteration
        # below from its own stored expiry_date (same 2026-08-20 fix as
        # _check_spread_exits).
        expiry = get_near_month_expiry()
        to_close_adverse_c: List[str] = []
        to_close_profit_c:  List[str] = []

        ic_strategy = next(
            (s for s in active_strategies.values()
             if s.__class__.__name__ == "IronCondorStrategy"), None
        )

        for underlying, c in self._active_condors.items():
            try:
                # Fixed 2026-11-05 (external review finding #3): same fix as
                # _check_spread_exits() -- see that method's comment for the
                # full rationale. Mirrors the single-leg path's existing
                # staleness-tracking pattern instead of bailing out on the
                # whole position when only the underlying feed has a gap.
                _raw_market_data = await self._get_market_data(underlying)
                _now_naive = now_ist().replace(tzinfo=None)
                if _raw_market_data is None:
                    _since = self._stale_data_since.setdefault(underlying, _now_naive)
                    _stale_secs = (_now_naive - _since).total_seconds()
                    if (
                        _stale_secs >= self._STALE_DATA_ALERT_SECONDS
                        and underlying not in self._stale_data_alerted
                    ):
                        self._stale_data_alerted.add(underlying)
                        logger.critical(
                            f"Market data for {underlying} has been stale for "
                            f"{_stale_secs:.0f}s while an iron_condor_v1 position is open."
                        )
                        await self._notify(
                            f"DATA STALENESS ALERT\n{underlying}: market data stale for "
                            f"{_stale_secs:.0f}s+ while an iron_condor_v1 position is open.\n"
                            "Premium-based stop/target exits are still running off each "
                            "leg's own option quote where available; underlying-based "
                            "breach checks are paused until fresh data returns."
                        )
                else:
                    self._stale_data_since.pop(underlying, None)
                    self._stale_data_alerted.discard(underlying)
                market_data = _raw_market_data or {}

                try:
                    condor_expiry = datetime.fromisoformat(c["expiry_date"])
                except (KeyError, ValueError, TypeError):
                    condor_expiry = expiry
                dte = (condor_expiry - now_ist().replace(tzinfo=None)).days

                current_price = float(market_data.get("close", 0))
                atr = float(market_data.get("atr14", 0))

                await self._check_contract_still_real(
                    underlying, condor_expiry,
                    [
                        ("put_short",  c["put_short_strike"],  "PE"),
                        ("put_long",   c["put_long_strike"],   "PE"),
                        ("call_short", c["call_short_strike"], "CE"),
                        ("call_long",  c["call_long_strike"],  "CE"),
                    ],
                )

                # Try real Kite LTPs first — same fix as _check_spread_exits.
                from src.market_data.option_chain import get_option_quote
                kite  = getattr(self, "_kite",  None)
                redis = getattr(self, "_redis", None)

                def _leg_price(ltp, bs_fallback_kwargs, entry_p):
                    if ltp and ltp > 0:
                        return ltp
                    if current_price > 0:
                        return estimate_option_premium(atr, dte, **bs_fallback_kwargs)
                    return entry_p

                ps_ltp = await get_option_quote(c["put_short_contract"],  kite, redis)
                pl_ltp = await get_option_quote(c["put_long_contract"],   kite, redis)
                cs_ltp = await get_option_quote(c["call_short_contract"], kite, redis)
                cl_ltp = await get_option_quote(c["call_long_contract"],  kite, redis)

                cur_ps = _leg_price(ps_ltp, {"underlying_price": current_price, "strike": c["put_short_strike"],  "option_type": "PE"}, c["put_short_premium"])
                cur_pl = _leg_price(pl_ltp, {"underlying_price": current_price, "strike": c["put_long_strike"],   "option_type": "PE"}, c["put_long_premium"])
                cur_cs = _leg_price(cs_ltp, {"underlying_price": current_price, "strike": c["call_short_strike"], "option_type": "CE"}, c["call_short_premium"])
                cur_cl = _leg_price(cl_ltp, {"underlying_price": current_price, "strike": c["call_long_strike"],  "option_type": "CE"}, c["call_long_premium"])

                min_dte    = getattr(ic_strategy, "min_dte",            7)   if ic_strategy else 7
                profit_pct = getattr(ic_strategy, "profit_close_pct",  0.25) if ic_strategy else 0.25
                sl_mult    = getattr(ic_strategy, "stop_loss_multiple", 2.0)  if ic_strategy else 2.0
                # Asymmetric put-wing risk control (2026-12-16, data-driven) -- see
                # IronCondorStrategy.initialize()'s put_stop_loss_multiple/
                # put_delta_breach_threshold docstring for the full PUT-vs-CALL wing
                # loss-severity evidence. Falls back to the symmetric sl_mult/0.40 if
                # the attribute is missing (e.g. an older strategy instance/test double).
                put_sl_mult = getattr(ic_strategy, "put_stop_loss_multiple", sl_mult) if ic_strategy else sl_mult

                # E: VIX spike — tighten condor thresholds dynamically.
                # If VIX has risen 50%+ from entry, IV expansion inflates option prices
                # and the range-bound thesis is weakening. Exit earlier.
                _entry_vix_c = c.get("entry_vix", 0.0)
                if _entry_vix_c > 0:
                    _cur_vix_c = await self._get_cached_vix()
                    if _cur_vix_c and _cur_vix_c >= _entry_vix_c * 1.5:
                        profit_pct = max(profit_pct, 0.40)   # take 60% profit early
                        sl_mult    = min(sl_mult,    1.5)     # tighter SL during IV expansion
                        logger.debug(
                            f"[IronCondor] {underlying}: VIX {_entry_vix_c:.1f}→{_cur_vix_c:.1f} "
                            f"(+{(_cur_vix_c/_entry_vix_c - 1)*100:.0f}%) — thresholds tightened"
                        )

                # DTE-tiered profit target — lower the hurdle as expiry approaches.
                # DTE > 21: 75% profit (0.25); DTE 15–21: 65% (0.35); DTE ≤ 14: 55% (0.45).
                if dte <= 14:
                    profit_pct = max(profit_pct, 0.45)
                elif dte <= 21:
                    profit_pct = max(profit_pct, 0.35)

                exit_reason: Optional[str] = None

                # C: near-expiry restore — force close on first cycle after restart
                if underlying in self._close_on_first_cycle:
                    exit_reason = f"Near-expiry forced close (restored expiry={c.get('expiry_date')})"
                elif dte < min_dte:
                    exit_reason = f"DTE={dte} < {min_dte}"

                if exit_reason is None and current_price > 0:
                    if current_price < c["put_short_strike"]:
                        exit_reason = f"Put breach: Rs{current_price:.2f} < Rs{c['put_short_strike']}"
                    elif current_price > c["call_short_strike"]:
                        exit_reason = f"Call breach: Rs{current_price:.2f} > Rs{c['call_short_strike']}"
                if exit_reason is None:
                    if cur_ps >= c["put_short_premium"] * put_sl_mult:
                        exit_reason = f"Put SL: Rs{c['put_short_premium']:.2f} -> Rs{cur_ps:.2f}"
                    elif cur_cs >= c["call_short_premium"] * sl_mult:
                        exit_reason = f"Call SL: Rs{c['call_short_premium']:.2f} -> Rs{cur_cs:.2f}"
                if exit_reason is None:
                    _put_hit  = cur_ps <= c["put_short_premium"]  * profit_pct
                    _call_hit = cur_cs <= c["call_short_premium"] * profit_pct
                    if _put_hit or _call_hit:
                        # Fixed 2026-11-05 (external review finding #6,
                        # confirmed against live evidence the same day --
                        # COALINDIA/ITC on 2026-10-20 both closed via this
                        # exact check with exit_reason "75%+ profit" at a
                        # NET LOSS): one short leg decaying to target doesn't
                        # mean the condor is profitable -- the threatened
                        # wing's long leg, or the other side entirely, can
                        # have lost more than this wing gained. Require the
                        # combined 4-leg net P&L to actually be positive
                        # before closing for profit. Breach/SL/DTE-expiry
                        # exits above are deliberately UNCHANGED -- those are
                        # risk exits, correctly triggered by a single wing's
                        # own threat regardless of the net structure value.
                        _net_condor_pnl = (
                            (c["put_short_premium"]  - cur_ps)
                            + (c["call_short_premium"] - cur_cs)
                            - (c["put_long_premium"]   - cur_pl)
                            - (c["call_long_premium"]  - cur_cl)
                        )
                        if _net_condor_pnl > 0:
                            # Close entire condor when EITHER short decays to target.
                            # If one wing is at 75% profit the stock has moved toward that wing's
                            # short strike — keeping the trade open exposes the OTHER wing to breach.
                            _which = "put" if _put_hit else "call"
                            profit_label = "75%+" if profit_pct <= 0.25 else "60%+ (VIX spike early exit)"
                            exit_reason = (
                                f"{_which.capitalize()} wing at {profit_label} profit, "
                                f"net condor Rs{_net_condor_pnl:.2f} — closing condor"
                            )

                # G: Regime shift post-entry — iron condors need RANGE_BOUND/LOW_VOL.
                # If regime has shifted to TRENDING or VOLATILE after entry, the neutrality
                # thesis is broken. Exit after holding at least 1 day (avoids same-day noise).
                if exit_reason is None:
                    _r = getattr(self, "_redis", None)
                    if _r:
                        try:
                            _regime_raw = await _r.get("market:regime")
                            if _regime_raw:
                                _regime = json.loads(_regime_raw).get("regime", "")
                                if _regime in ("TRENDING", "VOLATILE"):
                                    _entry_date = c.get("entry_date", "")
                                    _today_str  = now_ist().replace(tzinfo=None).date().isoformat()
                                    if _entry_date and _entry_date < _today_str:
                                        exit_reason = (
                                            f"Regime shift: {_regime} post-entry — "
                                            "condor range assumption broken, exiting"
                                        )
                        except Exception as exc:
                            # Fixed 2026-08-14 (external review, checklist A4): this used
                            # to silently no-op on any Redis/JSON error -- a real fail-open
                            # gap for this specific exit check. Bounded impact (SL/profit-
                            # target/DTE/delta checks above and below still run
                            # independently for the same position), but a miss here was
                            # previously invisible. Log it so it's at least visible; other
                            # exit rules for this condor continue to run either way.
                            logger.warning(f"Regime-shift exit check failed for condor on {underlying}: {exc}")

                # Delta-based exit — if either short leg delta exceeds its breach
                # threshold, that wing is in danger. Fixed 2026-08-28 (metrics-calculation
                # audit): same live-IV-over-ATR-proxy fix as _check_spread_exits()'s delta
                # check -- see its comment for the full reasoning.
                # Asymmetric put threshold (2026-12-16) -- see put_delta_breach_threshold's
                # docstring in IronCondorStrategy.initialize(); call side stays at 0.40.
                _put_delta_threshold = (
                    getattr(ic_strategy, "put_delta_breach_threshold", 0.40) if ic_strategy else 0.40
                )
                if exit_reason is None and current_price > 0:
                    try:
                        from src.market_data.option_chain import atr_to_annualised_vol, bs_delta
                        _atr_sig_c = atr_to_annualised_vol(atr * _5MIN_ATR_SCALE, current_price) if atr > 0 else 0.0
                        _interval_c = await self._get_strike_interval(underlying, condor_expiry)
                        _sig_c = await self._get_live_sigma(underlying, current_price, dte, _interval_c, condor_expiry, _atr_sig_c)
                        if _sig_c > 0:
                            _T_c   = max(dte, 1) / 365.0
                            _ps_d  = bs_delta(current_price, c["put_short_strike"],  _T_c, _sig_c, "PE")
                            _cs_d  = bs_delta(current_price, c["call_short_strike"], _T_c, _sig_c, "CE")
                            if _ps_d is not None and abs(_ps_d) > _put_delta_threshold:
                                exit_reason = (
                                    f"Delta breach: put short δ={_ps_d:.2f} (|δ|>{_put_delta_threshold}, "
                                    f"put strike {c['put_short_strike']} at risk)"
                                )
                            elif _cs_d is not None and abs(_cs_d) > 0.40:
                                exit_reason = (
                                    f"Delta breach: call short δ={_cs_d:.2f} (|δ|>0.40, "
                                    f"call strike {c['call_short_strike']} at risk)"
                                )
                    except Exception as _de:
                        logger.debug(f"[DeltaExit] {underlying}: condor delta check error — {_de}")

                if exit_reason is None:
                    continue

                lot = c["lot_size"]
                # is_exit_order=True required -- same fix and rationale as
                # _check_spread_exits (found 2026-08-06): is_spread_leg alone still
                # hits the kill-switch/circuit-breaker check in
                # risk_manager.validate_trade(), which would block closing an
                # existing iron condor exactly when a tripped kill switch makes
                # that most urgent.
                # Fixed 2026-08-20 (deep review): same partial-exit-retry bug as
                # _check_spread_exits -- a rejected leg used to `continue`
                # correctly, but the next retry re-sent orders for ALL 4 legs,
                # including any that already closed (now flat), opening 1-3
                # accidental new positions depending on how many legs succeeded
                # before the first rejection. _close_leg() remembers each leg
                # that already closed (this cycle or a previous partial attempt,
                # via c["_ps_exit_fill"]/["_pl_exit_fill"]/["_cs_exit_fill"]/
                # ["_cl_exit_fill"]) and never resubmits an order for it.
                _leg_positions = await self._safe_get_positions()
                # See _check_spread_exits' matching comment: an empty list here
                # can mean "confirmed flat" OR "fetch failed" -- only trust the
                # shortcut below when _safe_get_positions() actually succeeded.
                _pos_known = getattr(self, "_broker_position_state_known", True)
                _pos_qty = {p.get("symbol", ""): p.get("quantity", 0) for p in _leg_positions}
                _bad = {"REJECTED", "REJECTED_BY_RISK", "CANCELLED", "FAILED"}

                async def _close_leg(contract: str, side: str, quote_price: float, fill_key: str, pending_key: str):
                    stored = c.get(fill_key)
                    if stored is not None:
                        return stored, True
                    if _pos_known and _pos_qty.get(contract, 0) == 0:
                        return quote_price, True
                    # Fixed 2026-08-21 (deep review): same fix as
                    # _check_spread_exits -- check a prior cycle's
                    # PENDING_VERIFICATION order's CURRENT resolved status
                    # instead of blindly resubmitting (see
                    # _resolve_pending_exit_order()'s docstring).
                    _pending_id = c.get(pending_key)
                    if _pending_id is not None:
                        state, pend_order = await self._resolve_pending_exit_order(_pending_id)
                        if state == "still_pending":
                            return None, False
                        c.pop(pending_key, None)
                        if state == "resolved_ok":
                            return self._real_fill(pend_order, quote_price), True
                        # resolved_bad or none -> fall through, submit fresh below
                    order = await self.order_manager.place_order(
                        contract, side, lot, quote_price, is_spread_leg=True, is_exit_order=True,
                    )
                    if order is not None and getattr(order, "order_status", "") == "PENDING_VERIFICATION":
                        c[pending_key] = order.id
                        return None, False
                    if order is None or getattr(order, "order_status", "") in _bad:
                        return None, False
                    return self._real_fill(order, quote_price), True

                _ps_fill, _ps_ok = await _close_leg(c["put_short_contract"],  "BUY",  cur_ps, "_ps_exit_fill", "_ps_exit_pending_id")
                _pl_fill, _pl_ok = await _close_leg(c["put_long_contract"],   "SELL", cur_pl, "_pl_exit_fill", "_pl_exit_pending_id")
                _cs_fill, _cs_ok = await _close_leg(c["call_short_contract"], "BUY",  cur_cs, "_cs_exit_fill", "_cs_exit_pending_id")
                _cl_fill, _cl_ok = await _close_leg(c["call_long_contract"],  "SELL", cur_cl, "_cl_exit_fill", "_cl_exit_pending_id")

                if not (_ps_ok and _pl_ok and _cs_ok and _cl_ok):
                    if _ps_ok:
                        c["_ps_exit_fill"] = _ps_fill
                        # Fixed 2026-09-15 (deep review): same stale-GTT gap
                        # fixed in _check_spread_exits -- the put short leg's
                        # GTT backstop must be cancelled the moment that leg
                        # goes flat, not only once all 4 legs have closed.
                        # Otherwise a persisting rejection on a sibling leg
                        # leaves this GTT armed on a contract the engine now
                        # holds zero quantity of, able to fire on its own and
                        # open an untracked position.
                        await self._cancel_gtt(c.get("put_short_gtt_id"), c.get("put_short_contract", ""))
                        c["put_short_gtt_id"] = None
                    if _pl_ok:
                        c["_pl_exit_fill"] = _pl_fill
                    if _cs_ok:
                        c["_cs_exit_fill"] = _cs_fill
                        await self._cancel_gtt(c.get("call_short_gtt_id"), c.get("call_short_contract", ""))
                        c["call_short_gtt_id"] = None
                    if _cl_ok:
                        c["_cl_exit_fill"] = _cl_fill
                    # Fixed 2026-08-21 (deep review): always persist, not only
                    # when a leg fill was stored -- see matching fix/comment
                    # in _check_spread_exits for why the old conditional gate
                    # could drop an in-flight PENDING_VERIFICATION order id.
                    await self._persist_state()
                    logger.warning(
                        f"[IronCondor] Exit orders for {underlying} partially rejected — "
                        f"keeping position in tracking to retry next cycle."
                    )
                    # Fixed 2026-08-28 (code review): this used to be
                    # log-only -- the expiry-day equivalent of this exact
                    # situation (_square_off_all's partial-close handling)
                    # already sends a CRITICAL notify, but this normal-cycle
                    # path, which can persist far longer (retried every
                    # cycle indefinitely, not just on expiry day) and is
                    # reached only AFTER a real exit condition already
                    # fired, did not. One-shot per structure (via
                    # _partial_exit_alerted on the tracked dict) -- this
                    # runs on both the 60s signal cycle and the 10s
                    # fast-exit job, so notifying every cycle a stuck
                    # condor persists would spam far more than it informs.
                    if not c.get("_partial_exit_alerted"):
                        c["_partial_exit_alerted"] = True
                        await self._notify(
                            f"IronCondor: exit partially failed for {underlying}\n"
                            f"Legs closed: PS={_ps_ok} PL={_pl_ok} CS={_cs_ok} CL={_cl_ok}\n"
                            f"Structure remains tracked and will keep retrying the "
                            f"unclosed leg(s) automatically -- no action needed unless "
                            f"this persists."
                        )
                    continue

                c.pop("_ps_exit_fill", None)
                c.pop("_pl_exit_fill", None)
                c.pop("_cs_exit_fill", None)
                c.pop("_cl_exit_fill", None)

                # Fixed 2026-08-13: net_pnl/exit_price used to be computed from
                # the pre-trade QUOTEs (cur_ps/cur_pl/cur_cs/cur_cl), not the real
                # fills -- same bug just fixed in the matching credit-spread exit
                # above. _ps_fill/_pl_fill/_cs_fill/_cl_fill above are already
                # real fills (from _close_leg -> _real_fill(), or a previous
                # cycle's stored real fill) -- not the quote.
                _slippage = (abs(_ps_fill - cur_ps) + abs(_pl_fill - cur_pl)
                             + abs(_cs_fill - cur_cs) + abs(_cl_fill - cur_cl))

                # Fixed 2026-11-05 (external review finding): see
                # _leg_round_trip_fees()'s docstring -- net_pnl was gross
                # of all 4 legs' real entry+exit fees.
                _condor_fees = (
                    self._leg_round_trip_fees(lot, c["put_short_premium"],  _ps_fill, is_short=True)
                    + self._leg_round_trip_fees(lot, c["call_short_premium"], _cs_fill, is_short=True)
                    + self._leg_round_trip_fees(lot, c["put_long_premium"],   _pl_fill, is_short=False)
                    + self._leg_round_trip_fees(lot, c["call_long_premium"],  _cl_fill, is_short=False)
                )
                net_pnl = (
                    (c["put_short_premium"]  - _ps_fill)
                    + (c["call_short_premium"] - _cs_fill)
                    - (c["put_long_premium"]   - _pl_fill)
                    - (c["call_long_premium"]  - _cl_fill)
                ) * lot - _condor_fees

                # Must match the max-loss figure add_deployed_capital() used at entry
                # (see _process_iron_condor) — not just the long legs' premium.
                # Fixed 2026-08-21 (second-opinion review): uses the real-fill
                # basis (put/call short/long premium, the actual entry fills)
                # instead of quote-based net_credit -- see _process_iron_condor's
                # matching fix note for why add/release must stay on the same
                # (now fill-based) basis.
                _put_wing  = abs(c["put_short_strike"]  - c["put_long_strike"])
                _call_wing = abs(c["call_short_strike"] - c["call_long_strike"])
                _fill_net_credit = (
                    (c["put_short_premium"] - c["put_long_premium"])
                    + (c["call_short_premium"] - c["call_long_premium"])
                )
                self.risk_manager.release_deployed_capital(
                    c.get("strategy_name", "iron_condor_v1"),
                    (max(_put_wing, _call_wing) - _fill_net_credit) * lot,
                )

                # Added 2026-08-21 (external review): "wing failure analysis" --
                # classify which wing's exit condition actually fired, derived
                # from exit_reason's own wording (every put/call-specific branch
                # above says "Put ..."/"Call ..." or "put short δ"/"call short
                # δ"; structural exits -- DTE, near-expiry, regime shift -- don't
                # mention either and correctly classify as neither wing).
                _reason_lower = exit_reason.lower()
                _put_failed  = "put" in _reason_lower
                _call_failed = "call" in _reason_lower
                wing_failed = (
                    "BOTH" if _put_failed and _call_failed
                    else "PUT" if _put_failed
                    else "CALL" if _call_failed
                    else None
                )

                await self._log_trade_close(
                    journal_id=c.get("journal_id"),
                    exit_price=round(_ps_fill + _cs_fill - _pl_fill - _cl_fill, 2),
                    pnl=net_pnl, exit_reason=exit_reason,
                    market_data=market_data,
                    total_slippage_pts=round(_slippage, 4) if _slippage > 0 else None,
                    wing_failed=wing_failed,
                )
                if self._ltp_poller:
                    self._ltp_poller.unregister_option_contracts([
                        c["put_short_contract"], c["put_long_contract"],
                        c["call_short_contract"], c["call_long_contract"],
                    ])
                await self._notify(
                    f"IRON CONDOR CLOSED\n"
                    f"Underlying: {underlying}\nReason: {exit_reason}\n"
                    f"Put short:  Rs{c['put_short_premium']:.2f} -> Rs{_ps_fill:.2f}\n"
                    f"Call short: Rs{c['call_short_premium']:.2f} -> Rs{_cs_fill:.2f}\n"
                    f"Net PnL: Rs{net_pnl:,.2f}"
                )

                # D: increment SL frequency counter for adverse exits (circuit breaker)
                #
                # Fixed 2026-08-28 (code review): same fix as the identical
                # credit_spread_v1 pattern -- see that comment. String-
                # matching exit_reason missed manage_position()'s own
                # stop-loss exit text; real P&L (already the established
                # basis for profit_closes/adverse_closes bucketing a few
                # lines below) is the robust signal.
                _is_adverse_c = net_pnl < 0
                if _is_adverse_c:
                    _r_c = getattr(self, "_redis", None)
                    if _r_c:
                        _sl_key_c   = f"sl_freq:{underlying}"
                        _sl_count_c = int(await _r_c.incr(_sl_key_c))
                        if _sl_count_c == 1:
                            await _r_c.expire(_sl_key_c, 5 * 86400)
                        logger.info(
                            f"[CircuitBreaker] {underlying}: adverse exit #{_sl_count_c} "
                            f"in 5-day window"
                        )

                # I: cancel GTT backstops on both short legs
                await self._cancel_gtt(c.get("put_short_gtt_id"),  c.get("put_short_contract", ""))
                await self._cancel_gtt(c.get("call_short_gtt_id"), c.get("call_short_contract", ""))

                # C: remove from near-expiry set
                self._close_on_first_cycle.discard(underlying)

                # Route to profit or adverse bucket for re-entry eligibility — by realized
                # P&L (see matching comment in _check_spread_exits for why text-matching
                # the exit reason was wrong).
                if net_pnl < 0:
                    to_close_adverse_c.append(underlying)
                else:
                    to_close_profit_c.append(underlying)
            except Exception as exc:
                # Fixed 2026-08-21 (deep review): same fix as
                # _check_spread_exits -- this loop had no per-underlying
                # exception isolation, so one bad condor could silently
                # stop exit monitoring for every OTHER open condor this
                # cycle (and, deterministically, every cycle after).
                logger.error(f"[IronCondor] Exit check failed for {underlying} -- "
                             f"continuing with other condors: {exc}")
                continue

        for sym in to_close_adverse_c:
            _strat = self._active_condors[sym].get("strategy_name", "iron_condor_v1")
            del self._active_condors[sym]
            self._exited_today.add((_strat, sym))
        for sym in to_close_profit_c:
            del self._active_condors[sym]
            self._profit_closed_today.add(sym)
            logger.info(f"[IronCondor] {sym} → profit_closed_today (re-entry eligible at DTE≥14)")
        if to_close_adverse_c or to_close_profit_c:
            await self._persist_state()

    async def _exit_all_options_for(self, underlying: str, strategy_name: str) -> None:
        """
        Closes every open single-leg position on `underlying`. Reachable via
        _process_signal() when a strategy's generate_signal() returns
        SignalType.EXIT -- currently dead code in practice: none of the 4
        active strategies' generate_signal() methods return "EXIT" (only
        their manage_position() methods do, which route through the
        already-correct _check_open_option_exits() path instead). Kept
        correct anyway since SignalType.EXIT is part of the formal signal
        contract (src/core/enums.py) -- a future strategy using it from
        generate_signal() would otherwise silently inherit two bugs found
        2026-08-07: pnl computed from the pre-slippage quote/estimate
        instead of the real fill (same class as three other exit paths
        fixed earlier that day), AND no trade_journal write at all, which
        is worse -- a position closed this way would show as permanently
        open (exit_time/exit_price/pnl all NULL) forever, not just
        mispriced. Fixed 2026-09-16 (deep review): a third bug in the same
        family -- an active spread/condor on this underlying used to be
        silently dropped from tracking (no close order, no journal, no
        capital release) at the bottom of this function. Now left tracked
        instead of discarded; see the comment there.

        `strategy_name` is the strategy whose generate_signal() returned
        EXIT (see _process_signal()'s call site) -- it, not whatever
        strategy's journal happens to own the closed position(s), is what
        _exited_today is scoped to below (see __init__'s comment on why
        _exited_today is per-strategy).
        """
        from src.market_data.option_chain import get_option_quote
        positions = await self._safe_get_positions()
        expiry = get_near_month_expiry()
        dte    = (expiry - now_ist().replace(tzinfo=None)).days
        for pos in positions:
            if pos.get("quantity", 0) <= 0 or not pos.get("symbol", "").startswith(underlying):
                continue
            contract = pos["symbol"]
            entry_p = float(pos.get("avg_price") or 0)
            # Fixed 2026-10-09 (same live incident/bug class as
            # _square_off_all()'s avg_price fix): `pos` is a LIVE reference
            # into PaperBroker._positions, and place_order() below (a full
            # close) mutates this exact dict's quantity to 0 the moment it
            # fills. The pnl/capital-release reads further down used to
            # re-read pos["quantity"] AFTER that mutation, silently computing
            # abs(0) -- turning every "EXIT" signal close into a recorded
            # pnl=0 AND releasing zero deployed capital back to the owning
            # strategy's budget (a real leak, not just a wrong number).
            # Capture the real quantity now, before the close order runs.
            _qty = abs(pos["quantity"])
            md = await self._get_market_data(underlying)
            atr = float(md.get("atr14", 0)) if md else 0
            _live_p = await get_option_quote(contract, getattr(self, "_kite", None), getattr(self, "_redis", None))
            if _live_p and _live_p > 0:
                exit_p = _live_p
            elif atr > 0:
                exit_p = estimate_option_premium(atr, dte)
            else:
                exit_p = entry_p
            # Peeked (not popped) before the order call: a CLOSING order's
            # product type must match the ORIGINAL position's at Zerodha
            # (see ZerodhaBroker._product_for()).
            _ex_owner_strategy = self._single_leg_journals.get(contract, {}).get("strategy_name")

            # Fixed 2026-08-21 (deep review): check a prior cycle's still-
            # unresolved PENDING_VERIFICATION order before resubmitting --
            # see _resolve_pending_exit_order()'s docstring.
            _ex_order = None
            _pending_id = _pending_exits(self).get(contract)
            if _pending_id is not None:
                state, pend_order = await self._resolve_pending_exit_order(_pending_id)
                if state == "still_pending":
                    continue
                _pending_exits(self).pop(contract, None)
                await self._persist_state()
                if state == "resolved_ok":
                    _ex_order = pend_order
                # resolved_bad or none -> fall through, submit fresh below

            if _ex_order is None:
                _ex_order = await self.order_manager.place_order(
                    contract, "SELL", _qty, exit_p,
                    is_exit_order=True, strategy_name=_ex_owner_strategy,
                )
                if _ex_order is not None and getattr(_ex_order, "order_status", "") == "PENDING_VERIFICATION":
                    _pending_exits(self)[contract] = _ex_order.id
                    await self._persist_state()
                    logger.warning(f"EXIT-SIGNAL CLOSE PENDING_VERIFICATION [{contract}]: outcome unknown — will re-check next cycle")
                    continue

            # Fixed 2026-08-20 (deep review): same missing order_status check
            # as the other exit paths -- a rejected/failed SELL used to be
            # journaled as a successful close anyway. Fixed 2026-08-21:
            # PENDING_VERIFICATION is now handled above instead of being
            # treated as a successful close by this check.
            if not (_ex_order and _ex_order.order_status not in ("REJECTED_BY_RISK", "FAILED")):
                logger.error(f"EXIT-SIGNAL CLOSE FAILED [{contract}]: order rejected or failed — position left open, will retry next cycle")
                continue
            self._peak_premiums.pop(contract, None)
            self._peak_profits.pop(contract, None)
            # float() cast: see 2026-08-12 fix note in _execute_single_leg_exit.
            _ex_fill_p = self._real_fill(_ex_order, exit_p)

            _jrnl_info = self._single_leg_journals.pop(contract, None)
            if _jrnl_info:
                # Fixed 2026-11-05 (external review finding): see
                # _leg_round_trip_fees()'s docstring.
                _pnl = round((_ex_fill_p - entry_p) * _qty - self._leg_round_trip_fees(_qty, entry_p, _ex_fill_p), 2)
                await self._log_trade_close(
                    journal_id=_jrnl_info.get("journal_id"),
                    exit_price=_ex_fill_p,
                    pnl=_pnl,
                    exit_reason=f"{_jrnl_info.get('strategy_name', 'unknown')} EXIT signal",
                    market_data=md,
                    underlying_mfe_pct=_jrnl_info.get("mfe_underlying_pct"),
                    underlying_mae_pct=_jrnl_info.get("mae_underlying_pct"),
                    option_mfe_pct=_jrnl_info.get("mfe_option_pct"),
                    option_mae_pct=_jrnl_info.get("mae_option_pct"),
                )
                self.risk_manager.release_deployed_capital(
                    _jrnl_info.get("strategy_name", "ema_crossover_v1"), entry_p * _qty,
                )
        # Fixed 2026-09-16 (deep review): this used to unconditionally `del`
        # any active spread/condor tracked on this underlying here -- with
        # no closing order, no trade_journal write, and no
        # release_deployed_capital() call. The real multi-leg position (in
        # live mode, real short options with an armed GTT) would stay open
        # at the broker while the engine's own book of record silently
        # forgot it existed: no further exit-rule evaluation, no GTT
        # cancellation, deployed capital never freed. This function only
        # ever built the machinery to close SINGLE-LEG longs (see loop
        # above) -- it has no business discarding multi-leg state it never
        # actually closed. Leave it tracked instead: _check_spread_exits()/
        # _check_condor_exits() keep evaluating it every cycle exactly as
        # if this EXIT signal had never fired, so nothing is lost, just not
        # force-closed by this specific path.
        if underlying in self._active_spreads or underlying in self._active_condors:
            logger.critical(
                f"EXIT signal on {underlying}: single-leg long position(s) closed, "
                "but an active credit_spread/iron_condor structure on this underlying "
                "was left OPEN and still tracked -- _exit_all_options_for() only closes "
                "single-leg longs. It will keep being managed by the normal spread/condor "
                "exit checks; force-close it manually if the EXIT signal was meant to "
                "cover it too."
            )
        self._exited_today.add((strategy_name, underlying))
        await self._persist_state()

    async def _square_off_all(self) -> None:
        """
        EOD square-off at 15:20 IST.

        Strategy:
        - EMA crossover single-leg long options: ALWAYS close (overnight gap risk).
        - Credit spreads and iron condors: hold overnight unless DTE ≤ 1 (expiry day).
          Theta decay is non-linear — the DTE 20→7 window is where we collect premium.
          Closing nightly would destroy the entire edge of the strategy.
        - Expiry day (DTE ≤ 1): force-close everything to avoid assignment/gamma risk.
        """
        from src.market_data.option_chain import get_option_quote

        expiry      = get_near_month_expiry()
        dte         = (expiry - now_ist().replace(tzinfo=None)).days
        is_expiry   = dte <= 1
        kite        = getattr(self, "_kite", None)
        redis       = getattr(self, "_redis", None)

        # Fixed 2026-09-04 (live incident): this used to gate EVERY tracked
        # spread/condor on the GLOBAL near-month `is_expiry`, not each
        # structure's OWN stored expiry_date. But _process_credit_spread/
        # _process_iron_condor deliberately roll fresh entries to NEXT
        # month's contract once near-month DTE < entry_min_dte (get_entry_
        # expiry()) -- so for a ~2-3 week window every cycle, some open
        # structures legitimately hold a next-month contract with real
        # DTE~25-35 while the near-month contract everyone else is on
        # approaches ITS expiry. When the global near-month DTE hit <=1,
        # every position was swept into the force-close loop below --
        # including next-month structures weeks from their real expiry --
        # cutting off the theta-decay runway the roll-forward logic exists
        # to protect. This is the exact bug class already fixed in the
        # restore path (see "spread_expiry = datetime.fromisoformat(...)"
        # above in this file) but never applied here. Now computed
        # per-structure, exactly like the restore path.
        spread_condor_contracts: set = set()
        _spread_is_expiry: Dict[str, bool] = {}
        _spread_dte: Dict[str, int] = {}
        for _sym, s in self._active_spreads.items():
            try:
                s_expiry = datetime.fromisoformat(s["expiry_date"])
            except (KeyError, ValueError, TypeError):
                s_expiry = expiry
            s_dte = (s_expiry - now_ist().replace(tzinfo=None)).days
            _spread_is_expiry[_sym] = s_dte <= 1
            _spread_dte[_sym] = s_dte
            if s_dte > 1:
                for key in ("short_contract", "long_contract"):
                    if s.get(key):
                        spread_condor_contracts.add(s[key])

        _condor_is_expiry: Dict[str, bool] = {}
        _condor_dte: Dict[str, int] = {}
        for _sym, c in self._active_condors.items():
            try:
                c_expiry = datetime.fromisoformat(c["expiry_date"])
            except (KeyError, ValueError, TypeError):
                c_expiry = expiry
            c_dte = (c_expiry - now_ist().replace(tzinfo=None)).days
            _condor_is_expiry[_sym] = c_dte <= 1
            _condor_dte[_sym] = c_dte
            if c_dte > 1:
                for key in ("put_short_contract", "put_long_contract",
                            "call_short_contract", "call_long_contract"):
                    if c.get(key):
                        spread_condor_contracts.add(c[key])

        # Per-CONTRACT lookup (not per-structure) so the per-position loop
        # below can classify each leg it force-closes, regardless of the
        # global `is_expiry` -- absent (single-leg EMA/momentum contracts,
        # which never roll forward, so the global near-month `is_expiry` is
        # always accurate for them) falls back to the global flag.
        _leg_is_expiry: Dict[str, bool] = {}
        for _sym, s in self._active_spreads.items():
            for key in ("short_contract", "long_contract"):
                if s.get(key):
                    _leg_is_expiry[s[key]] = _spread_is_expiry[_sym]
        for _sym, c in self._active_condors.items():
            for key in ("put_short_contract", "put_long_contract",
                        "call_short_contract", "call_long_contract"):
                if c.get(key):
                    _leg_is_expiry[c[key]] = _condor_is_expiry[_sym]

        positions = await self._safe_get_positions()
        closed_ema = 0
        closed_expiry = 0
        _exit_prices: Dict[str, float] = {}   # contract -> exit price, for expiry-day journal below

        for pos in positions:
            contract = pos.get("symbol", "")
            # Fixed 2026-08-13: whole per-position body wrapped in try/except --
            # same rationale as _check_open_option_exits' matching fix. This is
            # the exact loop that crashed live on 2026-08-12 (Decimal/float
            # TypeError, fixed 2026-08-12): one bad position aborted EOD
            # square-off for every position still left in the loop that cycle,
            # including this method's own single-leg positions AND, on expiry
            # day, every other spread/condor about to be force-closed below.
            # "ALWAYS close" (this method's own docstring) only holds if one
            # bad position can't take the rest of the loop down with it.
            try:
                qty = pos.get("quantity", 0)
                if qty == 0:
                    continue

                # Skip legs belonging to a structure that is NOT at its own
                # expiry (per-structure now, see the fix note above) — they
                # hold overnight regardless of the global near-month DTE.
                if contract in spread_condor_contracts:
                    continue

                side    = "SELL" if qty > 0 else "BUY"
                entry_p = float(pos.get("avg_price") or 0)
                exit_p  = entry_p

                # Try live price first
                live_p = await get_option_quote(contract, kite, redis)
                if live_p and live_p > 0:
                    exit_p = live_p
                else:
                    underlying = self._get_underlying_from_contract(contract)
                    if underlying:
                        md = await self._get_market_data(underlying)
                        if md:
                            atr = float(md.get("atr14", 0))
                            if atr > 0:
                                exit_p = estimate_option_premium(atr, max(dte, 1))

                # Peeked (not popped) before the order call: a CLOSING order's
                # product type must match the ORIGINAL position's at Zerodha
                # (see ZerodhaBroker._product_for()). Empty for spread/condor
                # legs on expiry day (not in _single_leg_journals -- that dict
                # is EMA/momentum-only), which correctly resolves to the
                # default NRML they were actually entered under.
                _sq_owner_strategy = self._single_leg_journals.get(contract, {}).get("strategy_name")

                # Fixed 2026-08-21 (deep review): check a prior cycle's still-
                # unresolved PENDING_VERIFICATION order before resubmitting --
                # see _resolve_pending_exit_order()'s docstring.
                _sq_order = None
                _pending_id = _pending_exits(self).get(contract)
                if _pending_id is not None:
                    state, pend_order = await self._resolve_pending_exit_order(_pending_id)
                    if state == "still_pending":
                        continue
                    _pending_exits(self).pop(contract, None)
                    await self._persist_state()
                    if state == "resolved_ok":
                        _sq_order = pend_order
                    # resolved_bad or none -> fall through, submit fresh below

                if _sq_order is None:
                    _sq_order = await self.order_manager.place_order(
                        contract, side, abs(qty), exit_p, is_exit_order=True, strategy_name=_sq_owner_strategy,
                    )
                    if _sq_order is not None and getattr(_sq_order, "order_status", "") == "PENDING_VERIFICATION":
                        _pending_exits(self)[contract] = _sq_order.id
                        await self._persist_state()
                        logger.warning(f"SQUARE-OFF PENDING_VERIFICATION [{contract}]: outcome unknown — will re-check next cycle")
                        continue

                # Fixed 2026-08-20 (deep review): EOD square-off used to treat
                # a rejected/failed close order as a successful close anyway --
                # fabricating the journal exit and releasing capital while the
                # real position (this method's own docstring: "ALWAYS close",
                # overnight gap risk) stayed open overnight untracked. Fixed
                # 2026-08-21: PENDING_VERIFICATION is now handled above
                # instead of being treated as a successful close here.
                if not (_sq_order and _sq_order.order_status not in ("REJECTED_BY_RISK", "FAILED")):
                    logger.error(f"SQUARE-OFF FAILED [{contract}]: order rejected or failed — position left open overnight, will retry next cycle")
                    continue
                self._peak_premiums.pop(contract, None)
                self._peak_profits.pop(contract, None)
                # Fixed 2026-08-07: same fill_price bug as _execute_single_leg_exit
                # / credit-spread / iron-condor exits (fixed earlier today) --
                # this fourth exit path also computed pnl from the pre-slippage
                # quote/estimate (exit_p) and didn't even capture place_order()'s
                # return value, discarding the real PaperBroker fill entirely.
                # EOD square-off runs every trading day (single-leg positions
                # "ALWAYS close" per this method's own docstring), so this was a
                # frequently-triggered instance of the exact same inaccuracy.
                # float() cast: see 2026-08-12 fix note in _execute_single_leg_exit --
                # this is the exact site that crashed live on 2026-08-12, aborting
                # EOD square-off mid-loop and leaving every remaining position that
                # cycle unclosed (single-leg AND spread/condor legs after it).
                _sq_fill_p = self._real_fill(_sq_order, exit_p)
                _exit_prices[contract] = _sq_fill_p

                # Write exit to trade journal so EOD/expiry closes appear in PnL analytics
                _jrnl_info = self._single_leg_journals.pop(contract, None)
                if _jrnl_info:
                    # Fixed 2026-10-09 (live incident): this used to re-read
                    # pos.get("avg_price") here -- but `pos` is a LIVE
                    # reference into PaperBroker._positions (get_positions()
                    # returns the actual mutable dicts, not copies), and
                    # place_order() above already executed the closing SELL,
                    # which mutates this exact position's avg_price to 0.0
                    # the moment quantity nets to zero (see PaperBroker.
                    # _update_position()'s "elif new_qty == 0: avg_price =
                    # 0.0" branch). Re-reading after the close order ran
                    # silently replaced the real entry price with 0.0,
                    # turning every EOD-square-off pnl into exit_price * qty
                    # (the position's gross notional value) instead of the
                    # real (exit-entry)*qty -- confirmed live 2026-10-09:
                    # KALYANKJIL showed pnl=+Rs20,169 for a real Rs1,525.50
                    # LOSS, reported as a huge fake profit. Reuse entry_p,
                    # captured above at the top of this loop iteration
                    # BEFORE the closing order was placed -- the only
                    # correct value.
                    _entry_p = entry_p
                    _signed  = 1 if qty > 0 else -1
                    # Fixed 2026-11-05 (external review finding): see
                    # _leg_round_trip_fees()'s docstring -- qty<0 is a
                    # short single-leg position (SELL-to-open), so the fee
                    # side convention flips (SELL entry, BUY exit).
                    _fees    = self._leg_round_trip_fees(qty, _entry_p, _sq_fill_p, is_short=(qty < 0))
                    _pnl     = round((_sq_fill_p - _entry_p) * abs(qty) * _signed - _fees, 2)
                    # Per-CONTRACT classification (falls back to the global
                    # near-month is_expiry for single-leg EMA/momentum
                    # contracts, which is accurate for them -- see fix note above).
                    _reason  = "Expiry day force-close" if _leg_is_expiry.get(contract, is_expiry) else "EOD square-off"
                    await self._log_trade_close(
                        journal_id=_jrnl_info.get("journal_id"),
                        exit_price=_sq_fill_p,
                        pnl=_pnl,
                        exit_reason=_reason,
                        underlying_mfe_pct=_jrnl_info.get("mfe_underlying_pct"),
                        underlying_mae_pct=_jrnl_info.get("mae_underlying_pct"),
                        option_mfe_pct=_jrnl_info.get("mfe_option_pct"),
                        option_mae_pct=_jrnl_info.get("mae_option_pct"),
                    )
                    self.risk_manager.release_deployed_capital(
                        _jrnl_info.get("strategy_name", "ema_crossover_v1"),
                        _entry_p * abs(qty),
                    )

                if _leg_is_expiry.get(contract, is_expiry):
                    closed_expiry += 1
                else:
                    closed_ema += 1
            except Exception as exc:
                logger.error(f"Square-off error [{contract}]: {exc} -- position may still be open, will retry next cycle")

        # Fixed 2026-08-20 (deep review): this whole block used to run
        # unconditionally for every tracked spread/condor once is_expiry
        # was True, regardless of whether all of that structure's legs
        # actually closed in the per-position loop above (a leg is only
        # present in _exit_prices on a successful close -- absent if its
        # order was REJECTED_BY_RISK/FAILED and the loop `continue`d
        # past it). That meant a partially-closed structure still got
        # its GTT backstop cancelled, a fabricated trade_journal close
        # (falling back to the ENTRY premium for the unclosed leg, as if
        # it hadn't moved), its deployed capital released, and dropped
        # from _active_spreads/_active_condors entirely -- while a REAL
        # naked leg was still open at the broker, with its exchange-level
        # stop now gone and its journal row already (wrongly) marked
        # closed, on the single highest gamma/assignment-risk day of its
        # life. Only fully-closed structures (every leg present in
        # _exit_prices) get that treatment now; a partially-closed one
        # stays tracked so the normal _check_spread_exits/_check_condor_
        # exits path retries the remaining leg(s) next cycle, with a loud
        # alert since this is expiry day.
        # Fixed 2026-09-04 (live incident): this whole block used to be
        # gated on the GLOBAL `is_expiry` -- now runs unconditionally, with
        # each structure filtered by its OWN _spread_is_expiry/
        # _condor_is_expiry (per-structure, see fix note above) instead, so
        # a structure that isn't individually at expiry is skipped entirely
        # here (never attempted to close, never flagged as a failed leg).
        _spreads_done: List[str] = []
        for _sym, _s in self._active_spreads.items():
            if not _spread_is_expiry.get(_sym):
                continue
            _legs = (_s.get("short_contract", ""), _s.get("long_contract", ""))
            if all(leg and leg in _exit_prices for leg in _legs):
                _spreads_done.append(_sym)
            else:
                logger.critical(
                    f"EXPIRY DAY: spread {_sym} has a leg that failed to close {_legs} "
                    f"-- leaving it tracked for retry; GTT/journal/capital-release skipped."
                )
                await self._notify(
                    f"CRITICAL: expiry-day close FAILED for spread {_sym}\n"
                    f"Legs: {_legs}\n"
                    f"At least one leg's close order was rejected/failed. This structure "
                    f"remains open past expiry -- manual review required."
                )

        _condors_done: List[str] = []
        for _sym, _c in self._active_condors.items():
            if not _condor_is_expiry.get(_sym):
                continue
            _legs = (
                _c.get("put_short_contract", ""), _c.get("put_long_contract", ""),
                _c.get("call_short_contract", ""), _c.get("call_long_contract", ""),
            )
            if all(leg and leg in _exit_prices for leg in _legs):
                _condors_done.append(_sym)
            else:
                logger.critical(
                    f"EXPIRY DAY: condor {_sym} has a leg that failed to close {_legs} "
                    f"-- leaving it tracked for retry; GTT/journal/capital-release skipped."
                )
                await self._notify(
                    f"CRITICAL: expiry-day close FAILED for condor {_sym}\n"
                    f"Legs: {_legs}\n"
                    f"At least one leg's close order was rejected/failed. This structure "
                    f"remains open past expiry -- manual review required."
                )

        # Cancel GTT backstops before clearing so exchange-level orders don't
        # fire after our positions are already closed by the square-off above.
        # Only for structures that FULLY closed -- see fix note above.
        for _sym in _spreads_done:
            _s = self._active_spreads[_sym]
            await self._cancel_gtt(_s.get("gtt_id"), _s.get("short_contract", ""))
        for _sym in _condors_done:
            _c = self._active_condors[_sym]
            await self._cancel_gtt(_c.get("put_short_gtt_id"),  _c.get("put_short_contract",  ""))
            await self._cancel_gtt(_c.get("call_short_gtt_id"), _c.get("call_short_contract", ""))

        # Log trade_journal close for spread/condor structures force-closed above.
        # Their legs aren't in _single_leg_journals (that dict is EMA-only), so the
        # per-leg loop above can't log them — without this, these trades would keep
        # exit_time/pnl = NULL forever despite being genuinely closed by real orders.
        # Fixed 2026-08-13: per-structure try/except, same rationale as the main
        # square-off loop above -- one malformed spread/condor record shouldn't
        # block the journal close (and capital release) for every other one,
        # especially on expiry day when getting this right matters most.
        # Only for structures that FULLY closed -- see 2026-08-20 fix note above.
        for _sym in _spreads_done:
            _s = self._active_spreads[_sym]
            try:
                _short_x = _exit_prices.get(_s.get("short_contract", ""), _s.get("short_premium", 0))
                _long_x  = _exit_prices.get(_s.get("long_contract", ""),  _s.get("long_premium", 0))
                _lot     = _s.get("lot_size", 0)
                # Fixed 2026-11-05 (external review finding): see
                # _leg_round_trip_fees()'s docstring.
                _exp_fees = (
                    self._leg_round_trip_fees(_lot, _s.get("short_premium", 0), _short_x, is_short=True)
                    + self._leg_round_trip_fees(_lot, _s.get("long_premium", 0), _long_x, is_short=False)
                )
                _net     = ((_s.get("short_premium", 0) - _short_x) - (_s.get("long_premium", 0) - _long_x)) * _lot - _exp_fees
                _width   = abs(_s.get("short_strike", 0) - _s.get("long_strike", 0))
                # Fixed 2026-08-21 (deep review): real-fill basis
                # (matching entry reservation / normal exit release),
                # was still using the stale quote-based net_credit here.
                _fill_credit = _s.get("short_premium", 0) - _s.get("long_premium", 0)
                self.risk_manager.release_deployed_capital(
                    _s.get("strategy_name", "credit_spread_v1"),
                    (_width - _fill_credit) * _lot,
                )
                # Fixed 2026-09-04: use this STRUCTURE's own dte, not the
                # global near-month dte (see fix note above).
                await self._log_trade_close(
                    journal_id=_s.get("journal_id"),
                    exit_price=round(_short_x - _long_x, 2),
                    pnl=round(_net, 2),
                    exit_reason=f"Expiry day force-close (DTE={_spread_dte.get(_sym, dte)})",
                )
            except Exception as exc:
                # Fixed 2026-08-13: this was log-only. The real broker
                # position is already flat (closed by real orders in the
                # per-leg loop above) by the time we get here, so leaving
                # this entry in _active_spreads for a "retry" would be
                # actively dangerous -- exit-check cycles would keep
                # treating a genuinely-closed structure as open and could
                # place a real order against it. It still gets cleared
                # below like every other structure; only the journal
                # write failed, so the trade_journal row's exit_time/
                # exit_price/pnl would otherwise stay NULL forever with
                # nothing left in the running process to retry against.
                # A loud alert with every figure needed to manually
                # correct the row (same methodology as this session's
                # earlier manual trade_journal corrections) is the safe
                # way to not lose this silently.
                logger.error(
                    f"Expiry force-close journal error [spread {_s.get('short_contract', '?')}]: {exc}"
                )
                await self._notify(
                    f"CRITICAL: expiry force-close journal write FAILED\n"
                    f"Spread: {_s.get('short_contract', '?')} / {_s.get('long_contract', '?')}\n"
                    f"journal_id={_s.get('journal_id')} error={exc}\n"
                    f"Broker position is already closed -- only the trade_journal "
                    f"row is missing its exit. MANUAL INTERVENTION REQUIRED: correct "
                    f"trade_journal.exit_time/exit_price/pnl for journal_id="
                    f"{_s.get('journal_id')} by hand."
                )
        for _sym in _condors_done:
            _c = self._active_condors[_sym]
            try:
                _ps_x = _exit_prices.get(_c.get("put_short_contract", ""),  _c.get("put_short_premium", 0))
                _pl_x = _exit_prices.get(_c.get("put_long_contract", ""),   _c.get("put_long_premium", 0))
                _cs_x = _exit_prices.get(_c.get("call_short_contract", ""), _c.get("call_short_premium", 0))
                _cl_x = _exit_prices.get(_c.get("call_long_contract", ""),  _c.get("call_long_premium", 0))
                _lot_c = _c.get("lot_size", 0)
                # Fixed 2026-11-05 (external review finding): see
                # _leg_round_trip_fees()'s docstring.
                _exp_fees_c = (
                    self._leg_round_trip_fees(_lot_c, _c.get("put_short_premium", 0),  _ps_x, is_short=True)
                    + self._leg_round_trip_fees(_lot_c, _c.get("call_short_premium", 0), _cs_x, is_short=True)
                    + self._leg_round_trip_fees(_lot_c, _c.get("put_long_premium", 0),   _pl_x, is_short=False)
                    + self._leg_round_trip_fees(_lot_c, _c.get("call_long_premium", 0),  _cl_x, is_short=False)
                )
                _net_c = (
                    (_c.get("put_short_premium", 0)  - _ps_x)
                    + (_c.get("call_short_premium", 0) - _cs_x)
                    - (_c.get("put_long_premium", 0)   - _pl_x)
                    - (_c.get("call_long_premium", 0)  - _cl_x)
                ) * _lot_c - _exp_fees_c
                _put_wing_x  = abs(_c.get("put_short_strike", 0)  - _c.get("put_long_strike", 0))
                _call_wing_x = abs(_c.get("call_short_strike", 0) - _c.get("call_long_strike", 0))
                # Fixed 2026-08-21 (deep review): real-fill basis
                # (matching entry reservation / normal exit release),
                # was still using the stale quote-based net_credit here.
                _fill_credit_c = (
                    (_c.get("put_short_premium", 0) - _c.get("put_long_premium", 0))
                    + (_c.get("call_short_premium", 0) - _c.get("call_long_premium", 0))
                )
                self.risk_manager.release_deployed_capital(
                    _c.get("strategy_name", "iron_condor_v1"),
                    (max(_put_wing_x, _call_wing_x) - _fill_credit_c) * _lot_c,
                )
                # Fixed 2026-09-04: use this STRUCTURE's own dte, not the
                # global near-month dte (see fix note above).
                await self._log_trade_close(
                    journal_id=_c.get("journal_id"),
                    exit_price=round(_ps_x + _cs_x - _pl_x - _cl_x, 2),
                    pnl=round(_net_c, 2),
                    exit_reason=f"Expiry day force-close (DTE={_condor_dte.get(_sym, dte)})",
                )
            except Exception as exc:
                # See the matching comment on the spread loop above --
                # same rationale: broker position is already flat, so
                # this entry still gets cleared below; only the journal
                # write is lost without a loud alert to fix it by hand.
                logger.error(
                    f"Expiry force-close journal error [condor {_c.get('put_short_contract', '?')}]: {exc}"
                )
                await self._notify(
                    f"CRITICAL: expiry force-close journal write FAILED\n"
                    f"Condor: {_c.get('put_short_contract', '?')} / "
                    f"{_c.get('call_short_contract', '?')}\n"
                    f"journal_id={_c.get('journal_id')} error={exc}\n"
                    f"Broker position is already closed -- only the trade_journal "
                    f"row is missing its exit. MANUAL INTERVENTION REQUIRED: correct "
                    f"trade_journal.exit_time/exit_price/pnl for journal_id="
                    f"{_c.get('journal_id')} by hand."
                )

        # Expiry-day clear — only structures confirmed fully closed above
        # (2026-08-20 fix: previously an unconditional .clear() dropped
        # every structure regardless of whether all its legs actually closed).
        for _sym in _spreads_done:
            del self._active_spreads[_sym]
        for _sym in _condors_done:
            del self._active_condors[_sym]
        await self._persist_state()

        # Fixed 2026-09-04: merged from a global is_expiry/else branch into
        # one unconditional summary -- with per-structure expiry, BOTH some
        # structures force-closing at their own expiry AND other structures
        # (or single-leg EMA legs) being handled normally can genuinely
        # happen in the same run now, which the old either/or branching
        # couldn't represent.
        held_spreads = len(self._active_spreads)
        held_condors = len(self._active_condors)
        parts = []
        if closed_ema:
            parts.append(f"Closed {closed_ema} EMA crossover leg(s).")
        if closed_expiry:
            parts.append(
                f"Force-closed {closed_expiry} spread/condor leg(s) at their own "
                f"expiry (DTE<=1) to avoid assignment risk."
            )
        if held_spreads or held_condors:
            parts.append(
                f"Holding overnight: {held_spreads} spread(s) + {held_condors} condor(s). "
                f"Exit conditions (SL/profit/DTE<7, or their own expiry) active tomorrow."
            )
        if parts and not self._eod_notified_today:
            self._eod_notified_today = True
            await self._notify("EOD POSITION UPDATE\n" + "\n".join(parts))

    # ── Trade Journal helpers ─────────────────────────────────────────────────

    async def _log_trade_open(
        self,
        strategy: str,
        underlying: str,
        structure_type: str,
        contracts: List[str],
        entry_price: float,
        quantity: int,
        market_data: Dict,
        iv_rank: Optional[float],
        vix: Optional[float],
        regime: Optional[str] = None,
        dte: Optional[int] = None,
        entry_option_delta: Optional[float] = None,
        daily_atr_pct: Optional[float] = None,
        credit_to_max_loss_pct: Optional[float] = None,
        put_short_delta: Optional[float] = None, call_short_delta: Optional[float] = None,
        put_long_delta: Optional[float] = None, call_long_delta: Optional[float] = None,
        put_iv: Optional[float] = None, call_iv: Optional[float] = None,
        put_wing_width: Optional[float] = None, call_wing_width: Optional[float] = None,
    ) -> Optional[int]:
        try:
            from src.database.connection import AsyncSessionLocal
            from src.database.models.trade_journal import TradeJournal
            from src.database.repositories.base import BaseRepository
            repo = BaseRepository(TradeJournal, AsyncSessionLocal)
            atr_pct = float(market_data.get("atr_pct", 0)) or (
                float(market_data.get("atr14", 0))
                / max(float(market_data.get("close", 1)), 1) * 100
            )
            ema_sp   = float(market_data.get("ema_spread_pct", 0))
            entry_ts = now_ist().replace(tzinfo=None)
            # Added 2026-08-21 (external review, round 2 -- sections 22-23):
            # entry-context snapshot for per-trade attribution analysis.
            # Only populated when the underlying data was actually present
            # in market_data (single-leg entries) -- None for anything else.
            _rvol_e = market_data.get("rvol")
            # Added 2026-10-22: the LAST FINALIZED bar's RVOL -- the variable
            # momentum_v1's pullback+breakout entry logic actually gates on
            # (rvol_checked_internally=True strategies), distinct from
            # _rvol_e above (the still-forming current bar, what the
            # engine's OWN shared gate uses for everything else). See
            # rvol_closed_bar_at_entry's docstring on the model for the full
            # story -- a 54-trade RVOL analysis was built on rvol_at_entry
            # before this was found to be the wrong field for momentum_v1.
            _rvol_closed_e = market_data.get("rvol_closed_bar")
            _adx_e  = market_data.get("adx14")
            _close_e = market_data.get("close")
            row = await repo.create({
                "strategy_name":  strategy,
                "underlying":     underlying,
                "structure_type": structure_type,
                "contracts":      json.dumps(contracts),
                "entry_time":     entry_ts,
                "entry_price":    entry_price,
                "quantity":       quantity,
                "regime_atr_pct": round(atr_pct, 4),
                # Fixed 2026-09-10: the REAL market-wide regime active at
                # entry (VIX + market-wide ATR% + EMA spread -- the same
                # classification that actually gated whether this strategy
                # was even eligible to trade), not a fabricated per-stock
                # approximation. See _log_trade_close()'s matching fix note
                # for what this replaced.
                "regime_label":   regime,
                "ema_spread_pct": round(ema_sp, 4),
                "iv_rank":        iv_rank,
                "vix_at_entry":   vix,
                "day_of_week":    entry_ts.weekday(),   # 0=Mon … 4=Fri
                "hour_of_day":    entry_ts.hour,        # IST hour
                "underlying_price_at_entry": float(_close_e) if _close_e else None,
                "rvol_at_entry":  float(_rvol_e) if _rvol_e is not None else None,
                "rvol_closed_bar_at_entry": float(_rvol_closed_e) if _rvol_closed_e is not None else None,
                "adx_at_entry":   float(_adx_e) if _adx_e is not None else None,
                "dte_at_entry":   dte,
                "delta_at_entry": entry_option_delta,
                "underlying_mfe_pct": 0.0 if _close_e else None,
                "underlying_mae_pct": 0.0 if _close_e else None,
                "option_mfe_pct":     0.0,
                "option_mae_pct":     0.0,
                "daily_atr_pct":            daily_atr_pct,
                "credit_to_max_loss_pct":   credit_to_max_loss_pct,
                "put_short_delta": put_short_delta, "call_short_delta": call_short_delta,
                "put_long_delta":  put_long_delta,  "call_long_delta":  call_long_delta,
                "put_iv": put_iv, "call_iv": call_iv,
                "put_wing_width": put_wing_width, "call_wing_width": call_wing_width,
            })
            return row.id
        except Exception as e:
            logger.error(f"TradeJournal open log failed: {e}")
            return None

    async def _log_trade_close(
        self,
        journal_id: Optional[int],
        exit_price: float,
        pnl: float,
        exit_reason: str,
        market_data: Optional[Dict] = None,
        total_slippage_pts: Optional[float] = None,
        underlying_mfe_pct: Optional[float] = None,
        underlying_mae_pct: Optional[float] = None,
        option_mfe_pct: Optional[float] = None,
        option_mae_pct: Optional[float] = None,
        wing_failed: Optional[str] = None,
    ) -> None:
        if not journal_id:
            return
        try:
            from src.database.connection import AsyncSessionLocal
            from src.database.models.trade_journal import TradeJournal
            from src.database.repositories.base import BaseRepository
            repo = BaseRepository(TradeJournal, AsyncSessionLocal)
            row  = await repo.get_by_id(journal_id)
            if not row:
                return
            exit_t    = now_ist().replace(tzinfo=None)
            hold_days = (
                exit_t.date() - row.entry_time.replace(tzinfo=None).date()
            ).days if row.entry_time else 0

            md = market_data or {}
            atr_exit = md.get("atr14") or md.get("atr_at_exit")
            vix_exit = md.get("vix") or md.get("vix_at_exit")

            updates = {
                "exit_time":          exit_t,
                "exit_price":         exit_price,
                "pnl":                round(pnl, 2),
                "exit_reason":        exit_reason[:200],
                "hold_days":          hold_days,
                "atr_at_exit":        float(atr_exit) if atr_exit is not None else None,
                "vix_at_exit":        float(vix_exit) if vix_exit is not None else None,
                # Fixed 2026-09-10: regime_label is now set ONCE, at entry
                # (_log_trade_open(), from the real market-wide regime that
                # gated eligibility) -- this used to overwrite it here with a
                # fabricated per-stock ATR%-only approximation computed at
                # EXIT time, completely different from (and unrelated to) the
                # actual regime classification used everywhere else in the
                # system. Deliberately absent from `updates` now so exit
                # never touches the entry-time value.
                "total_slippage_pts": round(total_slippage_pts, 4) if total_slippage_pts is not None else None,
                "slippage":           round(total_slippage_pts, 4) if total_slippage_pts is not None else None,
            }
            # Added 2026-08-21 (external review, round 2 -- sections 22-23):
            # only overwrite the entry-time-seeded 0.0 defaults when the
            # caller actually tracked these (single-leg exits) -- None means
            # "not applicable to this structure_type," left untouched.
            if underlying_mfe_pct is not None:
                updates["underlying_mfe_pct"] = round(underlying_mfe_pct, 4)
            if underlying_mae_pct is not None:
                updates["underlying_mae_pct"] = round(underlying_mae_pct, 4)
            if option_mfe_pct is not None:
                updates["option_mfe_pct"] = round(option_mfe_pct, 4)
            if option_mae_pct is not None:
                updates["option_mae_pct"] = round(option_mae_pct, 4)
            if wing_failed is not None:
                updates["wing_failed"] = wing_failed
            await repo.update(row, updates)
        except Exception as e:
            logger.error(f"TradeJournal close log failed: {e}")

    # ── IV / VIX helpers ──────────────────────────────────────────────────────

    async def _check_multi_leg_liquidity(self, strategy, label: str, contracts: List[str]) -> bool:
        """
        Bid-ask-spread liquidity check for multi-leg entries (credit_spread_v1/
        iron_condor_v1) -- mirrors _process_signal()'s option_quality_check
        (2026-09-16, "Trade Quality Layer" v1) for single-leg entries, which
        this never had despite placing the exact same kind of real LIMIT
        order against real option contracts.

        Added 2026-10-01 after tracing two real catastrophic single-leg
        losses to this exact gap: KAYNES (ema_crossover_v1, -67.2% in 38
        minutes while the underlying moved -0.13%) and IDEA (momentum_v1, a
        stop-loss DECIDED at -18.6% that actually FILLED at -45.7%) both
        happened on thin, wide-bid-ask-spread contracts, both BEFORE
        option_quality_check existed (2026-09-16) -- confirmed via git
        history, both trades predate that commit by weeks. The filter closed
        this gap for single-leg entries, but credit_spread_v1/iron_condor_v1
        never got the equivalent protection, despite being just as exposed:
        a wide spread on even one leg of a multi-leg structure means a LIMIT
        order at the quoted price either won't fill or fills far from the
        price the credit/margin calculation was based on.

        Returns True if every contract's spread is within tolerance (or the
        check is disabled/unmeasurable -- same fail-OPEN-when-unmeasurable,
        fail-CLOSED-when-too-wide convention as the single-leg version, see
        get_option_quality_metrics()'s docstring), False on the first
        contract whose spread is confirmed too wide.
        """
        if not getattr(strategy, "option_quality_check", True):
            return True
        from src.market_data.option_chain import get_option_quality_metrics
        kite = getattr(self, "_kite", None)
        for contract in contracts:
            quality = await get_option_quality_metrics(contract, kite)
            spread_pct = quality.get("spread_pct") if quality else None
            if spread_pct is not None and spread_pct > self._OPTION_MAX_SPREAD_PCT:
                logger.info(
                    f"[{label}] skipped — {contract} bid-ask spread {spread_pct:.2f}% > "
                    f"{self._OPTION_MAX_SPREAD_PCT}% (illiquid contract, LIMIT order "
                    "unlikely to fill near the quoted price)."
                )
                self._last_gate_rejection = {
                    "gate": "option_quality_passed", "value": spread_pct,
                    "threshold": self._OPTION_MAX_SPREAD_PCT, "reason": "OPTION_SPREAD_TOO_WIDE",
                }
                return False
        return True

    async def _check_available_margin(self, required: float) -> bool:
        """
        Verify enough margin exists before placing a multi-leg structure.
        Both call sites (_process_credit_spread / _process_iron_condor) are
        ENTRY paths only -- this is never called on an exit, so failing
        closed here can never block a position from being closed.

        Paper mode: simulates margin by computing total locked margin across all
        active spreads/condors (max-loss per structure = spread_width × lot_size)
        and subtracting from initial_capital. Prevents paper account from opening
        unlimited structures beyond what real margin would allow.

        Live mode: queries kite.margins() — fails CLOSED on API error. Margin is
        one of the few things the broker is the sole authoritative source for;
        assuming "enough margin" on an API failure risks a real rejected/partial
        order at the exchange. Fixed 2026-08-14 (external review): this used to
        fail OPEN ("Allowing trade") on any margins() exception -- but the
        original justification ("never blocks a legitimate exit") doesn't apply
        to either actual call site, both of which are entries, not exits.
        """
        if self.mode == TradingMode.LIVE and self._kite:
            try:
                loop = asyncio.get_running_loop()
                margins   = await loop.run_in_executor(None, self._kite.margins)
                available = float(margins.get("equity", {}).get("net", 0))
                if available < required:
                    logger.warning(
                        f"Margin check: available Rs{available:,.0f} < "
                        f"required Rs{required:,.0f}"
                    )
                    return False
                return True
            except Exception as e:
                logger.error(f"Margin check API call failed: {e}. Blocking entry (fail-closed).")
                return False

        # ── Paper mode: simulate margin from active structures ────────────────
        # Fixed 2026-08-14 (external review): "initial_capital" (lowercase) was
        # never a real attribute on Settings -- case_sensitive=True in
        # src/core/config.py means only "INITIAL_CAPITAL" exists, so this
        # getattr() silently missed every time and always fell back to the
        # hardcoded 300_000 default regardless of the actual configured value.
        #
        # Fixed 2026-08-20 (deep review): this still used the STATIC
        # INITIAL_CAPITAL constant rather than the broker's own live-tracked
        # balance, so the check never reflected realized losses/fees --
        # self.broker.balance is what the engine itself already treats as
        # authoritative paper capital elsewhere (_reconcile_paper_broker_balance:
        # INITIAL_CAPITAL + total_realized - deployed_cash). After a losing
        # stretch this used to keep approving entries against a phantom
        # capital figure the real paper account could no longer support.
        capital = float(getattr(getattr(self, "broker", None), "balance", None) or getattr(settings, "INITIAL_CAPITAL", 300_000))
        locked = 0.0
        for s in self._active_spreads.values():
            wing = abs(s.get("short_strike", 0) - s.get("long_strike", 0))
            locked += wing * s.get("lot_size", 1)
        for c in self._active_condors.values():
            put_wing  = abs(c.get("put_short_strike",  0) - c.get("put_long_strike",  0))
            call_wing = abs(c.get("call_short_strike", 0) - c.get("call_long_strike", 0))
            locked += max(put_wing, call_wing) * c.get("lot_size", 1)

        available = capital - locked
        if available < required:
            logger.warning(
                f"Paper margin check: capital Rs{capital:,.0f} - locked Rs{locked:,.0f} = "
                f"available Rs{available:,.0f} < required Rs{required:,.0f}"
            )
            return False
        return True

    async def _maybe_refresh_nifty_regime_inputs(self) -> None:
        """
        Lazily refresh market:nifty_regime_inputs (real NIFTY 50 ATR%/EMA-
        spread% -- see regime_detector.refresh_nifty_regime_inputs()) only
        when the cache has expired, same "check first, refresh on miss"
        pattern _get_cached_vix() already uses for VIX (that one leans on
        get_india_vix()'s own cache check; this one checks explicitly since
        refresh_nifty_regime_inputs() has no free-standing read-only getter
        of its own). Avoids a kite.historical_data() call every single
        1-minute signal cycle for a value that's still valid for
        refresh_nifty_regime_inputs()'s own 180s Redis TTL.
        """
        redis = getattr(self, "_redis", None)
        if not redis or not self._kite or not self._nifty_instrument_token:
            return
        from src.market_data.regime_detector import (
            refresh_nifty_regime_inputs, REDIS_NIFTY_REGIME_INPUTS_KEY,
        )
        cached = await redis.get(REDIS_NIFTY_REGIME_INPUTS_KEY)
        if cached:
            return
        await refresh_nifty_regime_inputs(self._kite, redis, self._nifty_instrument_token)

    async def _get_cached_vix(self) -> Optional[float]:
        from src.market_data.option_chain import get_india_vix, fetch_and_cache_vix
        redis = getattr(self, "_redis", None)
        if not redis:
            return None
        vix = await get_india_vix(redis)
        if vix is None and self._kite:
            vix = await fetch_and_cache_vix(self._kite, redis)
        return vix

    async def _get_iv_rank(
        self, symbol: str, underlying_price: float, atr: float, dte: int,
        live_sigma: Optional[float] = None,
    ) -> Optional[float]:
        """
        live_sigma: real market-implied volatility (ATM CE/PE average, from
        _get_live_sigma()) -- when provided, this is what's fed into the IV
        history/rank, since that's what "IV Rank" is actually supposed to
        measure: how rich the OPTION premium is relative to its own recent
        history. Fixed 2026-08-21 (deep review): without it, this fed
        ATR-derived HISTORICAL/REALIZED volatility of the underlying into a
        gate (iv_rank_allows_selling(), credit_spread_v1/iron_condor_v1's
        premium-selling check) that never once touched a real option price
        -- a realized-vol-percentile gate mislabeled and used as an
        IV-richness gate, which could block a genuinely rich-premium entry
        (elevated market IV, moderate ATR) or wrongly allow one (ATR spiked
        without options actually getting richer). Falls back to the
        ATR-derived proxy only when no live sigma is available (e.g. paper
        mode / pre-login), same degraded behavior as before this fix.
        """
        from src.market_data.option_chain import (
            atr_to_annualised_vol, update_iv_history, get_iv_rank
        )
        redis = getattr(self, "_redis", None)
        if not redis:
            return None
        try:
            sigma = live_sigma if live_sigma and live_sigma > 0 else atr_to_annualised_vol(atr * _5MIN_ATR_SCALE, underlying_price)
            await update_iv_history(symbol, sigma, redis)
            return await get_iv_rank(symbol, redis)
        except Exception:
            return None

    async def _get_live_sigma(
        self,
        symbol: str,
        underlying_price: float,
        dte: int,
        interval: int,
        expiry,
        atr_sigma: float,
    ) -> float:
        """
        Fetch live implied vol from ATM option prices for delta-based strike selection.

        Averages CE and PE ATM implied vols to cancel out put-call parity skew.
        Falls back to ATR-derived sigma if kite is unavailable (paper mode) or
        the quote fetch fails for any reason.
        """
        from src.market_data.option_chain import get_option_quote, implied_vol as _iv

        kite  = getattr(self, "_kite",  None)
        redis = getattr(self, "_redis", None)
        if kite is None:
            return atr_sigma  # paper mode or pre-login — use ATR sigma

        try:
            atm   = round(underlying_price / interval) * interval
            T     = max(dte, 1) / 365.0
            # Fixed 2026-08-14: this unpacked _resolve_contract()'s result
            # directly, the one pair of call sites in the file that was
            # missed when _resolve_contract() was made fail-closed (returns
            # None on a cache miss instead of a computed guess). The
            # resulting TypeError was already harmless -- caught by this
            # function's own broad except below, falling back to atr_sigma
            # -- but only at DEBUG level with a generic "cannot unpack"
            # message, masking the real cause (same cache-miss condition
            # every other call site logs at WARNING) behind what looked
            # like an ordinary quote-fetch failure. This is a volatility
            # ESTIMATE refinement, not a final trade decision, so it stays
            # fail-open to atr_sigma on purpose -- just loudly now.
            ce_resolved = await self._resolve_contract(symbol, expiry, atm, "CE")
            pe_resolved = await self._resolve_contract(symbol, expiry, atm, "PE")
            if ce_resolved is None or pe_resolved is None:
                logger.warning(
                    f"[LiveIV] {symbol}: no verified real contract for the ATM strike -- "
                    "falling back to ATR sigma for delta-based strike selection."
                )
                return atr_sigma
            _, ce_c = ce_resolved
            _, pe_c = pe_resolved
            ce_p  = await get_option_quote(ce_c, kite, redis)
            pe_p  = await get_option_quote(pe_c, kite, redis)

            ivs: list = []
            if ce_p and ce_p > 0:
                iv = _iv(ce_p, underlying_price, atm, T, "CE")
                if iv and 0.05 <= iv <= 3.0:
                    ivs.append(iv)
            if pe_p and pe_p > 0:
                iv = _iv(pe_p, underlying_price, atm, T, "PE")
                if iv and 0.05 <= iv <= 3.0:
                    ivs.append(iv)

            if ivs:
                live_iv = sum(ivs) / len(ivs)
                logger.debug(
                    f"[LiveIV] {symbol}: ATM IV={live_iv:.1%} "
                    f"(ATR HV={atr_sigma:.1%}, ratio={live_iv/atr_sigma:.2f})"
                )
                return live_iv

        except Exception as exc:
            logger.debug(f"[LiveIV] {symbol}: fallback to ATR sigma — {exc}")

        return atr_sigma

    # ── Misc helpers ──────────────────────────────────────────────────────────

    def _get_underlying_from_contract(self, contract: str) -> Optional[str]:
        for sym in _FNO_SYMBOLS_BY_LEN:
            if contract.startswith(sym):
                return sym
        return None

    async def _has_open_option(self, underlying: str, option_type: str) -> bool:
        positions = await self._safe_get_positions()
        return any(
            p.get("quantity", 0) > 0
            and p.get("symbol", "").startswith(underlying)
            and p.get("symbol", "").endswith(option_type)
            for p in positions
        )

    async def _refresh_risk_state(self, positions: List[Dict]) -> None:
        # Fixed 2026-08-20 (deep review): realized/unrealized P&L used to be
        # read from positions[i]['realized_pnl']/['unrealized_pnl'] -- keys
        # neither broker ever populates (ZerodhaBroker passes through Kite's
        # raw dict verbatim, whose real fields are 'realised'/'unrealised'/
        # 'pnl'; PaperBroker's positions only ever carry symbol/quantity/
        # avg_price). daily_realized_pnl was therefore silently always 0.0 in
        # BOTH modes, regardless of real losses -- the daily-loss kill switch
        # (risk_manager.py's total_daily_pnl check) never actually saw a loss.
        # trade_journal is the one source that's correct in both modes: every
        # close (single-leg or multi-leg) writes its real fill-based pnl there
        # via _log_trade_close, same pattern already used by send_daily_report().
        realized = await self._todays_realized_pnl()

        # Unrealized P&L: previously only summed _active_spreads/_active_condors,
        # so open single-leg (ema_crossover_v1/momentum_v1) positions contributed
        # nothing. Compute directly from the real broker position list instead --
        # it already covers every open leg, single- and multi-leg alike.
        redis = getattr(self, "_redis", None)
        unrealized = await self._compute_engine_unrealized_pnl(redis, positions) if redis else 0.0

        self.risk_manager.update_state(positions, realized, unrealized)

    async def _todays_realized_pnl(self) -> float:
        """Sum of trade_journal.pnl for every position closed today -- the
        authoritative realized-P&L source in both paper and live mode."""
        try:
            from datetime import date as _date, datetime as _datetime
            from src.database.connection import AsyncSessionLocal
            from src.database.models.trade_journal import TradeJournal
            from sqlalchemy import select as _select, func as _func
            today = _date.today()
            today_start = _datetime(today.year, today.month, today.day, 0, 0, 0)
            async with AsyncSessionLocal() as session:
                result = await session.execute(
                    _select(_func.sum(TradeJournal.pnl)).where(
                        TradeJournal.exit_time.isnot(None),
                        TradeJournal.exit_time >= today_start,
                    )
                )
                total = result.scalar()
                return float(total) if total is not None else 0.0
        except Exception as exc:
            logger.error(f"Failed to read today's realized P&L from trade_journal: {exc}")
            return 0.0

    async def _compute_engine_unrealized_pnl(self, redis, positions: List[Dict]) -> float:
        """Sum unrealized PnL across every open broker position (single-leg
        and every multi-leg's individual legs alike) using the Redis option
        price cache -- neither broker's own position dict carries a usable
        running P&L figure (see _refresh_risk_state's fix note above)."""
        if not redis:
            return 0.0

        async def _get_price(contract: str) -> float:
            if not contract:
                return 0.0
            try:
                v = await redis.get(f"optltp:{contract}")
                if v:
                    return float(v)
                v = await redis.get(f"optq:{contract}")
                if v:
                    return float(v)
            except Exception:
                pass
            return 0.0

        total = 0.0
        for pos in positions:
            qty = pos.get("quantity", 0)
            if not qty:
                continue
            avg_price = float(pos.get("avg_price") or 0)
            if avg_price <= 0:
                continue
            cur = await _get_price(pos.get("symbol", ""))
            if cur > 0:
                total += (cur - avg_price) * qty

        return total

    async def _safe_get_positions(self) -> List[Dict[str, Any]]:
        try:
            positions = await self.broker.get_positions()
            self._broker_position_state_known = True
            self._position_fetch_stats["success"] += 1
            return positions
        except Exception as exc:
            logger.error(f"Failed to fetch positions: {exc}")
            # Fixed 2026-08-14 (external review): do NOT let callers conflate
            # this with "broker confirmed zero positions" -- see the flag's
            # docstring in __init__. The empty list below is still returned
            # (existing exit/risk-state callers already tolerate it and a
            # broader change to their behavior is out of scope here), but
            # run_signal_cycle() checks this flag separately to block new
            # entries specifically.
            self._broker_position_state_known = False
            self._position_fetch_stats["failure"] += 1
            return []

    def get_position_fetch_stats(self) -> Dict[str, int]:
        """Cumulative (since process start) counts of _safe_get_positions()
        outcomes -- see self._position_fetch_stats' docstring in __init__
        for why this exists."""
        return dict(self._position_fetch_stats)

    async def _market_data_snapshot_is_stale(self) -> bool:
        """
        True if new entries should be skipped this cycle because
        market:universe_health (LTPPoller's per-cycle completion marker,
        see its poll_seq/poll_epoch fields) is missing, unreadable, or
        older than _MARKET_DATA_SNAPSHOT_MAX_AGE_SECONDS -- 2026-09-16
        (external review round 2, "LTP -> signal-cycle dependency
        ordering"): LTPPoller and this engine run on independent scheduler
        timers with no hard dependency between them, so a fully-stalled
        poller could otherwise go undetected at the CYCLE level until
        enough individual symbols aged past _get_market_data()'s own
        per-symbol 90s check.

        Deliberately a STALENESS check only, not a strict "poll_seq must be
        newer than the last one this engine processed" gate. The two run on
        independent ~60s timers with no phase lock; requiring a strictly
        newer poll_seq every single signal cycle would false-positive block
        entries whenever poll() completes even slightly slower than the
        signal cycle for one tick, for no real safety benefit over the
        staleness check alone (which already catches genuinely stalled data
        -- the actual failure mode this guards against).

        No redis wired at all fails OPEN here (matches
        _get_active_symbols()'s existing "no redis -> fall back gracefully"
        convention) -- a missing/unreadable/stale market:universe_health
        KEY fails CLOSED (matches this codebase's convention for
        entry-blocking data that's expected to exist, e.g. RS/RVOL/MTF).
        """
        redis = getattr(self, "_redis", None)
        if not redis:
            return False
        try:
            raw = await redis.get("market:universe_health")
        except Exception as exc:
            logger.warning(f"Market-data snapshot check failed ({exc}) — failing closed on new entries this cycle.")
            return True
        if not raw:
            logger.warning("Market-data snapshot (market:universe_health) not yet published — failing closed on new entries this cycle.")
            return True
        try:
            health = json.loads(raw)
            poll_epoch = health.get("poll_epoch")
            if poll_epoch is None:
                # Older/degenerate payload without poll_epoch -- don't block
                # on missing instrumentation itself.
                return False
            age = time.time() - float(poll_epoch)
            if age > self._MARKET_DATA_SNAPSHOT_MAX_AGE_SECONDS:
                logger.warning(
                    f"Market-data snapshot is {age:.0f}s old "
                    f"(> {self._MARKET_DATA_SNAPSHOT_MAX_AGE_SECONDS}s) -- "
                    "LTPPoller may have stalled. Failing closed on new entries this cycle."
                )
                return True
        except Exception as exc:
            logger.warning(f"Market-data snapshot unreadable ({exc}) — failing closed on new entries this cycle.")
            return True
        return False

    # Market data is considered stale if older than this many seconds.
    # Prevents entries when the LTP poller has fallen behind (e.g., Zerodha API lag).
    _MARKET_DATA_MAX_AGE_SECONDS = 90

    # Fixed 2026-09-16 (external review round 2, "LTP -> signal-cycle
    # dependency ordering"): coarser, poll-CYCLE-level companion to
    # _MARKET_DATA_MAX_AGE_SECONDS above (which already checks each
    # individual symbol's own tick timestamp on every read) -- this one
    # checks whether the LTPPoller cycle AS A WHOLE completed recently, so
    # a fully-stalled poller is caught even faster/more visibly than
    # waiting for enough individual symbols to age past 90s. 75s matches
    # the external review's suggested threshold (poll runs every 60s).
    _MARKET_DATA_SNAPSHOT_MAX_AGE_SECONDS = 75

    # RejectedSignalOutcome forward-price checkpoints (2026-09-16, "Trade
    # Quality Layer" v1 of 3) -- minutes after rejection at which
    # _backfill_rejected_outcomes() snapshots the underlying's close.
    _REJECTED_OUTCOME_OFFSETS_MIN = (5, 15, 30, 60)
    # Rows older than this are marked complete regardless of gaps, so a
    # symbol whose live tick briefly dropped out during the tracking window
    # doesn't get scanned forever.
    _REJECTED_OUTCOME_GIVE_UP_MIN = 75

    # Option-quality filter (2026-09-16, "Trade Quality Layer" v1 of 3) --
    # reject a resolved contract whose live bid-ask spread, as a % of mid,
    # exceeds this. A wide spread means the entry's LIMIT order either won't
    # fill or fills far from option_p, independent of whether the underlying
    # direction call was correct.
    #
    # EXPERIMENT (2026-10-08, explicit user instruction): raised 8.0 -> 40.0
    # to stop blocking entries on bid-ask spread width, to see trades across
    # all strategies and review losses case-by-case -- this is the exact gap
    # behind the KAYNES/IDEA catastrophic single-leg losses this check was
    # built to close (see 33fc3e8/e20059b), so expect illiquid-contract
    # losses to reappear while this is loosened. The real-quote requirement
    # in _resolve_lot_and_contract() etc. (fail closed when NO quote exists
    # at all) is UNCHANGED -- that's data integrity, not a risk-tolerance
    # threshold, and loosening it would fabricate prices instead of just
    # tolerating worse real ones.
    #
    # EXPERIMENT (2026-10-09, explicit user instruction): raised further,
    # 40.0 -> 150.0. After cefdf9a's expiry-snap fix unblocked contract
    # resolution, every single credit_spread_v1/iron_condor_v1 candidate
    # that cycle was a next-month (far-dated) contract with genuinely thin
    # liquidity -- observed spreads 44.6%-113.5% (ONGC, HDFCBANK,
    # BHARTIARTL, ICICIBANK, GRASIM, AXISBANK, COALINDIA), all above the
    # 40.0 ceiling. Raised with margin above the worst observed case so
    # today's actual candidates aren't still screened out by this gate.
    # EXPERIMENT (2026-10-16, explicit user instruction: "we want trades in
    # iron_condor... what more can we do?"): raised 150.0 -> 200.0 to clear
    # LICI (observed 193.22%) and PIDILITIND (152.11%-158.97%), both
    # repeat-rejected iron_condor_v1 candidates. NOTE: this constant is
    # shared across ALL 4 strategies (single-leg entries at this file's
    # ~3670, multi-leg at ~6928) -- ema_crossover_v1/momentum_v1's own
    # option-liquidity gate loosens by the same amount, even though neither
    # was asked for and both are currently the worse-performing strategies.
    # Restore 8.0 (all three raises) after reviewing case-by-case losses --
    # expect this specifically to reproduce illiquid-fill losses, that's
    # the known tradeoff of loosening it this far.
    _OPTION_MAX_SPREAD_PCT = 200.0

    async def _get_market_data(self, symbol: str) -> Optional[Dict[str, Any]]:
        redis = getattr(self, "_redis", None)
        if not redis:
            return None
        try:
            raw = await redis.get(f"{REDIS_TICK_PREFIX}{symbol}")
            if not raw:
                return None
            data = json.loads(raw)
            # Stale data circuit breaker: reject data older than 90 seconds.
            # Fixed 2026-08-14 (external review): missing/malformed/unparseable/
            # future timestamps used to either skip the check entirely (missing)
            # or get caught and silently let the data through anyway (malformed)
            # -- treat every one of those as DATA UNKNOWN rather than usable.
            ts_str = data.get("timestamp")
            if not ts_str:
                logger.warning(f"Market data for {symbol} has no timestamp — treating as invalid, skipping.")
                return None
            try:
                from datetime import datetime as _dt, timezone as _tz
                ts = _dt.fromisoformat(ts_str)
                if ts.tzinfo is None:
                    # LTPPoller stores naive local-time (IST). Compare against
                    # naive local-time now() — do NOT mix with UTC-aware now().
                    age = (_dt.now() - ts).total_seconds()
                else:
                    age = (_dt.now(_tz.utc) - ts).total_seconds()
            except Exception as exc:
                logger.warning(f"Market data for {symbol} has an unparseable timestamp ({ts_str!r}: {exc}) — treating as invalid, skipping.")
                return None
            # Small grace window for inter-container clock drift -- beyond that,
            # a timestamp from the future indicates a corrupted/misconfigured
            # clock somewhere, not genuinely fresh data.
            if age < -5:
                logger.warning(f"Market data for {symbol} has a future timestamp ({ts_str}, {-age:.0f}s ahead) — treating as invalid, skipping.")
                return None
            if age > self._MARKET_DATA_MAX_AGE_SECONDS:
                logger.warning(
                    f"Stale market data for {symbol}: {age:.0f}s old "
                    f"(limit {self._MARKET_DATA_MAX_AGE_SECONDS}s) — skipping."
                )
                return None
            return data
        except Exception as exc:
            logger.error(f"Redis read [{symbol}]: {exc}")
            return None

    async def _get_lot_size(self, symbol: str) -> Optional[int]:
        """
        Real lot size from Redis (populated daily by zerodha_auto_auth.py's
        "Lot sizes cached for 41 F&O symbols" step, right after the 08:30
        token refresh) -- or None if that's not available.

        Fixed 2026-08-14: used to fall back to the static FNO_LOT_SIZES
        table on any cache miss. That table's own comment already
        documents the exact danger this caused: 36/39 symbols were once
        found wrong there (KOTAKBANK 400 vs real 2000), masked under normal
        operation by this same Redis cache -- but on any day the daily
        auth job fails or is delayed, the system would silently submit
        wildly wrong order quantities right as things are already going
        wrong. Fail-closed instead: no verified real lot size, no trade.
        Callers must treat None as "skip this entry," not substitute the
        static table themselves.
        """
        redis = getattr(self, "_redis", None)
        if redis:
            try:
                val = await redis.get(f"{REDIS_LOT_SIZE_PREFIX}{symbol}")
                if val:
                    return int(val)
            except Exception:
                pass
        return None

    async def _resolve_contract(
        self, symbol: str, expiry: datetime, candidate_strike: float, option_type: str,
    ) -> Optional[Tuple[float, str]]:
        """
        Resolve a candidate strike (from get_atm_strike()/find_delta_strike()'s
        interval-based arithmetic) to a real, listed Zerodha contract.
        Validates/corrects against the daily-refreshed real-contract cache
        (see option_chain.get_real_contract()) -- our own expiry-date
        rollover and strike-interval formulas have no live cross-check
        otherwise, the same root-cause shape as the FNO_LOT_SIZES/
        FNO_STRIKE_INTERVALS tables that WERE found wrong for 36/39 and 27/39
        symbols earlier this project.

        Returns (strike_to_use, tradingsymbol) -- strike_to_use equals
        candidate_strike unless the cache had to snap to a different, actually-
        listed strike, in which case ALL downstream math (width, credit, R/R)
        must use the returned strike, not the original candidate, to stay
        consistent with the contract actually being traded.

        Fixed 2026-08-14: used to fall back to build_option_symbol()'s
        purely computed formula whenever the real-contract cache was
        unavailable -- fail-OPEN, silently trading a guessed symbol/strike
        that might not even be listed. For a live order this is exactly
        backwards: "no valid contract metadata" should block the trade,
        not substitute a guess for it (this project has already found the
        computed formula wrong for 27/39 symbols once). Returns None when
        the cache can't verify the contract -- every entry-path caller
        must skip the entry on None, not fall back to a computed symbol
        itself. Exit paths are unaffected: they never call this, they
        reuse the contract string already recorded at entry.
        """
        from src.market_data.option_chain import get_real_contract
        real = await get_real_contract(symbol, expiry, candidate_strike, option_type, getattr(self, "_redis", None))
        if real:
            return real[1], real[0]
        return None

    async def _get_strike_interval(self, symbol: str, expiry: datetime) -> float:
        """
        Real NSE strike interval for (symbol, expiry), derived from the same
        real-contract cache _resolve_contract() validates against -- falls
        back to the static FNO_STRIKE_INTERVALS table on a cache miss.

        Intentionally fail-OPEN to the static table here (unlike
        _resolve_contract()/_get_lot_size(), which fail closed): this feeds a
        CANDIDATE strike into find_delta_strike()/get_atm_strike(), which
        still gets validated/snapped to an actually-listed strike by
        _resolve_contract() downstream before any order is placed -- same
        "estimate refinement, not the final trade decision" reasoning as
        _get_live_sigma()'s fail-open to ATR sigma.
        """
        from src.core.constants import FNO_STRIKE_INTERVALS
        from src.market_data.option_chain import get_real_strike_interval
        real_interval = await get_real_strike_interval(symbol, expiry, getattr(self, "_redis", None))
        if real_interval is not None:
            return real_interval
        return FNO_STRIKE_INTERVALS.get(symbol, 50)

    async def _get_pool_union(self, redis, key_a: str, key_b: str) -> List[str]:
        """Deduped union of two candidate-pool keys, preserving each side's
        own internal ranking order (bull candidates first, then bear).
        Empty if BOTH sides are empty/absent -- caller decides the fallback."""
        out: List[str] = []
        for key in (key_a, key_b):
            raw = await redis.get(key)
            if raw:
                for sym in json.loads(raw):
                    if sym not in out:
                        out.append(sym)
        return out

    async def _get_active_symbols(self, strategy=None) -> List[str]:
        redis = getattr(self, "_redis", None)
        if redis:
            class_name = strategy.__class__.__name__ if strategy else ""
            try:
                if class_name == "CreditSpreadStrategy":
                    raw = await redis.get(REDIS_TOP_SYMBOLS_CREDIT_SPREAD)
                    if raw:
                        return json.loads(raw)
                elif class_name == "IronCondorStrategy":
                    raw = await redis.get(REDIS_TOP_SYMBOLS_IRON_CONDOR)
                    if raw:
                        return json.loads(raw)
                elif class_name == "MomentumStrategy":
                    # Fixed 2026-09-15 (external review, "separate bull/bear
                    # candidate pools"): union of both sides' own full top-N
                    # -- a day dominated by one direction can no longer have
                    # its candidates crowded out of a single shared top-N by
                    # unrelated noise on the other side.
                    symbols = await self._get_pool_union(
                        redis, REDIS_TOP_SYMBOLS_MOMENTUM_BULL, REDIS_TOP_SYMBOLS_MOMENTUM_BEAR,
                    )
                    if symbols:
                        return symbols
                else:
                    symbols = await self._get_pool_union(
                        redis, REDIS_TOP_SYMBOLS_EMA_BULL, REDIS_TOP_SYMBOLS_EMA_BEAR,
                    )
                    if symbols:
                        return symbols
            except Exception:
                pass
        return self._symbols

    async def _notify(self, message: str) -> None:
        if self.notifier:
            try:
                await self.notifier.send(message)
            except Exception as exc:
                logger.error(f"Notify failed: {exc}")

    async def _refresh_event_calendar(self) -> None:
        """Auto-refresh earnings/event calendar from NSE (runs every Monday at open)."""
        try:
            from src.market_data.calendar_refresh import refresh_calendar
            redis = getattr(self, "_redis", None)
            ok = await refresh_calendar(redis)
            if ok:
                logger.info("[EventCalendar] Weekly calendar refresh complete")
            else:
                logger.warning("[EventCalendar] Weekly refresh returned empty — keeping existing calendar")
        except Exception as exc:
            logger.error(f"[EventCalendar] Weekly refresh failed: {exc}")

    async def _refresh_iv_history_for_universe(self) -> None:
        """
        Daily job (scheduled 15:20 IST Mon-Fri, see schedule_trading_jobs()):
        seed/refresh IV history for every symbol in the tracked universe via
        _get_iv_rank()'s ATR-sigma fallback, independent of any strategy's
        VIX>=12 gate.

        Fixed 2026-09-25 (live incident: 5 straight trading days of zero
        credit_spread_v1/iron_condor_v1 trades). update_iv_history() was
        previously only ever reached from deep inside _process_credit_spread()/
        _process_iron_condor(), both gated behind VIX>=12
        (vix_allows_selling()). During a multi-day LOW_VOL stretch (VIX<12,
        confirmed live 09-21 through 09-24), IV history for most of the
        132-symbol universe never advanced. The moment VIX crossed back
        above 12 and both strategies regime-reactivated (09-24 afternoon),
        get_iv_rank()'s own <20-day fail-closed check (its 2026-09-18 fix)
        then blocked nearly every real candidate anyway -- confirmed live
        09-25: BHARTIARTL sat at 19/20 accumulated entries, JIOFIN at 2,
        BEL at 4 with multi-week gaps. Reactivating the STRATEGY doesn't
        mean its DATA is ready -- every LOW_VOL stretch was silently
        resetting this clock for the whole universe. This job guarantees at
        least one entry per symbol per day regardless of regime/VIX, so a
        reactivation is never starting from a near-empty history again.

        Deliberately uses the ATR-derived sigma fallback (no live_sigma
        passed) rather than a live option-quote fetch for all ~130 symbols
        -- this is a once-daily floor-fill, not a trading-decision-quality
        signal. The real VIX-gated path still overwrites today's entry with
        the higher-quality live_sigma reading (update_iv_history()'s
        same-day overwrite) whenever a symbol actually clears that gate the
        same day.
        """
        symbols = list(self._symbols)
        seeded, skipped, failed = 0, 0, 0
        for symbol in symbols:
            try:
                market_data = await self._get_market_data(symbol)
                if not market_data:
                    skipped += 1
                    continue
                price = market_data.get("close")
                atr14 = market_data.get("atr14")
                if not price or price <= 0 or not atr14:
                    skipped += 1
                    continue
                await self._get_iv_rank(symbol, price, atr14, dte=0)
                seeded += 1
            except Exception as exc:
                failed += 1
                logger.debug(f"[IVHistoryRefresh] {symbol} failed (non-critical): {exc}")
        logger.info(
            f"[IVHistoryRefresh] Seeded/refreshed IV history for {seeded}/{len(symbols)} "
            f"symbols ({skipped} skipped — no market data, {failed} failed)."
        )
