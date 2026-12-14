"""
credit_spread_v1 entry-cutoff tightened 14:30 -> 11:00 IST (2026-12-10, user
asked for data-driven ways to tilt credit_spread_v1 further toward
profitable).

Hour-of-day breakdown across all 37 lifetime trades: hour=9 (market-open
entries, 21 trades) is 85.7% win, +Rs84,209 alone; hour=10 (4 trades) is
also net positive. Every hour from 11 onward, combined, is a net LOSER (12
trades, -Rs27,006). Plausible mechanism: the pool scorer picks its best
candidate fresh each cycle, so the earliest cycles of the day get first pick
of the full day's opportunity set -- entries surviving into an
already-skimmed, later-cycle pool are structurally weaker, not a
time-of-day effect on the market itself.

Source-inspection style, same convention already established for
_process_credit_spread() (too deep a precondition chain to drive end-to-end
with a mock).
"""
import inspect

from src.live_trading.live_trading_engine import LiveTradingEngine


def test_cutoff_is_eleven_am_not_the_old_two_thirty_pm():
    src = inspect.getsource(LiveTradingEngine._process_credit_spread)
    idx = src.index("_ENTRY_CUTOFF_HOUR, _ENTRY_CUTOFF_MIN = 11, 0")
    assert "return" in src[idx: idx + 300]
    assert "_ENTRY_CUTOFF_HOUR, _ENTRY_CUTOFF_MIN = 14, 30" not in src[idx - 50: idx + 50]


def test_iron_condor_cutoff_is_untouched():
    # iron_condor_v1's hour-of-day data shows no equivalent "golden hour"
    # pattern (every hour is a net loser there) -- this fix is scoped to
    # credit_spread_v1 only, must not have been accidentally applied here.
    src = inspect.getsource(LiveTradingEngine._process_iron_condor)
    assert "_ENTRY_CUTOFF_HOUR, _ENTRY_CUTOFF_MIN = 14, 30" in src
