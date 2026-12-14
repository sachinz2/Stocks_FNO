"""
Minimum entry option premium floor (2026-12-14, live incident -- kill
switch tripped on "Max Daily Loss Reached").

Traced to a single IDEA entry at Rs0.79 premium (71,475-lot position, a
2-minute hold that still lost -Rs24,436). Checked the full trade history:
37 trades entered below Rs2 premium, across ALL FOUR strategies, sum to
-Rs2,48,238 -- over 30% of the system's entire lifetime realized loss.
Bucketed by entry price: <Rs1 averages -Rs6,748/trade, Rs1-2 averages
-Rs6,673/trade (5.3% win rate on 19 trades) -- both categorically worse
than every other band (Rs2-3 onward averages -Rs764 to -Rs1,983). Matches
PaperBroker's own fill-simulation bucketing (<=Rs1.00 options get up to
15% extra slippage, <=Rs0.30 up to 30%) -- a tiny absolute premium means a
tiny absolute price move is simultaneously a huge percentage move and
forces a correspondingly enormous lot quantity to reach normal position
sizing.

_process_credit_spread()/_process_iron_condor() behavioral coverage for
the single-leg path lives in test_trade_quality_layer_2026_09_16.py (that
harness already drives the real option-quote stage end to end). These two
have too deep a precondition chain to drive end-to-end with a mock --
source-inspection, same established convention as
test_gate_consolidation.py for these exact two methods.
"""
import inspect

from src.live_trading.live_trading_engine import LiveTradingEngine


def _block(src: str, anchor: str, window: int = 500) -> bool:
    idx = src.index(anchor)
    return "return" in src[idx: idx + window]


def test_min_entry_option_premium_constant_is_two_rupees():
    assert LiveTradingEngine._MIN_ENTRY_OPTION_PREMIUM == 2.0


def test_credit_spread_checks_the_short_leg_premium():
    src = inspect.getsource(LiveTradingEngine._process_credit_spread)
    assert _block(src, "short_p < self._MIN_ENTRY_OPTION_PREMIUM", window=600), (
        "credit_spread_v1 must block entry when the short leg premium is "
        "below the floor"
    )
    idx = src.index('"reason": "OPTION_PREMIUM_TOO_LOW"')
    assert "short_p" in src[idx - 200: idx]


def test_iron_condor_checks_both_short_leg_premiums():
    src = inspect.getsource(LiveTradingEngine._process_iron_condor)
    assert _block(
        src, "put_short_p < self._MIN_ENTRY_OPTION_PREMIUM or call_short_p < self._MIN_ENTRY_OPTION_PREMIUM",
        window=900,
    ), "iron_condor_v1 must block entry when EITHER short leg premium is below the floor"


def test_credit_spread_premium_check_runs_before_the_liquidity_check():
    # The floor check must short-circuit before the more expensive bid-ask
    # spread liquidity fetch -- no point fetching quality metrics for a
    # contract that's about to be rejected on price alone.
    src = inspect.getsource(LiveTradingEngine._process_credit_spread)
    idx_floor = src.index("short_p < self._MIN_ENTRY_OPTION_PREMIUM")
    idx_liquidity = src.index("_check_multi_leg_liquidity")
    assert idx_floor < idx_liquidity


def test_iron_condor_premium_check_runs_before_the_liquidity_check():
    src = inspect.getsource(LiveTradingEngine._process_iron_condor)
    idx_floor = src.index("put_short_p < self._MIN_ENTRY_OPTION_PREMIUM")
    idx_liquidity = src.index("_check_multi_leg_liquidity")
    assert idx_floor < idx_liquidity
