# Gate-Loosening Experiment Log (2026-10-08 → ongoing)

**Why this document exists:** starting 2026-10-08, every entry/signal gate
across all 4 strategies was deliberately loosened, on explicit user
instruction, to force trade volume across `ema_crossover_v1`, `momentum_v1`,
`credit_spread_v1`, and `iron_condor_v1` so there's enough real data to judge
each strategy on its own merits. Plan (user's own words, 2026-10-09): *"we
will do this for 1 more week, then we will start tightening the gates, based
on our observations and learnings from these trades."*

**⚠️ Update, same day:** the daily-loss circuit breaker has since been
**fully deactivated** (not just resized) through **2026-10-23** — see item
13. That's a bigger, separate risk step than the rest of this log; the
1-week plan above still stands for everything else.

This is the single source of truth for **every original value**, so
tightening back up later is a checklist, not an archaeology project. Each row
links to the commit that made the change — `git show <hash>` for the full
reasoning.

**Mode:** paper trading throughout (`TRADING_MODE=paper`). No real money at risk.

**Still untouched, on purpose** (see "What was deliberately NOT loosened" below)
— don't forget these exist when reviewing losses.

---

## Quick revert checklist

When it's time to tighten, each row below is independent — revert any subset,
in any order. Nothing here depends on anything else in this list. For each:
1. Edit the file back to the "Original" value.
2. Check whether a test was changed to match the loosened value (search the
   commit's diff for `tests/`) — revert that too, or the suite will fail for
   the opposite reason.
3. Run `python -m pytest tests/` and `python scripts/verify_invariants.py --repo .`
4. Deploy per the usual `git push` → server `git pull && docker compose restart api` flow.

The **expiry-snapping fix** (`cefdf9a`) is the one exception — that's a real
bug fix, not a loosened gate. Keep it regardless of what else gets reverted.

---

## 1. Regime gate (which strategies can run when)

| | |
|---|---|
| **File** | `src/market_data/regime_detector.py` — `REGIME_STRATEGY_MAP` |
| **Original** | `TRENDING: [EMA, SPREAD, MOMENTUM]`, `RANGE_BOUND: [CONDOR, SPREAD]`, `VOLATILE: [SPREAD, EMA]`, `LOW_VOL: []` |
| **Loosened to** | All 4 strategies listed under all 4 regimes |
| **Commit** | `be759a7` |
| **Revert note** | Original mapping is preserved verbatim as a commented-out `_DISABLED_ORIGINAL_MAP_FOR_REFERENCE_ONLY` dict right below the active one — copy it back in. |
| **Tests touched** | `test_regime_detector.py` — 3 design-decision tests `@pytest.mark.skip`'d (not deleted; un-skip after revert), 1 test (`test_regime_switching_still_pauses_a_regime_ineligible_strategy`) rewritten to monkeypatch its own reduced map so the pause *mechanism* stayed covered independent of this change — that rewrite is fine to leave permanently. |

## 2. VIX / IV-Rank thresholds (credit_spread_v1, iron_condor_v1 entry gate)

| | |
|---|---|
| **File** | `src/market_data/option_chain.py` — `vix_allows_selling()`, `iv_rank_allows_selling()` |
| **Original** | `vix >= 12.0`, `iv_rank >= 0.30` |
| **Loosened to** | `vix >= 0.0`, `iv_rank >= 0.0` |
| **Commit** | `be759a7` |
| **Also touched** | `src/risk/risk_manager.py` — defense-in-depth duplicate checks in `validate_trade()`, same 12.0→0.0 and 0.30→0.0 |
| **Tests touched** | `test_code_review_2026_08_28.py` (both threshold tests) |

## 3. Credit spread / iron condor ADX bands

| | | |
|---|---|---|
| **Strategy** | **Original** | **Final loosened value** |
| `credit_spread_v1` | 15–30 | 0–70 (two steps: `be759a7`→5-45, `8c3df8b`→0-70) |
| `iron_condor_v1` ceiling | 20 | 70 (two steps: `be759a7`→40, `8c3df8b`→70) |

- **File:** `src/live_trading/live_trading_engine.py`, `_process_credit_spread`/`_process_iron_condor`
- **Tests touched:** `test_gate_consolidation.py` (both ADX tests, updated each step)

## 4. Event calendar window (earnings/RBI blackout)

| | |
|---|---|
| **File** | `src/live_trading/live_trading_engine.py` — both `_process_credit_spread` and `_process_iron_condor` |
| **Original** | `days=5` |
| **Loosened to** | `days=0` (two steps: `be759a7`→1, `8c3df8b`→0) |
| **Note** | Even at `days=0`, a literal same-day event still blocks — this was never fully disabled, just shrunk. |

## 5. Credit spread / iron condor candidate-pool pre-filter (the "nothing ever enters the pool" bug... that turned out to be a gate, not a bug)

| | |
|---|---|
| **File** | `src/market_data/ltp_poller.py` — `_LOW_VOL_THRESHOLD`, `_FLAT_EMA_THRESHOLD` |
| **Original** | `1.2`, `0.1` |
| **Loosened to** | `5.0`, `1.0` |
| **Commit** | `9a97090` |
| **Also touched** | `src/api/main.py` — `credit_spread_v1`'s `low_vol_threshold` 1.2→5.0, `flat_threshold` **added explicitly** (was silently defaulting to 0.1) and set to **0.02** (lowered — credit_spread skips when *too flat*, opposite direction from iron_condor). `iron_condor_v1`'s `low_vol_threshold` 1.2→5.0, `flat_threshold` 0.1→**1.0** (raised — iron_condor skips when *too directional*). |
| **Important nuance** | `credit_spread_v1` and `iron_condor_v1` normally share one `flat_threshold` value as a deliberate market-partition boundary (see `credit_spread.py`'s own comment on this). That partition is **intentionally broken** right now — they now have different values (0.02 vs 1.0) so both can pull from overlapping candidates. When reverting, both should go back to the **same** shared value (0.1), not just back to "whatever each one says now." |
| **This was the single biggest unlock** — confirmed live: before this, `credit_spread_v1`/`iron_condor_v1`'s candidate pools were `EMPTY` every cycle, all day, both days — none of the other loosened gates downstream could matter if the pool never handed them a candidate at all. |

## 6. Credit spread / iron condor liquidity (bid-ask spread) gate

| | |
|---|---|
| **File** | `src/live_trading/live_trading_engine.py` — `_OPTION_MAX_SPREAD_PCT` (class constant, shared by ALL 4 strategies) |
| **Original** | `8.0` |
| **Loosened to** | `150.0` (three steps: `be759a7`→40.0, `8a4ebd8`→150.0) |
| **⚠️ This is the one flagged as highest-risk.** This is the exact mechanism behind the two confirmed catastrophic single-leg losses this session already root-caused and fixed once (KAYNES, IDEA — see commits `33fc3e8`/`e20059b` from before this experiment). Loosening it this far is a deliberate, explicit tradeoff the user made after being told this directly — **expect illiquid-fill losses to reproduce** while this is loosened. This is probably the single highest-priority item to revert first when tightening starts. |
| **Tests touched** | `test_multi_leg_liquidity_check_2026_10_01.py` (both tests), `test_trade_quality_layer_2026_09_16.py` (one test) — fixture `spread_pct` values bumped above whatever the current threshold was at each step. |

## 7. Credit spread / iron condor wing-credit risk/reward floor

| | |
|---|---|
| **File** | `src/live_trading/live_trading_engine.py` — `MIN_CREDIT_PCT_OF_WING` (credit_spread), `MIN_WING_CREDIT_PCT` (iron_condor, both wings) |
| **Original** | `0.20` (both) |
| **Loosened to** | `0.10` (both) — **deliberately a smaller cut** than everything else in this list; user explicitly asked to "loosen it a little bit," not aggressively. |
| **Commit** | `0def856` |

## 8. ema_crossover_v1 entry thresholds

| | | |
|---|---|---|
| **Parameter** | **Original** | **Loosened to** |
| `adx_entry_threshold` | 22 | 8 |
| `entry_min_gap_pct` | 0.001 | 0.0001 |

- **File:** `src/api/main.py`, `EMA_CROSSOVER` strategy config dict
- **Commit:** `be759a7`
- **Note:** exit-side thresholds (`ema_reversal_min_gap_pct`, `ema_reversal_confirm_bars`, `underlying_stop_atr_mult`, etc.) were deliberately **left alone** — only entry-side loosened, so exits still reflect realistic behavior for loss analysis.
- **Tests touched:** `test_ema_crossover_v1_redesign_2026_08_21.py`, `test_trade_review_fixes_2026_08_27.py` (2 tests)

## 9. momentum_v1 entry thresholds

| | | |
|---|---|---|
| **Parameter** | **Original** | **Loosened to** |
| `adx_entry_threshold` | 25 | 8 |
| `adx_exit_threshold` | 22 | 8 |
| `adx_rising_required` | `True` | `False` |
| `ema_slope_required` | `True` | `False` |
| `extension_atr_mult` | 2.5 | 6.0 |
| `vwap_extension_pct` | 2.5 | 6.0 |
| `rvol_entry_threshold` | 1.5 | 0.3 |
| `min_ema_spread_pct` | 0.30 | 0.05 |

- **File:** `src/api/main.py`, `MOMENTUM` strategy config dict
- **Commit:** `be759a7`
- **Tests touched:** `test_momentum_v1_redesign_2026_08_20.py`, `test_momentum_v1_redesign_round2_2026_08_21.py` (window-size only, no value change needed)

### 9b. Bonus bug found while loosening momentum_v1 (keep this fix regardless of the revert)

`momentum.py` never actually read `rvol_hard_gate`/`require_rs` from its
`parameters` dict — unlike `ema_crossover_v1`, which does. This meant
`momentum_v1` was silently running with **both as hard gates** (engine's
`getattr(..., True)` default) this entire time, a real asymmetry with
`ema_crossover_v1` that nobody had set on purpose.

- **File:** `src/strategies/momentum.py` — added `self.rvol_hard_gate = self.parameters.get("rvol_hard_gate", False)` and `self.require_rs = self.parameters.get("require_rs", False)` to `initialize()`.
- **Commit:** `be759a7`
- **Revert decision needed:** when tightening back up, decide explicitly whether `momentum_v1` *should* have these as hard gates (restore `True` defaults, or remove the lines entirely to go back to the old no-attribute behavior) or whether matching `ema_crossover_v1`'s convention (`False`, configurable) is actually the better permanent design. This is a real design question, not just an experiment value to snap back.
- **Tests touched:** `test_ema_crossover_v1_redesign_2026_08_21.py`, `test_third_review_2026_08_21.py` — both had a "guard against over-fixing" test asserting the OLD no-attribute behavior; both rewritten to assert the new explicit behavior instead of just bumping a number.

## 10. Shared intraday position concurrency cap

| | |
|---|---|
| **File** | `src/live_trading/live_trading_engine.py` — `_max_concurrent_intraday` default |
| **Original** | `2` |
| **Loosened to** | `6` |
| **Commit** | `028d018` |
| **Found live, not anticipated in advance:** this cap is **shared** across `ema_crossover_v1` and `momentum_v1` (both write into `_single_leg_journals`). `ema_crossover_v1` filled both slots almost immediately, which meant `momentum_v1` could never place a trade even after its own signal confirmed cleanly — not blocked by any signal-quality gate, just capacity. |

## 11. Per-strategy capital budget

| | |
|---|---|
| **File** | `src/risk/risk_manager.py` — `validate_trade()`, "5. Per-strategy capital allocation" |
| **Original** | `budget = self.initial_capital * STRATEGY_CAPITAL_ALLOCATION[strategy_name]` (a % of the capital-period-compounded base) |
| **Loosened to** | Flat `Rs 10,00,000` per strategy, regardless of `initial_capital` |
| **Commit** | `09bfd5f` |
| **Found live, not anticipated in advance:** `initial_capital` isn't the flat 3L constant — it's continuously updated by capital-period compounding. Cumulative paper losses had already compounded it down to ~Rs2,23,000, shrinking `momentum_v1`'s 20% share to just Rs44,681 and blocking every one of its confirmed signals that cycle — with **zero** `momentum_v1` positions even open at the time. The %-of-capital model couples "room to trade" to "how much was already lost," which is backwards for a data-gathering experiment. |
| **Revert note:** `STRATEGY_CAPITAL_ALLOCATION` itself (`src/core/constants.py` — 0.30/0.35/0.15/0.20 for the 4 strategies) was never touched; only the formula that *uses* it in `risk_manager.py` was swapped out. Revert by restoring the original formula line (kept as a comment in the diff). |
| **Tests touched:** `test_risk_manager.py` (2 tests) — fixture budgets changed from the percentage formula to the flat 10L figure. |
| **Reset (2026-10-15)** | Explicit user instruction: *"reset the available funds... there should be 1 lakh to trade each strategy."* Flat budget brought down from Rs10,00,000 to **Rs1,00,000** per strategy — still flat across all 4 strategies, not a revert to the original % formula. `_strategy_deployed` itself is pure in-memory state (cleared on `RiskManager.__init__`), so a normal `docker compose restart api` zeroes every strategy's deployed figure back to 0 against the new Rs1,00,000 ceiling — no DB/Redis state to touch. |
| **Tests touched (reset):** `test_risk_manager.py` (same 2 tests) — literal budget bumped from `1_000_000.0` to `100_000.0`. |

## 12. Daily-loss circuit breaker — threshold resize (SUPERSEDED, see item 13)

| | |
|---|---|
| **File** | `src/core/config.py` — `MAX_DAILY_LOSS_PCT`, **plus the server's `.env` file**, which had its own separate hardcoded `MAX_DAILY_LOSS_PCT=0.05` override that would have silently kept the old limit if left alone |
| **Original** | `0.05` (5% of capital) |
| **Loosened to, then reverted** | `0.20` (20%) in `a6be7e7`, same day — then **reverted back to `0.05`** in the same commit as item 13's full bypass, once that made the resize moot. Kept at the conservative default so the check resumes correctly once the item-13 bypass expires. |
| **Status: superseded by item 13 below, same day.** The kill switch trapped at least 2 trading days short with the 20% version still in place, and the user asked for something bigger. |

## 13. Daily-loss circuit breaker — fully deactivated for 2 weeks (supersedes item 12)

| | |
|---|---|
| **File** | `src/risk/risk_manager.py` — `validate_trade()`, "2. Daily loss limit" section |
| **Original behavior** | Checks `total_daily_pnl <= -(initial_capital * max_daily_loss_pct)` on every entry; trips the kill switch if breached. |
| **Changed to** | The entire check is skipped — no daily-loss auto-trip at all — **while `now_ist().date() < date(2026, 10, 23)`**. On or after that date it resumes automatically, using the value in item 12 (`0.05`, the original). |
| **Explicit user instruction:** *"i asked you to deactivate the kill switch for 2 weeks."* (Note: this is a bigger step than what was first asked for on 2026-10-09 — "change it... we will do this for 1 more week" — and item 12's 20% resize is what was actually built from that. When this discrepancy was flagged back, the user explicitly confirmed "fully deactivate for 2 weeks" over the smaller alternative offered.) |
| **⚠️ Flagged plainly before implementing:** unlike every other item in this log, there is now **no daily-loss circuit breaker of any kind** during this window. A bad day — or a bug — has nothing automatic stopping it short of 2026-10-23. This is a materially bigger risk step than anything else in this document. Still paper money throughout. |
| **What did NOT change — this is the one safety net still standing:** the **manual** kill switch (the `kill_switch_active`/`circuit_breaker_active` flags, checked as layer 1, *before* the now-bypassed layer 2) and its `/admin/kill-switch` activate/deactivate API are completely untouched. If something looks wrong during these 2 weeks, flipping the kill switch on manually still immediately blocks all new entries — it just won't happen *automatically* from daily P&L anymore. |
| **Self-expiring by design:** the bypass is a hard-coded date check (`_DAILY_LOSS_AUTO_TRIP_DISABLED_UNTIL = date(2026, 10, 23)`), not an indefinite flag — it cannot silently stay disabled past the 2 weeks even if nobody remembers to revert it manually. A `verify_invariants.py` check (`check_daily_loss_bypass_has_an_expiry_and_does_not_touch_the_manual_kill_switch`) guards both that this date exists and that the manual kill switch stays independent of it. |
| **Tests touched:** `test_risk_manager.py` (2 tests), `test_defense_in_depth_2026_08_20.py` (1 test) — each now monkeypatches `now_ist()` to a date after 2026-10-23 so the underlying trip logic is still verified as correct, rather than the tests silently passing (or failing) for the wrong reason. |
| **To revert early** (before 2026-10-23, if needed): change the date comparison to always take the "else" branch, or just set `_DAILY_LOSS_AUTO_TRIP_DISABLED_UNTIL` to today. **To revert permanently** at or after the 2-week mark: delete the bypass's `if` entirely (the original unconditional check is preserved in the diff), and decide fresh what `MAX_DAILY_LOSS_PCT` should be given everything learned in the interim — don't just assume 0.05 is still right. |

---

**⚠️ Priority shift, 2026-10-09 (end of day 2):** after seeing the *corrected*
P&L for the first 2 days (see "Historical pnl correction" section below —
the dashboard had been showing fake profits), the user clarified: *"we can
reduce the trades for ema_crossover, but we need trades in iron_condor,
iron_condor & credit_spread are my main strategies."* `ema_crossover_v1`'s
real performance was a 33% win rate and a large net loss over 29 trades
across the two days, and its high volume was claiming underlyings via the
cross-strategy collision guard (item 16), crowding out
`credit_spread_v1`/`iron_condor_v1` candidates. Items 14-16 below implement
this: one gate loosened further for `credit_spread_v1`/`iron_condor_v1`
specifically, two gates partially (not fully) tightened back for
`ema_crossover_v1` only (`momentum_v1` untouched — the user named
`ema_crossover_v1` specifically).

## 14. Resolved-strike delta-accuracy tolerance (credit_spread_v1 + iron_condor_v1)

| | |
|---|---|
| **File** | `src/live_trading/live_trading_engine.py` — `_resolved_strike_delta_ok()`'s `delta_tol` default |
| **Original** | `0.08` |
| **Loosened to** | `0.15` |
| **What it does**: after `_resolve_contract()` snaps a computed strike to the nearest actually-listed one, this re-verifies the FINAL strike's real Black-Scholes delta hasn't drifted too far from the original target (e.g. -0.20 for a put short). Shared by both `credit_spread_v1` (1 call site) and `iron_condor_v1` (2 call sites, one per short leg) — neither passes `delta_tol` explicitly, so both use this default. |
| **Found live, same day:** this was the very next gate `iron_condor_v1` hit (GAIL) immediately after clearing every other gate in its chain (pool, ADX, event calendar, liquidity, wing-credit, expiry resolution) for the first time. |
| **Tests touched:** none needed updating — the two existing delta-tolerance tests (`test_second_opinion_review_2026_08_21.py`) use strikes far enough outside tolerance that widening 0.08→0.15 doesn't flip either result. |

## 15. ema_crossover_v1 ADX entry threshold — partially re-tightened, twice

| | |
|---|---|
| **File** | `src/api/main.py`, `EMA_CROSSOVER` config dict |
| **Original** | `22` → loosened to `8` (`be759a7`, item 8) → re-tightened to `16` (2026-10-09, "reduce ema_crossover_v1 trades") → **nudged to `20`** (2026-10-15, data-driven) |
| **Why not back to 22:** the 2026-10-15 trade review (104 trades) found ADX≥22 wasn't clearly better than the 16-22 band (36.8% vs 39.3% win rate) -- a full revert isn't supported by the data. The <16 trades (already excluded by the 10-09 change) were clearly the worst (21.1% win rate), so nudging closer to 22 trims more of that tail without the unsupported full jump. |
| **Tests touched:** `test_ema_crossover_v1_redesign_2026_08_21.py`, `test_trade_review_fixes_2026_08_27.py` (2 tests) — literal value bumps, window-size increases. |

## 16. ema_crossover_v1 entry min-gap — partially re-tightened

| | |
|---|---|
| **File** | `src/api/main.py`, `EMA_CROSSOVER` config dict |
| **Original** | `0.001` → loosened to `0.0001` (`be759a7`, item 8) → **partially re-tightened to `0.0005`** |
| **Scope reminder:** entry side only — `ema_reversal_min_gap_pct` (exit side) was never touched by item 8 or this change, so exits still reflect realistic behavior. |
| **Tests touched:** `test_trade_review_fixes_2026_08_27.py` (1 test) — literal value and window-size bump. |

## 17. ema_crossover_v1 — new hour=13 (1-2pm IST) entry exclusion

| | |
|---|---|
| **File** | `src/live_trading/live_trading_engine.py`, `_process_signal()` -- new check, right after the VOLATILE-regime BUY-skip, before the daily-order-limit check |
| **What it does** | Blocks new `ema_crossover_v1` entries specifically during IST hour 13 (1:00-2:00pm). `momentum_v1` and all other strategies are unaffected -- scoped by `strategy.name == "ema_crossover_v1"`. |
| **Evidence (2026-10-15, 104-trade review, Oct 8-15)** | Hour=13 entries accounted for ₹47,208 of the total ₹112,140 loss (42%) at a 15% win rate vs 39-42% every other hour -- survives removing the single biggest outlier trade (IDEA, -₹20,013). **Caveat on record**: concentrated in 2 of 5 sampled days (Oct 9, Oct 14 = 88% of the hour-13 damage; Oct 13 was fine) rather than uniformly bad every day, and the entire 104-trade sample is RANGE_BOUND-regime-only -- re-validate if/when a TRENDING/VOLATILE stretch provides fresh data. |
| **This is a new rule, not a loosened-then-retightened experiment value** -- there's no "original" to revert to. If it turns out not to hold up, remove the `if` block entirely (kept as a single, clearly-delimited block for easy removal). |
| **Tests touched** | 6 existing tests that drive the real `_process_signal()` with `strategy.name="ema_crossover_v1"` started failing/would-have-failed depending on the real wall-clock hour at test-run time (confirmed live: the full suite ran at 13:xx IST and exactly these 6 failed). Fixed by pinning `now_ist()` to a safe hour via `monkeypatch` in each (`test_live_trading_engine.py` x2, `test_rich_gate_rejection_detail_2026_09_16.py` x5 via a new autouse fixture). **This is a real, pre-existing class of risk** -- any test that drives `_process_signal()` with an unmocked clock and `strategy.name="ema_crossover_v1"` is now time-dependent; 15 test files reference that name but only these were confirmed to actually reach this code path. |
| **`verify_invariants.py`** | `check_ema_crossover_hour13_exclusion_is_scoped_correctly` added -- confirms the exclusion exists, actually blocks (not just logs), and main.py's `adx_entry_threshold` matches the 2026-10-15 value. |

## 19. ema_crossover_v1 — ADX entry gate gets a ceiling (floor -> band)

| | |
|---|---|
| **File** | `src/strategies/ema_crossover.py` (`initialize()` + `generate_signal()`), `src/api/main.py` (`EMA_CROSSOVER` config dict: `"adx_entry_ceiling": 25`) |
| **What it does** | `adx_entry_ceiling=25`, checked BEFORE the existing floor/rising logic: `adx >= 25` always blocks (`adx_ok = False`), unconditionally -- even if ADX is rising. Only `adx < 25` reaches the existing `adx >= adx_entry_threshold (20) OR ADX rising` check. Net effect: entries now require `20 <= ADX < 25`, or a still-rising ADX below 25. |
| **Evidence (2026-10-19, 148-trade review, Oct 8-19)** | ADX/entry relationship is non-monotonic, not a simple "higher is better": `<16`=30.8% win, `16-20`=39.1%, **`20-25`=43.8% (best)**, `25-30`=28.9%, `30-35`=21.1% (worst), `35+`=40.0% (n=10, too thin to act on). The 25-35 "valley" has ~2x the avg MAE of the 20-25 band (-14.49%/-11.52% vs -9.26%) and less upside (avg MFE 6.07%/3.98% vs 8.18%) -- buying into an already-extended move prone to a sharp reversal, not catching a fresh one. Cross-checked against a separate dig into "fresh opposite signal" reversal-exit losses (9 trades since the Oct-15 MFE/MAE fix, 0% win, -₹4,374 avg -- the single worst bucket found this session): **8 of 9 already had entry ADX>=25** -- this ceiling would have blocked them before the reversal-exit mechanism ever got involved. |
| **Deliberately NOT done:** no attempt to also exempt the 35+ recovery -- only 10 trades, too thin to build a non-contiguous band around yet. Revisit once more data accumulates. |
| **Expected effect:** cuts `ema_crossover_v1` volume hard -- only ~32 of the last 148 trades would have cleared `20<=ADX<25`. Consistent with the user's standing instruction that this strategy's volume can shrink (`"we can reduce the trades for ema_crossover... iron_condor & credit_spread are my main strategies"`, item 14). |
| **Tests touched:** `tests/test_trade_review_fixes_2026_08_27.py` (2 existing tests bumped `adx14` fixture 25.0->22.0 to stay below the new ceiling since they test gap logic, not ADX; 5 new tests added for the ceiling itself + its main.py wiring), `tests/test_third_review_2026_08_21.py` (1 window-size bump, 3000->3500). |

## 20. momentum_v1 — hour=13 entry exclusion extended from ema_crossover_v1

| | |
|---|---|
| **File** | `src/live_trading/live_trading_engine.py`, `_process_signal()` -- the existing 2026-10-15 ema_crossover_v1 hour=13 check's condition widened from `strategy.name == "ema_crossover_v1"` to `strategy.name in ("ema_crossover_v1", "momentum_v1")`. |
| **Evidence (2026-10-19, 34-trade review, Oct 8-19)** | Independent analysis found the identical pattern already fixed for ema_crossover_v1: 11/34 momentum_v1 trades (a third of all volume) fall in hour=13, at a 9.1% win rate, accounting for ₹24,078 of the strategy's total ₹46,353 loss (52%). Spans 5 different days (Oct 8, 9, 15, 16, 19) and 8 different symbols; removing the single worst trade still leaves -₹15,870 at 10% win rate -- not an outlier artifact. Same RANGE_BOUND-only caveat as the ema_crossover_v1 version applies (100% of the sample is RANGE_BOUND). |
| **Also observed, not acted on:** 33 of 34 momentum_v1 trades have RVOL<0.5 at entry, and that bucket is clearly the worst-performing; the single trade with RVOL 0.5-1.0 was the best trade in the sample (+₹1,648, 41% MFE). Suggestive but n=1 for the "good" bucket -- nowhere near enough to set a threshold on. Revisit once more data accumulates. |
| **Tests touched:** `verify_invariants.py`'s `check_ema_crossover_hour13_exclusion_is_scoped_correctly` updated to check for both strategy names. `test_rich_gate_rejection_detail_2026_09_16.py`: 3 new tests (hour=13 blocks each strategy independently; hour=10 blocks neither). |

## 21. momentum_v1 — new "stall exit" (not a gate, a new exit mechanism)

| | |
|---|---|
| **File** | `src/strategies/momentum.py` (`initialize()` + `manage_position()`, new `stall_exit_minutes` param, default 15), `src/live_trading/live_trading_engine.py` (`_process_signal()` captures `entry_timestamp` at journal creation; `_check_open_option_exits()` computes `minutes_since_entry` and threads it + the already-tracked `mfe_option_pct` into `manage_position()`). |
| **What it does** | Exits a position early if its premium has never traded above entry (`mfe_option_pct <= 0`) for at least `stall_exit_minutes`. Checked ahead of every other exit condition, including the underlying-based stop -- the point is to cut a position showing zero favorable movement before it reaches a worse, later stop level. |
| **Evidence (2026-10-21, 43-trade review, Oct 8-21)** | Split by whether `option_mfe_pct` was exactly 0.0 at exit: zero-MFE trades were **0% win rate, -₹2,810 avg (20 trades, -₹56,207 total)**; nonzero-MFE trades (showed *any* favorable move, however brief) were roughly breakeven (**30.4% win, +₹62 avg, 23 trades, +₹1,417 total**). Removing the zero-MFE group alone would make the strategy net positive over the window. Confirmed this isn't an instant/same-cycle-exit artifact -- zero-MFE trades held 15-80 minutes, plenty of monitoring cycles to register a favorable tick if one ever came. Checked ADX/RVOL/VIX/hour-of-day as potential entry-time predictors of which group a trade falls into -- all nearly identical between the two groups (RVOL was actually *higher*, backwards from expectation), so **this cannot be fixed with a better entry gate**; it's genuinely only visible after entry. |
| **This is a different kind of change than everything else in this log** -- not a threshold tightened/loosened on an existing gate, but a brand-new, timed exit condition. `stall_exit_minutes=15` is a reasonable starting point (shorter than nearly every zero-MFE loss's actual hold time), **not derived from precise time-to-first-favorable-move data** -- `trade_journal` only has the final MFE/MAE at exit, not a time series, so there was no way to find the "optimal" cutoff precisely. Revisit based on observed results. |
| **Scope:** `momentum_v1` only -- `ema_crossover_v1`'s zero-MFE pattern was never analyzed; do not assume this generalizes without checking separately. |
| **Tests touched:** `test_momentum_v1_redesign_round2_2026_08_21.py` (8 new tests: fires at/after threshold, not before, not if ever favorable, skips gracefully when fields missing, checked before the underlying-based stop, configurable, disableable, default value), `test_trade_review_fixes_2026_08_27.py` (1 window-size bump, 4200->4600). |

---

## 18. iron_condor_v1 push — three further changes, 2026-10-16

User: *"we want trades in iron_condor... what more can we do?"* Diagnosed
live from ~1hr of rejection logs (09:54-10:53 IST, 2026-10-16): every
candidate was failing at one of four points. Three were acted on; one was
investigated and found NOT to be a bug.

| | |
|---|---|
| **a) PaperBroker capital top-up** | **File:** `src/core/config.py`, `INITIAL_CAPITAL` `300,000 -> 600,000`. **Why:** the dominant rejection reason this morning was "insufficient margin" (COALINDIA ~Rs40,500, PIDILITIND ~Rs40-60K, SBIN ~Rs45-60K, TITAN/LT ~Rs52,500, INDUSINDBK ~Rs56,000) — this is `_check_available_margin()`'s paper-mode check against `broker.balance` (a SHARED pool across all 4 strategies), not the per-strategy soft budget touched in item 11/the 2026-10-15 reset. `broker.balance` had shrunk to ~Rs1,07,515 from cumulative realized paper losses. `_reconcile_paper_broker_balance()` recomputes it as `INITIAL_CAPITAL + total_realized - deployed_cash` on every restart, so this takes effect on next restart without wiping any trade history. **Deploy gotcha hit live:** the server's `.env` had `INITIAL_CAPITAL=300000.0` pinned, which pydantic Settings reads ahead of the class default — the code change alone did nothing until `.env` was updated to match. Then `docker compose restart api` *still* showed the stale value, because `restart` only restarts the existing container's process without re-reading `.env`; needed `docker compose up -d api` (which reports "Recreate"/"Recreated") to actually pick up the new env var. Confirmed fixed: `broker.balance` reconciled to ₹315,045.71 after the recreate, vs ₹15,045.71 before. |
| **a-2) Second top-up, same day: `_check_available_margin()` wasn't the real bottleneck after all** | Within ~2hrs, iron_condor_v1 candidates (LT, ADANIPORTS, ONGC) started clearing every signal-quality gate AND the entry-level margin gate above, then failing at actual order placement: `PaperBroker.place_order()` has its OWN, independent, much stricter margin model for SELL-to-open legs — `SHORT_MARGIN_MULTIPLE_OF_PREMIUM = 10.0` (10x the premium per short lot, not wing-width-based; see `paper_broker.py`). The 3 existing credit_spread_v1 short legs (HDFCBANK, POWERGRID, WIPRO) alone locked ~Rs2,98,930 under this model, leaving only ~Rs16-28K free against candidates needing Rs55,800 (ONGC) to Rs2,33,130 (ADANIPORTS). Presented the choice (top up further vs. loosen `SHORT_MARGIN_MULTIPLE_OF_PREMIUM` itself, which would reduce modeled short-selling risk for every short leg, not just unblock capital) — user chose to top up again. `INITIAL_CAPITAL` `600,000 -> 1,500,000`. Same `.env` + `docker compose up -d` deploy steps required again. |
| **b) iron_condor_v1 wing-credit floor** | **File:** `src/live_trading/live_trading_engine.py`, `_process_iron_condor()`. `MIN_WING_CREDIT_PCT` `0.10 -> 0.07`, **iron_condor_v1 only** — `credit_spread_v1`'s matching `MIN_CREDIT_PCT_OF_WING` left at `0.10` (31.9 rolling PF, already working, no case to loosen its own risk/reward floor). ONGC/TITAN/DRREDDY were repeatedly missing the 0.10 floor by small amounts as the market ticked (e.g. Rs0.21-0.30 vs Rs0.50 needed on ONGC). |
| **c) Option bid-ask spread cap** | **File:** `src/live_trading/live_trading_engine.py`, `_OPTION_MAX_SPREAD_PCT` `150.0 -> 200.0`. Clears LICI (observed 193.22%) and PIDILITIND (152-159%), both repeat-rejected. **Side effect flagged:** this constant is shared across ALL 4 strategies (single-leg entries too) — `ema_crossover_v1`/`momentum_v1`'s own liquidity gate loosens by the same amount, even though neither was asked for and both are currently the worse-performing strategies. |
| **d) Delta-tolerance-after-cache-resolution — investigated, not changed** | IDFCFIRSTB/BEL were failing `_resolved_strike_delta_ok()` (0.15 tolerance). Dug into `_resolve_contract()`/`_resolved_strike_delta_ok()`: this is NOT a stale-cache bug — `bs_delta()` is recomputed fresh from the current `underlying_price`/`dte`/`sigma` each call. The "after contract-cache resolution" wording refers to `get_real_contract()` snapping the candidate strike to a different, actually-listed strike (by design); what's being checked is whether *that* real strike's real delta is still within tolerance of the original target. Working as designed, already widened once (0.08->0.15 on 2026-10-09). Left untouched — widening further changes the condor's actual risk/reward profile, not just signal volume; flagged back to user rather than auto-changed. |
| **Tests touched:** `test_multi_leg_liquidity_check_2026_10_01.py` (2 tests), `test_trade_quality_layer_2026_09_16.py` (1 test) — literal `spread_pct` fixtures bumped above 200.0. |

---

## Historical pnl correction (2026-10-09) — unrelated bug, not a loosened gate

Separately from this experiment: the user noticed several `ema_crossover_v1`
"EOD square-off" trades showed large profits despite exit price being
*lower* than entry price. Root cause: `PaperBroker.get_positions()` returns
LIVE references into its internal position dicts, and the closing order
zeroes out a fully-closed position's `avg_price`/`quantity` the instant it
fills. `_square_off_all()`/`_exit_all_options_for()` were both re-reading
those fields from the position dict *after* placing the closing order,
silently picking up the post-close zero instead of the real pre-close
value. Fixed in `a33431e` (see that commit for the full writeup) — this is
a correctness bug, unrelated to any gate, and stays fixed regardless of
what else in this log gets reverted.

6 historical `trade_journal` rows (ids 204, 224, 225, 229, 231, 235) had
already been written with the wrong `pnl` before the fix landed — all 6
were corrected via direct `UPDATE` to their real `(exit-entry)*qty` value
on 2026-10-09, on the user's explicit request. The real 2-day P&L is **far
worse** than what was shown live: Oct 8 -₹11,524.50, Oct 9 -₹51,590.00
(both strategies, both days net negative) — not the roughly-breakeven
picture the corrupted data suggested at the time.

## Reversal-exit MFE/MAE logging bug (2026-10-15) — unrelated bug, not a loosened gate

Found during the same multi-pass `ema_crossover_v1` trade review that produced
items 15 and 17 above: all 15 reversal-exit trades in the Oct 8-15 sample
showed exactly `0.0` for `underlying_mfe_pct`/`mae_pct`/`option_mfe_pct`/
`mae_pct`, regardless of real hold time (9-305 minutes) or symbol --
impossible for real market data, confirming a logging bug rather than a real
pattern. Root cause: `_close_option_positions()` (the "Reversal exit" closer)
never read these 4 fields off the single-leg journal dict and passed them to
`_log_trade_close()`, unlike every *other* exit path
(`_execute_single_leg_exit`, EOD square-off, EXIT-signal close), which all do.
`_log_trade_close()` leaves its entry-time-seeded `0.0` default untouched
when the caller passes `None` -- so this silently produced fake-zero data for
that entire 15-trade/0%-win bucket. Fixed (same commit as items 15/17's
deployment) by reading `jrnl.get("mfe_underlying_pct")` etc., identical to
the other 3 exit paths. 1 new regression test, verified to fail without the
fix and pass with it. This is a correctness/observability bug, unrelated to
any gate, and stays fixed regardless of what else in this log gets reverted.
No historical row correction was done for this one (unlike the pnl bug
above) -- the 15 affected rows just keep their 0.0 MFE/MAE values as a
known gap in that historical data; only trades closed by this path *after*
the fix will have real values.

---

## What was deliberately NOT loosened (and why — don't touch these without a fresh decision)

| Gate | File | Why it's different from everything above |
|---|---|---|
| Real-quote requirement before any LIMIT entry (fail closed on a missing quote, no ATR-estimate fallback) | `live_trading_engine.py`, `option_chain.py` | **Data integrity, not risk tolerance.** Loosening this would fabricate prices instead of just tolerating worse real ones — it would make the resulting losses *uninterpretable* (you can't learn "is this strategy good in this regime" from a trade based on a guessed price). |
| Margin sufficiency check | `_check_available_margin()` | Affordability constraint, not a tunable threshold — this is what keeps the paper broker's own accounting from going negative/corrupting every downstream P&L figure. |
| Duplicate-resting-order guard | `place_order()` | Correctness (prevents double-fills corrupting position tracking), not a risk-tolerance gate. |
| Kill switch *mechanism* itself, daily reset, sector concentration cap | `risk_manager.py` | Portfolio-level circuit breakers / diversification rules — only the daily-loss *threshold* (item 12) was resized, nothing else in this category was touched. |

---

## Real bug fixed during this experiment (not a loosened gate — keep regardless)

**`get_real_contract()` now snaps an unlisted expiry to the nearest real listed one, within a 5-day tolerance** (`src/market_data/option_chain.py`), commit `cefdf9a`.

Root cause: `_last_expiry_weekday()`'s hand-rolled "last Tuesday of the month"
formula computed `2026-11-24` for November's roll-forward expiry, but NSE's
actual listed expiry that month is `2026-11-23` — one day earlier, almost
certainly a holiday missing from the hardcoded fallback list (the live
server actually has `exchange_calendars` installed and loads a dynamic
calendar via XBSE, so this was likely a local-dev-only gap, but the fix
protects against **any** future drift between our date arithmetic and NSE's
real calendar, not just this specific date). Every `credit_spread_v1`/
`iron_condor_v1` roll-forward entry was failing closed on "no verified real
contract" for literally every candidate until this was fixed — this is what
unblocked contract resolution after item 5 got the pool loosened in the
first place.

This mirrors the exact fail-closed-but-smart pattern `get_real_contract()`
already used for an unlisted *strike* (snap to nearest real one) — now also
applied to the *expiry*. 3 new tests + a `verify_invariants.py` check added.

---

## Timeline of what each change actually unblocked (for post-mortem context)

1. **`be759a7`** — loosened everything at once (regime, VIX/IV-rank, ADX, event calendar, liquidity, ema_crossover/momentum entry params). Result: `ema_crossover_v1` started trading immediately. `credit_spread_v1`/`iron_condor_v1` pools stayed `EMPTY` — none of this mattered yet.
2. **`028d018`** — found `momentum_v1` was signal-confirming but blocked by the shared concurrency cap (item 10). Fixed. `momentum_v1` started trading.
3. **`09bfd5f`** — found `momentum_v1` separately blocked by its own compounding-shrunk capital budget (item 11). Fixed.
4. **`9a97090`** — found the REAL reason `credit_spread_v1`/`iron_condor_v1` had empty pools: the pool pre-filter (item 5), upstream of everything else. Fixed — pools went from `EMPTY` every cycle to fully populated.
5. **`8c3df8b`** — pools populated, but every top candidate still hit the ADX ceiling or 1-day event window. Loosened both further (items 3, 4).
6. **`cefdf9a`** — candidates now clearing ADX/event-calendar, but every single one failed contract resolution on a 1-day-wrong expiry (the real bug, see above). Fixed.
7. **`8a4ebd8`** — contract resolution fixed, but every candidate was a now-correctly-resolved far-month contract with genuinely thin liquidity (44%-113% spreads). Raised the liquidity ceiling (item 6) with explicit risk flagged to the user before doing it.
8. **`0def856`** — liquidity cleared, next candidates failed the wing-credit risk/reward floor. Loosened a little (item 7), per explicit "just a little" instruction.
9. **First `credit_spread_v1` trade placed** (HDFCBANK credit spread) shortly after `0def856`.
10. **`a6be7e7`** — by this point the daily-loss kill switch had already tripped twice across the two days, each time cutting the day short before `iron_condor_v1` got a real chance. Raised for a bounded 1-week window (item 12).

As of this writing: `ema_crossover_v1`, `momentum_v1`, and `credit_spread_v1`
have all placed at least one trade since the experiment began. `iron_condor_v1`
has not yet — not blocked by any specific gate at last check, just hasn't had
its own candidate come up yet in the pool rotation.

---

## 22. iron_condor_v1 — observations only, 2026-10-22 (NO code changed, explicit user instruction)

User: *"which gate(s) we can tighten in iron_condor? please analyze."* Full
history is only **5 trades ever** (ITC, COALINDIA, TORNTPHARM, SUNPHARMA,
ASIANPAINT) — far too thin for the 148/43-trade statistical approach used
for `ema_crossover_v1`/`momentum_v1`. Logged as observations, deliberately
**not acted on** per explicit instruction ("don't change anything yet").

### What it's NOT — checked every loosened entry gate against all 5 trades, none explain the losses

| Trade | ADX | VIX | IV Rank | Credit/max-loss | P&L |
|---|---|---|---|---|---|
| ITC | 16.4 | 14.64 | 0.513 | 26.3% | -₹690 |
| COALINDIA | 11.4 | 14.48 | 0.715 | 36.1% | -₹1,647 |
| TORNTPHARM | 22.7 | 14.70 | 0.683 | 29.5% | +₹3,953 |
| SUNPHARMA | 39.3 | 14.99 | 0.703 | 25.3% | -₹1,078 |
| ASIANPAINT | 17.7 | 15.17 | 0.915 | 24.2% | -₹1,530 |

VIX (14.5-15.2) and IV rank (0.51-0.92) comfortably clear even the
**original, pre-experiment** floors (12.0 and 0.30) on every single trade —
tightening either back up would not have blocked any of these 5. Same for
the wing-credit floor (credit/max-loss 24-36%, nowhere near even the
original 20%, let alone the current 7%). ADX is the one soft exception —
only SUNPHARMA (39.3) is notably high relative to a tighter ceiling, and
it's a single data point.

### What it IS (1): the REGIME_STRATEGY_MAP loosening directly caused one loss

**ITC entered while `regime_label` was already `TRENDING`** — confirmed
directly in its trade record. `regime_detector.py`'s current
`REGIME_STRATEGY_MAP["TRENDING"]` includes `STRATEGY_CONDOR` (loosened
2026-10-08, part of the original all-at-once loosening, item 1). The
preserved original map (`_DISABLED_ORIGINAL_MAP_FOR_REFERENCE_ONLY`) lists
`iron_condor_v1` under `RANGE_BOUND` *only* — a market-neutral,
range-betting structure was never supposed to be eligible to enter during a
classified TRENDING regime in the first place. This is the single most
concrete, directly-verifiable finding of this entire dig: not a statistical
pattern inferred from a small sample, but one specific trade whose entry
regime is on record as contradicting the strategy's fundamental thesis,
traceable to one specific, already-identified loosened setting.

### What it IS (2): the "close whole condor on first wing's 75% profit" exit, and next-day regime-shift exits, both point the same direction

3 of 5 trades (ITC, COALINDIA, TORNTPHARM) closed via: *"if one wing's
short premium decays to 25% of entry (75%+ profit), close the entire
condor — holding exposes the now-more-threatened OTHER wing to breach"*
(`_check_condor_exits()`, around line 5867). Mechanically sound risk logic
(the stock moved toward the triggering wing's strike means it moved *away*
from the other wing, so the untriggered wing's own exposure is credibly
larger now) -- but 2 of 3 times (ITC, COALINDIA) it still closed at a net
loss, meaning the threatened wing's cost outpaced the safe wing's gain.
Couldn't compute a reliable counterfactual ("would holding longer have been
worse") without intraday tick data this analysis didn't pull — flagged, not
concluded to be wrong.

The other 2 trades (SUNPHARMA, ASIANPAINT) entered during `RANGE_BOUND` but
were force-exited the very next session by `_check_condor_exits()`'s
regime-shift check (`regime_detector` had already reclassified to
`TRENDING` by the next day). 2 of 5 (40%) hitting this in such a short
window, on top of ITC's direct TRENDING-entry case above, is a consistent
story: **across this entire 5-trade sample, the underlying market has
behaved more directionally/trending than range-bound**, and a pure
range-betting strategy has been fighting that the whole stretch. This may
be as much "the current market character is wrong for this strategy right
now" as "a specific gate is wrong" — can't distinguish the two with this
little data.

### Candidate for reconsideration (not applied)

Restoring `iron_condor_v1` to `RANGE_BOUND`-only in `REGIME_STRATEGY_MAP`
(reverting just this one strategy's entry in the loosened map, independent
of `credit_spread_v1`/`ema_crossover_v1`/`momentum_v1`'s own entries there)
is the most concretely-justified single change surfaced by this dig — it
would have blocked exactly the one trade with directly-verifiable evidence
against it (ITC), without touching VIX/IV-rank/wing-credit/ADX, none of
which were shown to be the actual constraint. **Not applied** — logged for
the next tightening pass.

## 23. ema_crossover_v1 / momentum_v1 — same-day re-entry block wired up

| | |
|---|---|
| **File** | `src/live_trading/live_trading_engine.py`: `_process_signal()` checks `_exited_today` right after the existing cross-strategy collision guard (entry side); `_execute_single_leg_exit()` adds the underlying to `_exited_today` on an adverse close, `pnl < 0` (exit side). |
| **What it does** | `_exited_today` is not new -- it already existed ("adverse exits today -- blocks same-day re-entry") and was already checked by `_process_credit_spread()`/`_process_iron_condor()` before a new entry, but had never been wired up for the single-leg strategies (`ema_crossover_v1`/`momentum_v1`) that share `_process_signal()`. This connects the two existing halves of a mechanism that already worked for 2 of 4 strategies. |
| **Evidence (2026-10-22, user: "i believe we can look into momentum strategy...")** | Quick same-symbol re-entries (<=2hrs after that symbol's own prior exit) perform meaningfully worse than each strategy's own baseline: `momentum_v1` **0% win rate on 6 instances** (-₹12,050 combined; strategy's overall win rate 14.8%), `ema_crossover_v1` **25.0% win rate on 20 instances** (-₹26,843 combined; overall 34.3%). `KALYANKJIL` alone was entered and stopped out 3 times in one hour on 2026-10-22 (10:55, 11:20, 11:55), each a fresh loss right after the last. Not a threshold tuned from a statistical pattern -- a documented, working guard that was simply never connected to half the strategies that could use it. |
| **Routing convention** | By realized `pnl` sign, matching `_check_spread_exits()`/`_check_condor_exits()`'s own "route to profit or adverse bucket... by realized P&L, not by scanning exit_reason text" comment -- not a string match on `exit_reason`. |
| **Tests touched:** `test_rich_gate_rejection_detail_2026_09_16.py`'s `_FakeEngine` (2 new tests: blocked when the symbol is in `_exited_today`, not blocked for a different symbol), `test_live_trading_engine.py`'s `_FakeEngine` (added missing `_exited_today` attribute; 2 new tests: adverse exit adds the underlying, profitable exit does not). |

## 24. momentum_v1 — regime restored to TRENDING-only, plus an observability fix that walked back a planned RVOL change

| | |
|---|---|
| **a) Regime restriction** | `src/market_data/regime_detector.py`, `REGIME_STRATEGY_MAP` — `STRATEGY_MOMENTUM` removed from `RANGE_BOUND`/`VOLATILE`/`LOW_VOL`, restoring its original `TRENDING`-only scope. **Evidence (54-trade review):** 85% of volume (46/54 trades) was entering during `RANGE_BOUND`, accounting for -₹67,802 of -₹79,925 total loss. `TRENDING`-only entries (8 trades) were also unprofitable (12.5% win, -₹12,123) — doesn't fix momentum_v1 outright, but removes 85% of volume/loss that was never eligible under the original design. Scoped to momentum_v1 only — `ema_crossover_v1`/`credit_spread_v1`/`iron_condor_v1`'s own entries in the loosened map untouched. Deployed while regime was `RANGE_BOUND`: confirmed live, `momentum_v1` immediately paused (`paused_reason: "Regime is RANGE_BOUND — strategy not active in this regime"`), other 3 strategies unaffected. |
| **b) Planned RVOL fix walked back, replaced with an observability fix** | Original plan: flip `rvol_hard_gate: False -> True` for momentum_v1, based on a 54-trade RVOL-bucket analysis (`rvol_at_entry<0.3`: 12.2% win, -₹79,305; `>=0.3`: 40% win, -₹621). **Found before implementing:** `rvol_hard_gate` only matters inside the engine's shared RVOL gate, which is skipped entirely whenever `rvol_checked_internally=True` — true by default for momentum_v1 (`self.rvol_checked_internally = self.use_pullback_continuation_model`). The real entry decision happens inside the strategy's own two-tier RVOL check in `_pullback_continuation_signal()`. Flipping the flag would have been a no-op. **Worse:** `trade_journal.rvol_at_entry` (what the whole analysis was built on) is `market_data["rvol"]` — the still-forming current bar — not `market_data["rvol_closed_bar"]`, the last finalized bar's volume that the strategy actually gates on. The RVOL pattern found may be real, but wasn't proven to be measuring the right variable. **Not applied** — instead added `rvol_closed_bar_at_entry` (migration `b011`) so a future RVOL analysis has the correct field. NULL for `ema_crossover_v1` (gated by the engine's shared check, which does use plain `rvol` — no mismatch there). |
| **Tests touched:** `test_regime_detector.py` (2 new tests: momentum is TRENDING-only, removal doesn't disturb the other strategies' still-loosened map). `test_rvol_closed_bar_observability_2026_10_22.py` (new file, 4 tests), plus 2 existing field-completeness tests updated for the new column. |

## 25. ema_crossover_v1 — new "stall exit" ported from momentum_v1 (not a gate, a new exit mechanism)

| | |
|---|---|
| **File** | `src/strategies/ema_crossover.py` — new `stall_exit_minutes` param (default `30`), checked in `manage_position()` as check #0.5 (right after the Rs-profit-booking giveback check, before the underlying-based stop/target) — same priority slot and mechanism as momentum_v1's 2026-10-21 fix (item #21 above). |
| **What it does** | If the option premium has never once traded above entry (`mfe_option_pct <= 0`) for at least `stall_exit_minutes` minutes, exit immediately regardless of what any other check says. The engine already threads `minutes_since_entry`/`mfe_option_pct` into every single-leg position's `manage_position()` call generically (added 2026-10-21 for momentum_v1, but never gated to it) — no engine change was needed, only the strategy-side check. |
| **Evidence (182-trade sample, same-day review prompted by TECHM's -₹8,646 loss on 2026-10-23)** | Trades where the option never traded above entry: **51/182 (28%), 0% win rate, avg -₹3,485, total -₹177,716 — ~75% of this strategy's entire lifetime loss**, concentrated in a bucket with zero winners. Trades with any favorable move at all: 131, 47.3% win rate, avg +₹21. Average hold before the zero-MFE group finally closed (via stop-loss/reversal/EOD) was ~99 minutes; only 16/51 resolved within 30 minutes on their own. `TECHM` itself ran 114 minutes with zero favorable movement before a slow (9-bar-confirmed) EMA reversal closed it near its worst point — the large-position stop-loss (tightened to 25% for this position's size) never fired because the drawdown (19.9%) never reached it. |
| **Why 30 min, not 15 (momentum_v1's default)** | ema_crossover_v1 trades run structurally longer than momentum_v1's (99 min avg zero-MFE hold here vs 15-80 min range there) — 30 min picked as a starting point clearly shorter than the group's average, catching most of the long tail (including TECHM) while still giving a genuinely slow-building setup room to show one favorable tick. Not derived from time-to-first-favorable data (`trade_journal` only has final MFE/MAE, not a time series) — same caveat as momentum_v1's, revisit based on observed results. |
| **Separately investigated, not applied** | A second pattern that day (`MCX`, a profit-booking-giveback exit that gave back most of its locked-in gain to ~3% round-trip slippage) was flagged but **not acted on** — the persisted `exit_reason` field only stores the generic engine-level text, not which internal check fired, so there's no cheap way to find other historical instances of this specific pattern to confirm it's recurring rather than a one-off. Logged as a candidate for an observability fix (store the actual internal trigger, same pattern as `rvol_closed_bar_at_entry`) before touching `profit_booking_giveback_pct`. |
| **Tests touched:** `test_trade_review_fixes_2026_08_27.py` — 8 new tests mirroring momentum_v1's stall-exit suite (fires after threshold, doesn't fire before threshold, doesn't fire if ever favorable, skips gracefully when fields missing, checked before the underlying-based stop, configurable, can be disabled, default is 30). |

## 26. New elevated-VIX entry ceiling (ema_crossover_v1 + iron_condor_v1) + a stale VIX floor restored (unrelated, user-prompted)

| | |
|---|---|
| **a) New ceiling, 16.0** | `src/live_trading/live_trading_engine.py` — new class constant `_ELEVATED_VIX_ENTRY_CEILING = 16.0`, checked in `_process_signal()` (scoped to `ema_crossover_v1` only, fails OPEN on `vix=None`) and in `_process_iron_condor()` (right after the existing `vix_allows_selling()` floor; `vix` guaranteed non-None there, so no fail-open/closed choice needed). Neither strategy has ever had a VIX-based entry gate before. |
| **Evidence (15-day review, Oct 13-28, prompted by "do we have enough information regarding tightening of any gate(s)")** | Same break point found independently in two strategies with unrelated mechanics: `ema_crossover_v1` was +₹14,265 (28.6% win) at VIX<15 vs **-₹69,562 combined** at VIX≥16; `iron_condor_v1` lost **-₹43,084 of its -₹44,076 total** (nearly all of it) from VIX≥16.19 entries, with the VIX<15.2 trades roughly flat (-₹992.5 net, one win). `momentum_v1` explicitly excluded — same-window check found 0% win rate in *every* VIX bucket including <15, so a ceiling wouldn't have changed anything for it. `credit_spread_v1` excluded too — only 3 trades in the whole window, too thin to confirm or refute. **Caveat on record**: both samples are drawn from one continuous VIX run-up (Oct 20-28), not multiple independent episodes — a first instance to validate through a second one, not a fully proven threshold yet. |
| **b) Stale VIX floor restored, 12.0 (unrelated to (a), user-prompted)** | `src/market_data/option_chain.py`'s `vix_allows_selling()` (credit_spread_v1/iron_condor_v1's pre-entry floor — "is premium rich enough to sell") had been dropped `12.0 -> 0.0` on 2026-10-08 as one of many gates loosened together after 27+ days of zero trades across every strategy. That crisis is long resolved; the floor was never revisited. User asked whether a VIX gate had been added-then-removed before; this is that gate (a floor, not a ceiling — unrelated direction and mechanism from (a) above, found via `git log -S` and confirmed still at `>= 0.0` in the live source). Restoring it changes nothing in the conditions seen in the 15-day review (VIX sat at 14.5-17.8 throughout, already above 12) — this is closing a 3-week-stale experiment, not a response to new data. `risk_manager.py`'s defense-in-depth duplicate (`vix < 0.0`) restored to `12.0` alongside it; the paired `iv_rank` threshold from the same 2026-10-08 commit was **left at 0.0** — no data reviewed for that one. |
| **Direct consequence: `REGIME_STRATEGY_MAP["LOW_VOL"]`** | Restoring the floor alone would have reintroduced the exact 2026-09-18 structural-impossibility bug (`credit_spread_v1` listed as regime-eligible in a regime where its own gate can never pass, since LOW_VOL is *defined* as VIX<12) — caught by `verify_invariants.py`'s `check_low_vol_regime_has_no_structurally_impossible_strategy`, which would have flipped from WARN to FAIL. Fixed by removing `STRATEGY_SPREAD` from `LOW_VOL` (back to `[STRATEGY_EMA]`) — `ema_crossover_v1` stays, since it has no VIX-floor dependency at all, loosened or not. |
| **Tests touched:** `test_rich_gate_rejection_detail_2026_09_16.py` (4 new: ceiling blocks ema_crossover_v1, doesn't block just under threshold, doesn't block momentum_v1, fails open on `vix=None`). `test_code_review_2026_08_28.py` (restored floor assertions; 2 new: iron_condor ceiling is wired in after the floor via source inspection, ceiling constant is 16.0). `test_regime_detector.py` (updated skip-reason accuracy for the still-skipped LOW_VOL test; 1 new: `STRATEGY_SPREAD` removed from LOW_VOL again, `STRATEGY_EMA` untouched). 4 pre-existing fake-engine test doubles (`test_live_trading_engine.py` ×2, `test_rich_gate_rejection_detail_2026_09_16.py`, `test_shadow_signal_observation_2026_09_18.py`, `test_defense_in_depth_2026_08_20.py`) needed the new class constant added to stay bound to the real `_process_signal()`. |

## 27. Capital compounding had no floor — live incident, every BUY rejected all day (2026-10-29)

Not a gate experiment -- a real bug, found because the user noticed "lots of trades REJECTED_BY_RISK today" immediately after item #26's deploy (unrelated to it — this had been live since market open, 09:31, hours before that deploy).

| | |
|---|---|
| **File** | `src/portfolio/capital_periods.py`, `rollover_if_needed()`. |
| **Root cause** | The expiry-to-expiry capital-compounding rollover carries a closed period's `ending_capital` forward unconditionally as the next period's `starting_capital`, with no floor. The Sep30-Oct27 period lost **-₹345,079** against a **₹223,407** base, ending at **-₹121,672** — which got carried forward as-is. `risk_manager.set_capital(-121,671.87)` then poisoned every %-of-capital check: the per-trade BUY exposure limit (`initial_capital × 30%`) became **-₹36,502**, a negative number that *any* positive trade value exceeds — rejecting every single `ema_crossover_v1`/`momentum_v1` BUY since market open. `credit_spread_v1`/`iron_condor_v1` were unaffected (flat ₹100,000 per-strategy budget, not scaled by `initial_capital`). |
| **Second latent bug found while diagnosing** | The daily-loss-limit formula (`-(initial_capital × 5%)`) was also poisoned — with `initial_capital` negative it evaluates to a *positive* threshold (+₹6,084), which would trip the kill switch on almost any day once the Nov-6 bypass (item in risk_manager.py) expires. Dormant only because that bypass happens to currently cover it — not yet triggered, but would have been a second live incident the moment the bypass lifted. Fixed automatically by the same floor (prevents `initial_capital` from ever going non-positive in the first place). |
| **Fix, user-chosen (`AskUserQuestion`: "floor at a fresh baseline" over "floor at zero only" or "pause everything, no code change yet")** | Two floors added. (1) In the rollover loop: if a closed period's `ending_capital <= 0`, the next period starts at `default_capital` (`settings.INITIAL_CAPITAL`, currently ₹1,500,000) instead of the non-positive figure. (2) Self-heal: on *every* call (not just a rollover), if the already-active period's `starting_capital <= 0` — covers the already-broken live row created before this floor existed — it's corrected in the DB to `default_capital` and re-synced to `risk_manager`. `rollover_if_needed()` runs at every startup (`api/main.py`) in addition to the scheduled 08:00 job, so deploying this self-heals the live incident without a manual DB edit. |
| **Tests touched:** `test_capital_periods.py` — 4 new (rollover floors a negative ending_capital to the default; positive ending_capital unaffected, regression guard; self-heals an already-active non-positive period; a healthy positive active period never touches the self-heal DB write). |

## 28. ema_crossover_v1 — new underlying-price ceiling (proven) + RS/MTF re-tightened (unproven experiment)

User instruction: "even if just 2-3 trades per day, they should result in net profit." Rolling-30 profit factor had collapsed 1.21 -> 0.073 (item #25 was 5-6 days old at the time; the market kept deteriorating under it). Reviewed a 191-trade sample across ADX, RVOL, IV rank, hour-of-day, day-of-week, DTE — none discriminate winners from losers in the current window. Two changes, different evidentiary footing.

| | |
|---|---|
| **a) New `underlying_price_ceiling`, Rs3,000 (data-backed)** | `src/strategies/ema_crossover.py` — checked in `generate_signal()` alongside the existing `adx_ok`/`gap_ok` fire conditions (`price_ok = close is None or close <= 0 or close < self.underlying_price_ceiling`, fails OPEN on missing close, same convention as every other entry-quality refinement here). **Evidence**: stocks priced >=₹3,000 at entry were 21.6% win, -₹1,433 avg (51 trades, 27% of volume) vs 25-42.5% win, -₹694 to -₹897 avg for every cheaper band — 39% of all losses concentrated in 27% of trades. Not proven *why* (plausibly wider relative spreads on costlier names, or just a smaller/noisier 4-way split) — but the one clean, sizeable split found. |
| **b) `require_rs`/`mtf_strict` flipped back to `True` (unproven experiment)** | `src/api/main.py`'s `EMA_CROSSOVER` config dict — reverts the 2026-08-21 external-review loosening. Both mechanisms already exist and are already engine-wired (`getattr(strategy, "require_rs"/"mtf_strict", True)` in `_process_signal()`) — this only changes the config value, no new code. `require_rs=True` requires the stock to already be a confirmed top-10 RS leader (BUY) / bottom-10 laggard (SELL) vs NIFTY before entry; `mtf_strict=True` requires the 15-min EMA trend to actually agree with the 5-min signal, not just "not strongly oppose." **Explicitly NOT retroactively provable** the way (a) is — no `rs_rank` history is stored per trade, so there's no way to check what these would have done to the 191-trade sample. A forward-looking bet that requiring more confirmation will mechanically cut volume toward the 2-3/day target while biasing toward stronger setups — not a proven fix. Revert to `False` if volume collapses to ~0/day or the loss rate doesn't improve after a real sample accumulates. |

## 29. Second external code review (code-grounded) — 6 execution/accounting fixes, not gate changes

This entry is a different kind of change from everything above: no entry
gate, threshold, or filter was touched. A second external review (unlike the
first, generic one) actually opened the repo ZIP and found concrete,
code-level bugs in execution and accounting — independently verified against
this codebase and, where relevant, against Zerodha's live rate card via
WebSearch before implementing. Logged here anyway, same convention as the
capital-compounding-floor bug fix (item 27), because it changes live
behavior and belongs in one place with everything else.

| | |
|---|---|
| **a) RVOL off-by-one bias** | `src/market_data/ltp_poller.py`, both the live `rvol` and `rvol_closed_bar` computations. `pandas.Series.rolling(20).mean().iloc[-1]` is inclusive of the bar being measured, so every RVOL reading quietly included itself in its own 20-bar baseline average — biasing every reading toward 1.0x (muted) and weakening any gate that keys off volume spikes. Fixed via `.shift(1)` before `.iloc[-1]`, and bumped the minimum-bars threshold from 20 to 21 so a full prior-20-bar window still exists after the shift. |
| **b) Fee schedule modernized to current Zerodha rates** | `src/paper_trading/paper_broker.py`, `_transaction_fees()`. The simulated fee model was running stale rates. Verified current (2026-04-01 onward) F&O rate card via WebSearch against zerodha.com before changing: brokerage flat ₹20/order (was `min(20, turnover*0.0003)`), STT 0.15% on SELL only (was 0.10%), exchange 0.03553% NSE (was 0.053%), GST 18% now correctly applied on (brokerage+exchange+**SEBI**) not just (brokerage+exchange). Paper P&L was understating real-world trading costs on every single trade. |
| **c) Trade P&L made net-of-fees at every close path** | `src/live_trading/live_trading_engine.py` — new static helper `_leg_round_trip_fees(qty, entry_price, exit_price, is_short)` recomputes entry+exit fees via `PaperBroker._transaction_fees()` (a pure function of side/qty/price, so no DB schema change needed) and is now subtracted at all 9 pnl-computation sites: single-leg exit, reversal exit, exit-signal close, EOD square-off, credit-spread normal exit, iron-condor normal exit, and both structures' expiry force-close paths. Previously `PaperBroker.balance` was correctly debited for fees but the persisted `trade_journal.pnl` row was NOT — meaning every dashboard/analytics number derived from `trade_journal` (win rate, avg pnl, the whole gate-tuning analysis earlier in this log) was gross-of-fees and therefore overstated. Pre-fix historical rows are deliberately left as-is (gross-of-fees) — backfilling them correctly would require knowing which Zerodha rate card applied on each historical trade's date, out of scope. |
| **d) Restart balance reconciliation — doc-only clarification** | `_reconcile_paper_broker_balance()` docstring extended to spell out that `initial_capital + SUM(trade_journal.pnl) - deployed_cash` is automatically net-of-fees now that (c) is fixed — no code change needed, the formula was already structurally correct. |
| **e) Multi-leg profit-target exits now check the COMBINED structure, not one leg** | `_check_spread_exits()` / `_check_condor_exits()` in `live_trading_engine.py`. The VIX-spike and DTE-tiered profit-target checks fired off one leg's own premium decay without confirming the net 2-or-4-leg structure was actually profitable. This is the likely mechanism behind an earlier live incident (COALINDIA/ITC closing "75%+ profit" by one leg's measure while the position as a whole was at a net loss). Fixed by computing `_net_spread_pnl` / `_net_condor_pnl` across all legs first, and gating the close on `> 0` net before either profit-target check is allowed to fire. |
| **f) Multi-leg exits no longer skip entirely on missing underlying data** | Same two functions — previously `if not market_data: continue` meant a single missing tick caused the ENTIRE position (stop-loss, breach checks, everything) to be skipped that cycle, not just the profit-target check. Replaced with the same staleness-tracking pattern the single-leg exit path already used (`_stale_data_since` / `_stale_data_alerted` / `_STALE_DATA_ALERT_SECONDS=120`): missing data now degrades gracefully to `{}` instead of skipping the whole position, so breach/stop-loss checks still run. |

**Tests touched**: `test_ltp_poller.py`, `test_code_review_2026_08_28.py`, `test_paper_broker.py`, `test_live_trading_engine.py` (bulk of changes — ~10 recomputed pnl assertions, new tests for `_leg_round_trip_fees`, net-loss-guard, and stale-data-resilience), `test_square_off_pnl_uses_pre_close_entry_price_2026_10_09.py`, `test_deep_review_2026_08_20.py`, `test_deep_review_2026_09_15.py`, `test_deep_review_2026_09_16.py`, `test_component_review_2026_08_20.py`, `test_reversal_exit_mfe_mae_passthrough_2026_10_15.py`, `test_square_off_per_structure_expiry_2026_09_04.py`. Full suite: 1127 passed, 2 skipped, 0 failed. `verify_invariants.py`: 58 passed, 1 skipped (outside market hours), 0 failed.

## 30. Rejected-outcome forward-price tracking extended to 4 blind-spot gates (pure observability, no trading behavior change)

User question (2026-11-06): "why no CE trades today?" turned up that `ema_crossover_v1`'s elevated-VIX entry ceiling (item 26) had blocked every signal all day, including 3 real BUY/CE candidates (COALINDIA, ONGC, INFY). Tried to check whether skipping those specific 3 was actually costly using the system's own forward-price tracker (`/analytics/rejected-outcomes` — records a rejected signal's underlying close, then backfills close_5m/15m/30m/60m so a gate's bluntness can be judged with real data instead of a guess). Found it had **never been recording anything for these 4 gates**, for a structural reason, not a config toggle:

`_record_rejected_outcome()` (called unconditionally for every REJECTED candidate by `_record_signal_trace()`) silently no-ops unless `_last_signal_metrics["signal"]`/`["close"]` are already populated. Those two keys are set in exactly two places (`_process_signal`'s own continuation and `_maybe_record_paused_signal_outcome()`) — **never** inside `_process_credit_spread()`/`_process_iron_condor()`, and for `ema_crossover_v1`'s VIX ceiling specifically, the early `return` happens *before* the line that would otherwise set `close`. Every rejection at these 4 sites was therefore invisible to `/analytics/rejected-outcomes`, despite 3 of them already carrying a specific `_last_gate_rejection` reason internally (just never surfaced).

| | |
|---|---|
| **ema_crossover_v1 elevated-VIX ceiling** (`_process_signal`, ~line 3258) | Was missing `_last_gate_rejection` entirely (unlike every sibling gate in this function) AND the `close is None` guard. Both added; `signal` reuses the real BUY/SELL direction. |
| **iron_condor_v1 elevated-VIX ceiling** (`_process_iron_condor`, ~line 5460) | `_last_gate_rejection` already correct; only `_last_signal_metrics` was missing. No BUY/SELL exists for a 4-leg condor — `signal` hardcoded to `"CONDOR"`. |
| **credit_spread_v1 ADX>70 "blowthrough risk"** (`_process_credit_spread`, ~line 4369) | Same gap. `signal` set to `"BULL_PUT"`/`"BEAR_CALL"` (the shorthand already used in this function's own log lines — the full `"..._SPREAD"` strings don't fit `RejectedSignalOutcome.signal`'s `String(10)` column). |
| **credit_spread_v1 net-credit-vs-wing-width** (`_process_credit_spread`, ~line 4563 and ~4593 — both the fee-floor and risk/reward sub-checks share the `"min_credit"` gate label) | Same gap, same fix, both sites. |

Zero change to any trading decision — purely unblocks data that was always meant to be collected. Scope deliberately limited to the 4 gates this question was actually about; the same `_last_signal_metrics` gap likely exists at other `_process_credit_spread`/`_process_iron_condor` rejection sites (DTE, IV rank, VWAP, PCR, event calendar, margin) and can be closed the same way later if needed.

**Tests touched**: `test_rich_gate_rejection_detail_2026_09_16.py` (fixed `test_vix_ceiling_blocks_ema_crossover_v1_entries`'s now-stale `_last_gate_rejection is None` assertion; added `test_vix_ceiling_rejection_is_visible_to_rejected_outcome_tracking`), `test_spread_condor_rejection_detail_2026_10_01.py` (3 new static source-inspection tests, matching this file's established "too deep a precondition chain to drive end-to-end" convention), `test_gate_consolidation.py` (widened one `_block()` call's window 400→500 — the ADX>70 site's `return` moved further from its anchor). Full suite: 1131 passed, 2 skipped, 0 failed. `verify_invariants.py`: 57 passed, 3 warnings, 0 skipped, 0 failed (one WARN about regime classification matching fallback defaults exactly — pre-existing, unrelated to this change, flagged by the script itself as "possibly coincidence").

## 31. credit_spread_v1 ADX ceiling restored 70 → 45 (deliberate midpoint, data-informed, not a full revert)

Flagged twice earlier this session as a loose end from the 2026-10-08 crisis loosening (15-30 → 5-45 → 0-70) that was never reverted — item 27/28's "Restore after reviewing case-by-case losses" note, still outstanding. User explicitly asked to land somewhere **in between** 70 and the original 30, not jump straight back to 30.

**Data used to pick 45** (`src/live_trading/live_trading_engine.py`, `_process_credit_spread` ADX gate, ~line 4364): of this strategy's 13 real trades to date with a valid ADX reading, bucketed by entry ADX —

| ADX band | n | Win rate | Net P&L |
|---|---|---|---|
| [0,15) | 1 | 100% | +₹114 |
| [15,30) | 2 | 100% | +₹2,181 |
| **[30,45)** | **7** | **43%** | **-₹24,732** |
| [45,60) | 2 | 50% | +₹6,900 |
| [60,70) | 1 | 0% | -₹1,020 |

The [30,45) band concentrated nearly the entire loss (AXISBANK, ONGC, FORCEMOT, RELIANCE all lost there), while [45,60) was net positive (PATANJALI, COALINDIA) and the lone >60 trade was close to flat. **Sample is small — 13 trades total, 7 in the worst bucket** — so 45 is a reasoned compromise this data points toward, not a precisely-fitted optimum. Revisit once more trades accumulate past the new ceiling.

Only the ceiling changed (70 → 45); the floor (`ADX < 0` → condor territory) and iron_condor_v1's separate ADX gate (still loosened to ≥70, not part of this review) are untouched.

**Tests touched**: `test_gate_consolidation.py::test_credit_spread_adx_still_blocks` (updated anchor string `> 70` → `> 45`). Full suite: 1131 passed, 2 skipped, 0 failed. `verify_invariants.py`: 57 passed, 2 warnings, 1 skipped (outside market hours), 0 failed.
| **Tests touched:** `test_trade_review_fixes_2026_08_27.py` — 6 new for the price ceiling (default is 3000, blocks above it, fires just under it, fails open on missing close, configurable, main.py wiring). `test_third_review_2026_08_21.py` — renamed/updated the stale `require_rs: False` wiring assertion to `True`. `test_ema_crossover_v1_redesign_2026_08_21.py` — updated the stale `mtf_strict: False` wiring assertion to `True`. 3 window-size widenings elsewhere in `test_trade_review_fixes_2026_08_27.py`/`test_ema_crossover_v1_redesign_2026_08_21.py` for the new comment blocks. |

## 32. Zerodha live exit orders would have been rejected outright — missing `market_protection` on MARKET orders

Not a gate change — a live-trading-blocking execution bug, caught manually by the user placing a real test order in their own Kite app (not by the automated system, since paper trading never exercises the real `ZerodhaBroker` code path at all). Screenshot showed: *"MARKET orders are blocked for stock options due to illiquidity. Try placing MARKET order with market protection enabled."*

**Root cause**: `src/brokers/zerodha.py::place_order()` has always sent every EXIT order (stop-loss, profit-target, EOD square-off, reversal exit — every exit is `ORDER_TYPE_MARKET`, decided 2026-08-07 for guaranteed-fill reasons, see that date's comment) with no `market_protection` parameter. Verified via Kite Connect's own docs and `zerodha/pykiteconnect` GitHub issues #225/#242: `market_protection` is **mandatory** for live MARKET/SL-M orders — the SDK defaults it to `None`, which reads as optional but the real API rejects the order outright without it, specifically for less-liquid stock options (exactly this system's universe — single stocks, not index options). Since `PaperBroker` doesn't call the real Kite API at all, this has been **completely invisible through every round of paper trading and every code review this project has had** — it would only have surfaced the moment live mode was ever flipped on, with every single live exit failing at the broker.

**Fix**: `kwargs["market_protection"] = -1` added for every exit order (`-1` = automatic protection per exchange guidelines, Kite's own recommended default over a hardcoded percentage). Entries stay untouched — the parameter only applies to MARKET/SL-M order types, entries are still LIMIT.

**Tests touched**: `test_zerodha_broker.py` — 2 new (exit orders set `market_protection=-1`; entry orders don't carry the parameter at all). Full suite: 1133 passed, 2 skipped, 0 failed. `verify_invariants.py`: 58 passed, 2 warnings, 0 skipped, 0 failed.

Separately, same day: a DATA STALENESS ALERT email for ITC (credit_spread_v1 position) was investigated and confirmed to be the staleness-tracking/alerting mechanism from item 29(f) working exactly as designed, not a new bug — these 4 force-tracked underlyings (TORNTPHARM/ITC/JIOFIN/HINDALCO, all open positions) took ~31 minutes to get their first live tick at today's market open and continued brushing the 90s staleness threshold intermittently through midday (180 log occurrences). Underlying-based breach checks correctly paused during these windows while premium-based exits kept running off each leg's own live option quote. No code change — flagged as a "why are these 4 specifically borderline all day" question worth a dedicated look if it keeps recurring, not an active bug today.

## 33. credit_spread_v1 — "then vs now" gate review: min-credit floor 0.10→0.15, event-calendar window 0→3 days (both deliberate midpoints)

User asked to compare credit_spread_v1's gates during its cleanest run (2026-07-03 to 2026-08-10, 9 trades, +₹73,033, 8 wins/1 loss — all under the strategy's never-touched *original* gates) against its performance since (2026-10-09 onward, 13 closed trades, net **-₹16,557**, entirely under the 2026-10-08 crisis-loosened gates). Three gates differ between the two eras; the ADX ceiling was already restored same-day (item 31, 70→45). The other two, reviewed here:

| | |
|---|---|
| **a) Min-credit / risk-reward floor: 0.10 → 0.15** (was 0.20 originally, loosened 2026-10-09) | **Strongest evidence of this whole review.** Converted each era-2 trade's stored `credit_to_max_loss_pct` back to the actual gate ratio (`credit/wing_width`) the check uses. **12 of 13 era-2 trades (92%) only existed because of this exact loosening** — their true ratio sat in the 10-20% band the original 20% floor would have blocked. That bucket alone: net **-₹29,694**, containing every big loss (FORCEMOT -12,120, RELIANCE -9,360, AXISBANK -6,838, ONGC -4,619, COALINDIA -6,237, WIPRO -1,020). The *one* trade that would have cleared the original 20% floor regardless (PATANJALI, ratio=30.4%) is also the single biggest winner in this strategy's history, +₹13,136. Explicit user instruction: land at 0.15, not the full 0.20 — a deliberate midpoint that still cuts the thinnest (10-15%) end of the loosened band entirely. |
| **b) Event/earnings calendar blackout: 0 → 3 trading days** (was 5 originally, shrunk to 1 then 0 on 2026-10-08) | **Not verifiable retroactively** — `event_calendar.py` is a live-scraped Redis cache of upcoming events only, with no historical record of what it showed on any past date, so there's no way to check whether any of era 2's losses had an earnings/RBI print inside the original 5-day window. 3 is a precautionary compromise given that uncertainty (explicit user instruction), not a data-backed number like (a) — the original design rationale ("earnings cause IV crush and gap risk that destroys spread edge") still holds, nothing argues for keeping it at 0. |

Both scoped to `credit_spread_v1` only — `iron_condor_v1`'s own parallel min-credit/event-calendar gates were not part of this review and are untouched.

**Incidental fix, same session**: running the full suite mid-review (13:23 IST) hit 7 pre-existing flaky failures — tests in `test_live_trading_engine.py`/`test_trade_quality_layer_2026_09_16.py` that drive `momentum_v1` through `_process_signal()` without pinning `now_ist()`, so they spuriously fail during the real hour=13 IST exclusion window (confirmed unrelated to this session's changes by reproducing the same failures against an unmodified checkout via `git stash`). Fixed by adding the same clock-pin pattern already used elsewhere in both files to all 7 affected tests.

**Tests touched**: `test_spread_condor_rejection_detail_2026_10_01.py` (updated `EVENT_WITHIN_5_DAYS` → `EVENT_WITHIN_3_DAYS` in credit_spread_v1's expected-reasons set only — iron_condor_v1's own identical-text reason is untouched). 7 clock-pin fixes (unrelated flakiness, see above) across `test_live_trading_engine.py` (3) and `test_trade_quality_layer_2026_09_16.py` (4). Full suite: 1133 passed, 2 skipped, 0 failed. `verify_invariants.py`: 58 passed, 2 warnings, 0 skipped, 0 failed.

## 34. Root cause of the recurring TORNTPHARM/ITC/JIOFIN staleness alerts — silent empty Kite response + too-long retry window

Not a gate change — a market-data pipeline bug, found by digging into the same staleness alert (item 32) recurring a second time the same day, right after this session's own deploy restarted the container. User reported it again ~20 minutes after the item-32 deploy; this time traced it all the way to root cause instead of treating it as a one-off.

**Root cause** (`src/market_data/ltp_poller.py`): `_fetch_kite_ohlc()`/`_fetch_kite_ohlc_15m()` can get a well-formed but *empty* response from `kite.historical_data()` with no exception raised — plausible for a throttled/degraded response right after a rate-limit burst (every container restart's cold-start prefetch hits Zerodha hard; confirmed live: `kite.historical_data failed for TORNTPHARM: Too many requests` at 13:40:08, seconds after today's deploy restart). That empty case returned `None` with **zero logging** (unlike the exception branch, which already logs). Worse: both call sites that use these fetchers (`_get_history()`/`_get_history_15m()` and the concurrent `_prefetch_stale_histories()`) stamp `*_loaded_at[symbol] = now` **unconditionally**, whether or not real data was obtained — so a symbol that lost the rate-limit race had to wait the *full* 5-minute (5-min OHLC) or 15-minute (15-min OHLC) refresh window before the next attempt, and if that attempt *also* came back empty (plausible if the underlying throttling hadn't cleared), the cycle repeats indefinitely with no visibility at all. This is what left TORNTPHARM stuck climbing past 400+ seconds stale with no recovery and no further log trace after the initial failure.

Confirmed general, not TORNTPHARM-specific: any symbol unlucky enough to hit this on any retry (not just the cold-start one) falls into the same silent trap.

**Fix, two parts**:
1. Log a warning on the previously-silent empty-response case in both `_fetch_kite_ohlc()` and `_fetch_kite_ohlc_15m()`, matching the exception branch's existing logging.
2. New `HISTORY_RETRY_SECONDS = 30` — used instead of the normal 300s/900s refresh window *only* while a symbol has no real cached data at all yet (`_get_history()`, `_get_history_15m()`, and the shared `_prefetch_stale_histories()` all check `symbol in self._history and not self._history[symbol].empty` before picking which window applies). Once a symbol has a genuine successful fetch, the normal periodic cadence applies unchanged — this only accelerates recovery for a symbol still stuck at zero data.

**Tests touched**: `test_ltp_poller_concurrent_prefetch.py` — 8 new (short-retry vs full-window behavior at both the `_prefetch_stale_histories()` and `_get_history()` call sites; empty-response logging for both the 5-min and 15-min fetchers). Full suite: 1139 passed, 2 skipped, 0 failed. `verify_invariants.py`: 58 passed, 2 warnings, 0 skipped, 0 failed.

## 35. Live incident — the system traded on a real NSE holiday (2026-11-10, Diwali Balipratipada)

User noticed: "today is holiday... and all existing trades closed today — is this correct behaviour?" It is not. Verified via WebSearch against NSE's actual published 2026 holiday list: **2026-11-10 is a genuine NSE/BSE trading holiday** (Diwali Balipratipada). The system ran `run_signal_cycle()` normally all day and genuinely closed 2 real paper `credit_spread_v1` positions (COALINDIA -₹2,229, DMART +₹1,076) with today's date as their `exit_time`, based on whatever stale/estimated option pricing was available — the real exchange never opened today at all.

**Root cause, two independent layers both wrong**: `is_market_open()` gates every signal cycle on `_is_nse_holiday()` (`src/core/utils.py`), which has two sources —
1. `exchange_calendars` (installed on the server, v4.13.2, via the "XBSE" calendar — see the 2026-08-27 incident for why XBSE, not the nonexistent "XNSE"). Confirmed directly against the live server: `cal.is_session(2026-11-10)` returns **True** — the library's bundled BSE/NSE holiday data simply doesn't have this officially-announced 2026 date yet, a known category of staleness for libraries that must be manually updated each year for lunar-calendar-dependent Indian festivals.
2. The hardcoded `_NSE_HOLIDAYS_FALLBACK` safety net also had it wrong — guessed Nov 14/15/25 as "(approx)" placeholders for Diwali/Guru Nanak Jayanti; the real 2026 dates are Nov 10 and Nov 24. Irrelevant anyway before this fix, since `_check()` **exclusively** used `exchange_calendars` whenever it initialized successfully — the hardcoded list was dead code except on an exception mid-call.

**Fix, three parts**:
1. Corrected the hardcoded list's 2026 dates (Nov 10 Diwali Balipratipada, Nov 24 Guru Nanak Jayanti — Nov 8 Diwali Laxmi Pujan falls on a Sunday and is a special Muhurat evening session, not a regular weekday closure, so deliberately not added).
2. While fixing those dates, found and removed a confirmed-stale entry already flagged by the 2026-08-27 incident's own comment: `date(2026, 8, 27)` ("Janmashtami") — re-verified via WebSearch that August 2026 has no weekday NSE trading holiday at all. Removing this mattered specifically because of (3) below — leaving it in would have resurrected that exact already-fixed incident.
3. `_check()` now returns a holiday if **either** source says so (union), not an exclusive preference for `exchange_calendars` — neither source has proven reliable alone for India's lunar-calendar-dependent holidays (XBSE wrong here, the hardcoded list wrong on 2026-08-27), so the verified-by-hand list now acts as a genuine backstop instead of silently-dead code.

Pre-fix historical `trade_journal` rows (COALINDIA/DMART closed today) are left as-is — paper trades, no real money, not worth retroactively reversing; flagged here as the visible symptom, not something to fix after the fact.

**Tests touched**: `test_holiday_calendar_2026_08_27.py` — 4 new (union catches a date the mocked dynamic calendar misses; union doesn't false-positive an ordinary day; real-installed-calendar integration check for 2026-11-10, importorskip-guarded; regression guard that 2026-08-27 isn't resurrected by the union), 1 existing test's now-stale comment corrected. `requirements.txt` comment corrected (no longer implies XNSE/exchange_calendars alone is sufficient). Full suite: 1142 passed, 3 skipped (2 pre-existing + 1 new, all `exchange_calendars`-not-installed-locally skips), 0 failed. `verify_invariants.py`: 57 passed, 1 warning, 0 skipped, 0 failed.

## 36. NIFTY/BANKNIFTY added as extra ema_crossover_v1/momentum_v1 candidates (not a gate change — new instrument class, scoped to 2 strategies only)

User's own idea, after noticing a steady market-wide bull grind that individual-stock noise was partly obscuring ("would it help to trade NIFTY/BankNifty directly instead of individual stocks?"). Explicit scope decision: **extra** candidates, not a replacement — `credit_spread_v1`/`iron_condor_v1` stay stock-only, keeping the "more trades = more data during paper trading" philosophy intact rather than cutting the stock universe down to 2 symbols.

Scoped before writing any code (this codebase has a history of real bugs from assuming stock-shaped conventions apply universally — wrong lot sizes, wrong strike intervals, wrong expiry rolling). Two real, verified-not-guessed facts changed the shape of the build:
- **BANKNIFTY lost its weekly expiry entirely** — SEBI's November 2024 rule limited each exchange to one weekly-expiry index; NSE kept it on NIFTY. BankNifty (with FinNifty/MidcpNifty) has been **monthly-only** since, same cycle as every stock — it needed zero new expiry logic, just token/lot-size/caching wiring.
- **NIFTY's own weekly expiry day moved Thursday → Tuesday**, effective 2026-09-01 (same weekday its monthly expiry already uses) — verified via WebSearch, not assumed from training data.
- Lot sizes verified against NSE's actual January 2026 revision circular: NIFTY 65 (was 75), BANKNIFTY 30 (was 35) — not guessed.

| | |
|---|---|
| **Constants** (`core/constants.py`) | New `INDEX_FNO_SYMBOLS = ["NIFTY", "BANKNIFTY"]`, deliberately separate from `FNO_SYMBOLS` (that list drives stock-only liquidity-universe machinery indices don't belong in). `INDEX_SPOT_TRADINGSYMBOLS` (F&O name → Zerodha's NSE index tradingsymbol, "NIFTY 50"/"NIFTY BANK"). `WEEKLY_EXPIRY_INDEX_SYMBOLS = frozenset({"NIFTY"})`. Fallback lot sizes/strike intervals/sector ("Index") added to the existing tables. |
| **Weekly expiry** (`core/utils.py`) | New `get_near_weekly_expiry()`/`get_weekly_entry_expiry(min_dte)` — same roll-forward-until-enough-runway shape as the existing monthly pair, but rolling by exactly 7 days (a Tuesday-to-Tuesday cycle) instead of "next calendar month." New `build_weekly_option_symbol()` (SYMBOL+YY+1-char-month-code+DD+STRIKE+TYPE, verified against Kite Connect's own documented format) — discovered this is actually dead-code-grade utility, same as the existing monthly `build_option_symbol()`: `_resolve_contract()` was already fail-closed (2026-08-14 fix) and never falls back to a hand-rolled string, so the real contract always comes from the live-refreshed cache regardless of this function's exact format. |
| **Daily cache refresh** (`scripts/zerodha_auto_auth.py`) | `fetch_and_cache_lot_sizes()`/`fetch_and_cache_real_contracts()` both excluded ALL indices by design — widened with an explicit `INDEX_FNO_SYMBOLS` carve-out so these 2 specifically get real, live-refreshed lot sizes and option contracts cached daily, same as every stock. Every other index (FINNIFTY, SENSEX, etc.) stays excluded. |
| **Token provisioning** (`api/main.py`) | New `resolve_index_trading_tokens()` (`fno_universe.py`) resolves both indices' spot instrument tokens from the SAME already-fetched NSE instrument dump `_provision_kite()` uses for stocks and the existing NIFTY-regime subscription — no extra API call. Fed into the same `tokens` dict LTPPoller/ZerodhaTicker already use, keyed by F&O name ("NIFTY"/"BANKNIFTY"), so no index-specific branch needed downstream. |
| **LTPPoller scoping** | New `self._index_set` (fixed, not liquidity-ranked like `_active_set`) — unconditionally unioned into `self.symbols` (always polled) and into the scoring-eligibility gate, but explicitly excluded from `spread_scores`/`condor_scores` regardless of what `_score_all()` computes for them. This is the actual scope enforcement: indices compete for `ema_crossover_v1`/`momentum_v1`'s pools only. |
| **`_process_signal()` entry logic** | Branches expiry resolution on `symbol in WEEKLY_EXPIRY_INDEX_SYMBOLS` — NIFTY gets the new weekly path with its own separate `weekly_min_dte` (default 1, not the stock-tuned `min_dte=10`, which would force skipping every near-week contract on a 7-day cycle); BANKNIFTY/stocks keep the existing monthly path byte-for-byte unchanged. `require_rs` (RS-vs-NIFTY ranking) is skipped entirely for both index symbols — "NIFTY's RS vs NIFTY" is self-referential/undefined, and RSRanker doesn't rank BANKNIFTY either. |
| **`_get_underlying_from_contract()`** | `_FNO_SYMBOLS_BY_LEN` (longest-prefix match used to recover a position's underlying from its option tradingsymbol) now includes `INDEX_FNO_SYMBOLS` — without this, an index position's underlying would never resolve at all. |

**Tests touched**: new `test_index_support_2026_11_11.py` (17 tests: constants, weekly-expiry math, `build_weekly_option_symbol()` format, LTPPoller index-set scoping end-to-end, `_process_signal()` weekly-vs-monthly expiry branching, RS-ranker bypass + its guard-against-over-fixing counterpart). `test_fno_universe.py` (+3 for `resolve_index_trading_tokens()`). `test_zerodha_auto_auth_contracts.py` (+1 new lot-size inclusion test, 1 existing real-contracts test updated from "indices excluded" to "these 2 specifically included, others still excluded"). 14 existing tests across `test_bull_bear_pools_2026_09_15.py`/`test_core_utils.py`/`test_fno_universe_expansion_2026_08_20.py`/`test_ltp_poller_dynamic_universe.py`/`test_pool_status_2026_09_15.py`/`test_universe_health_2026_09_15.py` updated for the now-always-present 2 extra symbols (exact-count/exact-set assertions that predate this feature). Full suite: 1163 passed, 3 skipped, 0 failed. `verify_invariants.py`: 57 passed, 2 warnings, 1 skipped (outside market hours), 0 failed.

## 37. ONGC's open credit_spread found trading on nonexistent strikes — new ongoing contract-validity check

User noticed `market_price: 0.0`/`unrealized_pnl: 0.0` for ONGC's open credit_spread on the positions dashboard, while every other open position showed real values. Investigated end to end: ONGC's two legs (`ONGC26DEC222.5PE`/`ONGC26DEC215PE`, entered 2026-11-11 09:44:14) are **not real, listed NSE contracts at all** — the actual Dec-29 strikes near there are 222.0/224.5 and 214.5/217.0, confirmed by reading the live-refreshed real-contract cache (`nfo:contracts:ONGC`) directly. No real quote exists anywhere (not the 5s live-ticker cache, not the 30s on-demand cache, not a direct `kite.quote()` call) because Zerodha has never heard of these symbols.

**Two separate questions, both answered**:
1. **Is the position stuck?** No. `_check_spread_exits()` already falls back to a Black-Scholes estimate (using ONGC's real, perfectly-quotable underlying price) whenever a leg's real quote is empty — the position will still hit its stop-loss/profit-target/DTE floor and close normally, just with a theoretical (not market-real) final P&L. Worth excluding from strategy performance stats once it closes, same precedent as the TITAN trade excluded earlier in this project's history for a similar contamination reason.
2. **Why did entry-time validation miss this?** Inconclusive. Read `get_real_contract()`'s snap-to-nearest-real-strike logic line by line — for candidate 222.5 against the real listed set, it correctly computes nearest=222.0 and should have corrected the trade before it ever fired. No bug found in that logic itself. Most likely explanation: the real-contract cache (refreshed once daily, 2-day TTL) held a different, incorrect snapshot for a window around entry time and has since self-corrected via a later refresh — this project has hit this exact *shape* of problem before (the 2026-10-24 expiry-drift incident, logged in that function's own comments). Redis only shows current state, so this can't be proven with certainty.

**The fix, since (2) can't be prevented outright**: close the real gap that let this go unnoticed for a full day — nothing re-validated an *already-open* position's contract against the cache after entry; only new entries were ever checked. New `LiveTradingEngine._check_contract_still_real()`, called every exit-check cycle from both `_check_spread_exits()` and `_check_condor_exits()`, re-runs `get_real_contract()` against each leg's stored strike and fires a one-time `logger.critical` + notification if they've drifted apart (a cache miss, with no data to compare against, is treated as inconclusive, not a mismatch). Deliberately alert-only, same philosophy as the existing stale-market-data alert this mirrors — never force-closes a position automatically over a metadata mismatch, since that's a bigger decision than just surfacing it to a human.

**Tests touched**: new `test_contract_mismatch_alert_2026_11_12.py` (8 tests: fires on a real mismatch, silent on a real match, inconclusive-not-a-mismatch on a cache miss, fires only once per underlying, checks every leg not just the first, no-ops without redis, both `_check_spread_exits()`/`_check_condor_exits()` statically confirmed to call it before the quote-fetch logic). 6 existing fake engines across `test_live_trading_engine.py` (2 classes), `test_deep_review_2026_08_20.py` (1 `SimpleNamespace`), and `test_deep_review_2026_09_15.py` (2 `SimpleNamespace`) updated to bind the new method — `SimpleNamespace` doesn't auto-bind `self` for a genuine instance method the way a real class's attribute lookup does, so these needed `functools.partial(..., fake)` instead of the plain kwarg the existing `@staticmethod`-based bindings use. Full suite: 1171 passed, 3 skipped, 0 failed. `verify_invariants.py`: 57 passed, 1 warning, 0 skipped, 0 failed.

## 38. Live incident — `_exited_today` silently blocked a different strategy's legitimate entry (not a gate change — a cross-strategy isolation bug)

User asked for a status check and specifically "what is happening with index trading" — a full-day log review while answering that surfaced a real same-day incident on RELIANCE and GAIL, unrelated to the index-trading question itself.

**What happened**: `iron_condor_v1` tried RELIANCE at 09:39:30, got rejected by the risk manager's sector-concentration cap ("sector 'Energy' already has 2 open positions (max 2). Skipping RELIANCE26DEC1270PE."), and — correctly, by design — added RELIANCE to `_exited_today` so it would stop retrying the same rejected entry every cycle for the rest of the day. At 11:25:27, `ema_crossover_v1` generated its own, completely unrelated, genuinely confirmed BUY signal on RELIANCE — and was blocked: "already exited today, no re-entry," even though `ema_crossover_v1` itself had never exited or been rejected on RELIANCE at all. Same pattern confirmed on GAIL.

**Root cause**: `_exited_today` was a single `set` of bare symbol strings, shared across all 4 strategies, serving two purposes that both needed per-strategy scope and never had it: (1) "this strategy adverse-exited here today, block ITS OWN same-day re-entry" (the original, 2026-10-22 use), and (2) "the risk manager rejected THIS strategy's candidate here, stop retrying every cycle" (a later, separate addition at several `REJECTED_BY_RISK` sites). Keyed by symbol alone, either purpose from any one strategy silently poisoned every other strategy's unrelated signals on the same underlying — two strategies trading the same stock are economically independent positions, not one shared slot.

**Fix**: `_exited_today` now holds `(strategy_name, symbol)` tuples. Every add/check site updated to match: the single-leg reversal-exit adverse path, `_process_signal()`'s/`_process_credit_spread()`'s/`_process_iron_condor()`'s own entry-time re-entry checks, both `REJECTED_BY_RISK` stop-retrying sites in `_process_credit_spread()`, the adverse-close loops in `_check_spread_exits()`/`_check_condor_exits()` (strategy read off the closing spread/condor's own stored `strategy_name`), and `_exit_all_options_for()` (confirmed dead code today — no active strategy's `generate_signal()` returns `SignalType.EXIT` — but fixed anyway since it's part of the formal signal contract; now takes the issuing strategy's name as an explicit parameter from its one call site in `_process_signal()`, rather than inferring it per-closed-position, since an EXIT signal with zero open positions to close still needs a strategy to scope the block to). The Redis persistence round-trip (`json.dumps`/`loads`) and the EOD `.clear()` reset needed no changes — tuples survive the JSON round-trip as 2-element lists and are reconstructed back into tuples on restore; old-format (pre-fix) bare-string entries from a restart mid-day are dropped rather than guessed at, since a one-day missed re-entry block is harmless but a wrongly-reconstructed strategy name is not.

**Tests touched**: new `test_exited_today_cross_strategy_scoping_2026_11_16.py` (2 tests: reproduces the exact RELIANCE incident shape — one strategy's own prior rejection no longer blocks a different strategy's entry on the same symbol — plus a guard-against-over-fixing counterpart confirming the same strategy's own prior rejection still blocks its own re-entry). 6 existing tests updated for the new tuple shape across `test_entry_failure_unwind.py`, `test_live_trading_engine.py` (2 tests), `test_rich_gate_rejection_detail_2026_09_16.py`, and `test_deep_review_2026_09_16.py` (2 tests); 4 more `_exit_all_options_for()` call sites across `test_deep_review_2026_08_20.py`/`test_deep_review_2026_09_16.py`/`test_live_trading_engine.py`/`test_square_off_pnl_uses_pre_close_entry_price_2026_10_09.py` updated for its new required `strategy_name` parameter. Full suite: 1173 passed, 3 skipped, 0 failed. `verify_invariants.py`: 57 passed, 3 warnings (pre-existing, unrelated), 0 skipped, 0 failed.

## 39. iron_condor_v1 — new entry-time market-direction filter (fine-tuning pass, target go-live 2027-01-02)

User set a new go-live target (2027-01-02), explicitly conditional on fixing the 3
currently-losing strategies first. `iron_condor_v1` was the clearest case: 44% of its 27
lifetime closed trades (12) exit via `"Regime shift: TRENDING post-entry"`, and PUT-wing
failures lose 6.4x more per trade than CALL-wing failures (avg −₹12,402 vs −₹1,925).

**Investigated whether this is a code bug first**: read the strike-selection logic
(`_process_iron_condor()`) — both wings use the same ±0.20/0.10 delta targets and the same
crowded-strike handling. No asymmetry found. The 6.4x gap is market-driven, not a code bug:
`/analytics/market-regime` has shown a persistent `market_direction: BEARISH` for weeks
even while classified RANGE_BOUND — i.e. a "neutral" condor was being sold into a market
that already had a directional lean, and when it then trended (down), the put wing is what
blew out.

**Fix**: new entry-time gate — skip the entry when `MarketRegimeDetector`'s already-cached
`market_direction` (same cheap Redis read `_maybe_record_paused_signal_outcome()` already
uses, no new indicator) is `BEARISH`, or unavailable (fails closed, matching every other
explicitly-chosen entry-blocking filter in this file). New `market_direction_passed` audit
checkpoint, distinct from the existing PCR-based `direction_passed` gate (market-wide
direction vs this stock's own options positioning are different questions). Mirrors the
existing precedent in this exact file: `ema_crossover_v1` already gets a direction-aware
restriction (PE-only) during VOLATILE for the identical reason.

**Tests touched**: new `test_iron_condor_market_direction_gate_2026_11_18.py` (6 tests:
BEARISH blocks, unavailable fails closed, reuses the cached read not a fresh computation,
the new gate is distinct from and ordered before the PCR gate, BULLISH/NEUTRAL don't block,
`credit_spread_v1` is untouched). `test_spread_condor_rejection_detail_2026_10_01.py`
updated (`MARKET_DIRECTION_BEARISH`/`MARKET_DIRECTION_UNAVAILABLE` added to the expected
rejection-reason set). Full suite: 1179 passed, 3 skipped, 0 failed. `verify_invariants.py`:
58 passed, 1 warning, 1 skipped (outside market hours), 0 failed.

## 40. ema_crossover_v1 — regime-aware ADX gate for RANGE_BOUND entries (fine-tuning pass)

Same fine-tuning pass as entry 39. `ema_crossover_v1` has been eligible in RANGE_BOUND
since the 2026-10-08 "every strategy in every regime" experiment and — unlike `momentum_v1`
(reviewed/restored 2026-10-22) and `iron_condor_v1` (reviewed/restored 2026-10-23) — was
never reviewed; that comment block explicitly flags the experiment as still-open.

**Checked whether the same fix (remove from RANGE_BOUND) applies here first** — it doesn't:
lifetime, RANGE_BOUND is actually `ema_crossover_v1`'s *better*-performing regime (29.6%
win, 240 trades) vs TRENDING (14.3% win, 21 trades). Both are net losers, so this isn't a
regime-eligibility bug the way it was for the other two, and removing it would leave the
strategy in its historically worse regime. What IS real: its most recent 15 closed trades
(all RANGE_BOUND) won only 13.3% of the time — worse than even its own already-bad
lifetime RANGE_BOUND average — and the strategy has **zero** regime-aware branching
anywhere in `generate_signal()`/`manage_position()` (confirmed by reading both in full).
A sampled real loser (CHOLAFIN, 2026-11-18, −₹2,787) entered at ADX=14.54 in RANGE_BOUND,
passing only via the "ADX≥threshold **OR** rising" bypass — a weak, barely-rising ADX in a
classified-flat regime is close to the textbook whipsaw case for a crossover strategy.

**Fix**: the "OR rising" bypass now only applies outside RANGE_BOUND. A RANGE_BOUND entry
must clear the flat `adx_entry_threshold` outright; TRENDING/VOLATILE entries keep the
existing looser logic unchanged. `regime` is threaded into `market_data` (a fresh per-
cycle dict, safe to mutate) right before `generate_signal()` is called, so the strategy's
own code reads it the same way it already reads every other `market_data` field — no new
engine-side config surface. Also added the missing dated rationale comment to
`REGIME_STRATEGY_MAP`'s RANGE_BOUND entry (every other entry already had one; this was the
one gap).

**Tests touched**: `test_ema_crossover_v1_redesign_2026_08_21.py` — 5 new tests (rising-ADX
bypass disabled in RANGE_BOUND; same bypass still works unchanged in TRENDING/VOLATILE/no-
regime; flat threshold alone still fires in RANGE_BOUND; missing ADX still doesn't block in
RANGE_BOUND; `market_data["regime"]` is set before `generate_signal()` is called). Full
suite: 1184 passed, 3 skipped, 0 failed. `verify_invariants.py`: 58 passed, 1 warning, 1
skipped (outside market hours), 0 failed.

## 41. momentum_v1 — exit-path attribution, observability only (fine-tuning pass)

Same fine-tuning pass as entries 39/40. momentum_v1's losers show very low favorable
excursion (`option_mfe_pct` avg +1.7%) and real adverse excursion (`option_mae_pct` avg
−6.1%) — "wrong almost immediately" — despite two prior redesign rounds (2026-08-20/21)
already targeting late-entry problems. The underlying stop (`underlying_stop_atr_mult=1.0`)
is a strong suspect for firing before a pullback-confirmed move develops — but that's a
hypothesis, not yet evidence: every one of `manage_position()`'s ~11 distinct EXIT branches
(stall, underlying-stop, underlying-target, hard stop, weakening-trend stop, structural
invalidation, profit target, trailing stop, breakeven stop, trend exhaustion, profit-
booking giveback) collapsed to the same generic `exit_reason` string built once in
`_check_open_option_exits()`, so `trade_journal` can't currently say which one fired.

**Deliberately no parameter change this round** — touching `underlying_stop_atr_mult` (or
any other lever) now, on data that can't even confirm which exit path is the real culprit,
would repeat exactly the "guess on a small sample" mistake this whole fine-tuning pass is
trying to avoid.

**Fix (pure observability, zero behavior change)**: new `self._last_exit_tag`, reset to
`None` at the top of every `manage_position()` call and set to a distinct string (e.g.
`"UNDERLYING_STOP"`, `"HARD_STOP_LOSS"`, `"STRUCTURAL_INVALIDATION"`) right before each of
the 11 `return "EXIT"` sites. The engine reads it via `getattr(owner_strategy,
"_last_exit_tag", None)` and appends `" [TAG]"` to the existing generic `exit_reason` string
— additive, not a replacement, so nothing that already parses the old format breaks.
Generic on purpose (reads an attribute, doesn't special-case momentum_v1 by name), but only
momentum_v1 currently sets it — `ema_crossover_v1`'s exits stay exactly as before. Same
"collect the data first, don't gate on it yet" pattern already used for `daily_atr_pct`/
`credit_to_max_loss_pct`/`wing_failed` (2026-08-21 review). Decision on
`underlying_stop_atr_mult` (or any other lever) deferred to the Week 5-6 review of this
fine-tuning pass, once 2-3 weeks of properly-attributed exit data exists.

**Tests touched**: new `test_momentum_exit_attribution_2026_11_18.py` (15 tests: each of
the 11 EXIT branches sets its own distinct tag, HOLD leaves it `None`, the tag resets every
call, the engine appends it to `exit_reason` generically via `getattr(..., None)` rather
than a momentum_v1-specific special case). Full suite: 1199 passed, 3 skipped, 0 failed.
`verify_invariants.py`: 58 passed, 1 warning, 1 skipped (outside market hours), 0 failed.

## 42. momentum_v1 — paused-signal replay queue (user asked "are you sure there are no bugs?")

User pushed back on the earlier "momentum_v1/index trading is just regime gating" status
answer, asking directly whether there might be real bugs instead. Investigation (not a
blind reassertion) traced the full regime timeline on 2026-11-11, the one substantial
TRENDING window (09:15-10:04 IST) in the preceding 10 days (50/2861 cycles were TRENDING,
~1.7%). Confirmed `on_pause()` DOES wipe momentum_v1's pullback-tracking dicts at the pause
transition (`_trend_state`/`_pullback_ref`/etc., added 2026-08-21) — so the ~20 real "BUY/
SELL pullback+breakout confirmed — firing" log lines seen between 11:35-13:21 that same day
were NOT setups interrupted mid-confirmation by the pause (regime had already reverted to
RANGE_BOUND continuously since 10:05). They were brand-new setups fully tracked AND
confirmed entirely while already paused — `generate_signal()` runs every cycle regardless
of pause state (the 2026-09-03 fix, for state continuity), so momentum_v1 kept finding and
confirming genuine candidates (CANBK, TRENT, RADICO, etc.) throughout the pause; every one
was recorded as a "paused signal" observation and never became a real trade. **Zero
momentum_v1 trades that entire day**, despite real, valid, fully-confirmed setups — because
momentum_v1 is regime-paused ~98% of cycles, and its multi-bar pullback+breakout
confirmation routinely completes well after whatever TRENDING window triggered it has
already ended.

**Fix**: new `_paused_confirmed_signals` replay queue, keyed by `(strategy_name, symbol)`.
When a strategy confirms a real BUY/SELL while regime-paused (`paused_by == "regime"`
specifically — a StrategyMonitor circuit-breaker or manual pause is a deliberate "stop
trading" decision, not a timing race, and must not queue), the signal is queued instead of
silently discarded. The next time that strategy is active again for that symbol, the queued
signal is popped (consumed exactly once) and, if still within a 15-minute grace window AND
the underlying hasn't drifted more than 2% since confirmation (a basic staleness sanity
check — `generate_signal()` itself already fully re-confirmed the current bar; this only
governs whether to ALSO act on the queued one), it's acted on as if freshly generated this
cycle. Stale or too-drifted entries are dropped, same as today. Deliberately generic (reads
`paused_by`/`is_active`, not hardcoded to momentum_v1 by name) since the mechanism applies
to any regime-paused strategy, though momentum_v1 is the primary beneficiary given its
multi-bar confirmation delay — ema_crossover_v1's 2-bar confirmation rarely outlives a
TRENDING window. In-memory only, not persisted across restarts — deliberately low-stakes (a
restart mid-grace-window loses at most one replay opportunity, same cost as the status quo
before this fix).

**Tests touched**: new `test_momentum_paused_signal_replay_2026_11_20.py` (7 tests: queues
on a regime pause, doesn't queue on a monitor/manual pause, replays within the grace window,
drops when stale, drops when price drifted too far, a fresh same-cycle signal takes
priority over a queued one, degrades gracefully when a fake-engine fixture doesn't
construct the dict). `getattr(self, "_paused_confirmed_signals", None)` used at both the
write and read site so ~8 pre-existing fake-engine fixtures across the suite that don't
construct this dict don't need touching. Full suite: 1199 passed, 3 skipped, 0 failed (after
the defensive getattr fix; an earlier non-defensive version broke 40 pre-existing tests).

## 43. momentum_v1 excluded from the NIFTY/BANKNIFTY index pool (same investigation)

Same investigation as entry 42, second half: checked whether "zero index trades since
launch" was really just "no crossover yet" (as answered on 2026-11-16) or hiding a bug.
Pulled NIFTY/BANKNIFTY's live tick cache directly — confirmed EMA20/50/ADX/VWAP all
populated normally (`ema_crossover_v1` has no real data bug). But both showed `rvol_valid:
false, rvol: 0.0` **permanently**, not "insufficient history yet" like a stock mid-warmup.
An index's spot value carries no meaningful traded-volume figure the way a stock's does, so
RVOL is structurally never computable for NIFTY/BANKNIFTY.

That's harmless for `ema_crossover_v1` (RVOL is a non-blocking confidence note for it,
`rvol_hard_gate=False`), but `momentum_v1`'s own pullback+breakout confirmation logic
*requires* a genuine RVOL reading (contraction `< 0.8` then expansion `>= 1.3`, or `>= 0.3`
flat) to confirm a breakout — meaning momentum_v1 could never actually fire on either index
regardless of regime, ADX, or EMA spread. Listing them in momentum_v1's candidate pool was
pure wasted cycles on candidates that structurally can't ever confirm.

**Fix**: `LTPPoller.poll()`'s index-exclusion guard (already used for `spread_scores`/
`condor_scores`, added 2026-11-11) extended to `momentum_scores`/`momentum_bull_scores`/
`momentum_bear_scores` too. `ema_crossover_v1`'s pool is unaffected — NIFTY/BANKNIFTY stay
eligible there.

**Tests touched**: `test_index_support_2026_11_11.py`'s
`test_index_symbols_compete_for_ema_and_momentum_pools_only` renamed to
`test_index_symbols_compete_for_ema_pool_only` and updated (indices must no longer appear in
`momentum_pool`, a real stock still does — proving the exclusion is real, not an accident of
an empty pool). `test_pool_status_2026_09_15.py`'s momentum pool count expectation corrected
3 → 1. Full suite: 1206 passed, 3 skipped, 0 failed. `verify_invariants.py`: 57 passed, 3
warnings (pre-existing/environmental, unrelated), 0 failed.

## 44. ZerodhaTicker's own token-refresh retry hit the dead-Twisted-reactor bug it was meant to route around

Status check (2026-11-20 -> 2026-12-03) found a recurring pattern in the logs: "403
Forbidden — WebSocket auth rejected" roughly every 1-3 days, followed minutes later by the
separate `api/main.py` self-heal watchdog firing ("no ticks for Xs... exiting process for a
full restart") and a clean recovery after the Docker restart. Self-healing, but worth
root-causing rather than just letting it keep auto-restarting — and credit_spread_v1
positions showed a genuine downstream cost: `trade_journal`-adjacent CRITICAL alerts for
ONGC/LT/TORNTPHARM/HINDALCO/COALINDIA/HAL market data being stale for extended windows
while those positions were open.

**Root cause, traced through one full incident (2026-12-03 10:52-10:57)**: an ordinary
WebSocket disconnect (code 1006, "closed uncleanly" — can happen for benign network
reasons) triggers KiteTicker's own automatic reconnect using the *same* access token that
was working seconds earlier. Zerodha rejects that immediate reconnect with a 403 (a known
quirk: reconnecting too soon after a disconnect can look like a stale/duplicate session
even with a valid token). `_on_error()` correctly closes the ticker and hands off to
`_retry_with_fresh_token()`, which polls Redis every 60s for a token different from the
one this process booted with (the 08:30 daily auth job writes a fresh one every morning;
the running process's in-memory `self._access_token` is just a snapshot from whenever it
last started, and is never told about the new one). At 10:53:04 (check #1) it genuinely
found the fresh token and logged "reconnecting" — **but its recovery path called
`self.start()`, which spins up a brand-new `KiteTicker().connect()` call in the SAME
process.** KiteTicker runs on Twisted's global, process-wide reactor, which — per
`api/main.py`'s own self-heal watchdog docstring, already documented from an earlier
incident — can only be started once per process; a second `connect()` call in the same
process can silently never deliver another real callback. Ticks stayed dead for another
~4-5 minutes until the *separate*, slower watchdog in `api/main.py` independently noticed
and did the one thing that actually works: a full `os._exit(1)` + Docker
`restart: unless-stopped`.

So `_retry_with_fresh_token()`'s own "fix" was hitting the exact failure mode the main
watchdog exists to route around — it just took several extra minutes each time for the
other mechanism to rediscover the same problem and finish the job properly.

**Fix**: `_retry_with_fresh_token()`'s success path now does the same `os._exit(1)`
directly the moment a fresh token is found, instead of calling `self.start()` in-process.
Docker brings up a clean process (clean Twisted reactor) that reads whatever is currently
in Redis — the same fresh token — immediately on boot. No behavior change to the giving-up
path (still just logs a warning after `TOKEN_REFRESH_CHECK_MAX_ATTEMPTS`, same as before).

**Tests touched**: new `test_zerodha_ticker_token_refresh_2026_12_03.py` (5 tests: exits
the process on finding a fresh token and does NOT call `self.start()`; gives up cleanly
after max attempts without exiting; a transient Redis read error doesn't abort the retry
loop; the `_retry_in_progress` lock is still released even with `os._exit` mocked out for
the test; `_schedule_token_refresh_retry()`'s lock still prevents a second concurrent
retry thread). Added an explicit `return` immediately after `os._exit(1)` in the source —
`os._exit()` never returns in production, but the explicit `return` keeps the function
correct/testable if exit is ever mocked or (in some exotic future scenario) doesn't
terminate. Found 3 pre-existing failures while running the suite (confirmed unrelated to
this fix — reproduced identically on unmodified master): `test_index_support_2026_11_11.py`'s
3 NIFTY-weekly-expiry tests don't pin the clock and were spuriously failing because the real
wall-clock hour happened to be 13 (1-2pm IST) when run — the same hour=13 entry exclusion
flakiness already fixed in `test_rich_gate_rejection_detail_2026_09_16.py` for the identical
reason, just never applied to this file. Fixed alongside this change (same session, not
worth a separate deploy for a test-only fix) by adding the same clock-pinning autouse
fixture. Full suite: 1211 passed, 3 skipped, 0 failed. `verify_invariants.py`: 57 passed, 2 warnings
(pre-existing/environmental), 0 failed.

## 45. The real bug behind "zero NIFTY trades ever" — a token collision silently killed its live tick feed for 3+ weeks

User explicitly pushed back on the earlier "indices just haven't had a qualifying
crossover yet" answer and asked for a real investigation, not the gate explanation again.
Checked `tick:NIFTY`/`tick:BANKNIFTY` directly: **BANKNIFTY is genuinely healthy**
(`ltp_source=zerodha_realtime`, a fresh `_ws_last_tick_at`) — its lack of a signal really
is just "no qualifying crossover yet," same conclusion as before. **NIFTY is not** —
`ltp_source=zerodha_historical`, `_ws_last_tick_at=None`. It has never received a single
real-time WebSocket tick since the index-trading feature launched on 2026-11-11 — over 3
weeks. `_process_signal()` unconditionally skips any symbol stuck on
`ltp_source=="zerodha_historical"` (see that exact guard in its own code), so NIFTY has
been silently excluded from every single signal cycle this whole time, regardless of
whatever its real EMA20/50 was actually doing.

**Root cause**: `resolve_index_trading_tokens()` (2026-11-11) deliberately reuses the exact
same "NIFTY 50" instrument_token the global-regime NIFTY subscription (2026-09-15,
`resolve_nifty_token()`) already resolves — by design, documented in its own docstring, to
avoid a second API call. That means `self._nifty_token` (regime) and
`self._token_symbol[token]` (the normal per-symbol tradeable pipeline, now including
"NIFTY" as of 2026-11-11) collide on the identical token value. `ZerodhaTicker._on_ticks()`
checked `token == self._nifty_token` FIRST and unconditionally `continue`d after handling
it — a `continue` written back on 2026-09-15 on the explicit, then-true assumption ("the
NIFTY 50 index isn't an F&O underlying, so it's never in self._token_symbol") that the
2026-11-11 feature silently broke without anyone updating this one site. Every real-time
tick for that token has been diverted into ONLY the regime-only `market:nifty_tick` key
ever since, never reaching `tick:NIFTY`.

**Fix**: removed the `continue`. A tick for the NIFTY-50 token now updates the regime-only
key AND falls through to the normal per-symbol lookup/update — which still correctly
no-ops (via the existing `if not symbol: continue` immediately below) for the case where
that token ISN'T also a tradeable symbol, so the original 2026-09-15 behavior is unchanged
wherever the collision doesn't exist.

**Tests touched**: new `test_on_ticks_also_updates_the_tradeable_symbol_when_nifty_token_overlaps`
in `test_zerodha_ticker.py` (the overlap case — both keys must update) alongside the
existing `test_on_ticks_routes_nifty_token_to_its_own_key_not_the_symbol_loop` (the
non-overlap case — unchanged, re-verified still passes byte-for-byte). Full suite: 1212
passed, 3 skipped, 0 failed. `verify_invariants.py`: 57 passed, 1 warning
(pre-existing/environmental), 0 failed.

## 46. credit_spread_v1 — ADX ceiling tightened 45 → 40, revisiting the Nov 6 "deliberate midpoint" at a larger sample

User asked to investigate credit_spread_v1's declining rolling profit factor (2.39 lifetime,
slid to 1.23 rolling over the prior 2 weeks, approaching but not yet crossing the 1.0
tripwire set on 2026-11-20) rather than wait for the tripwire to actually fire.

**Investigated BULL_PUT vs BEAR_CALL asymmetry first** (the strategy picks BULL_PUT in an
uptrend, BEAR_CALL in a downtrend): BULL_PUT is 28 trades, 75% win, +₹80,186; BEAR_CALL is
7 trades, 43% win, −₹14,550. A real gap, but too small a BEAR_CALL sample (7 trades, no new
ones since 2026-11-02) to act on alone, and this strategy's "aligned with the trend" design
is core to its thesis, not something to suppress on 7 data points.

**The real, cleaner signal: ADX at entry.** This exact gate's own comment (entry ## 31,
2026-11-06) had already found the [30,45) ADX band was where the damage concentrated, at
13 trades then, and explicitly flagged "revisit once more trades accumulate past 45." At 26
trades with ADX data now, the finer resolution the Nov 6 review couldn't see yet:
ADX[25,40) is this strategy's best range by far (10 trades, 80% win, +₹31,527) — NOT part
of the problem. The damage is concentrated specifically in ADX[40,45), the current
ceiling's own top sliver: 11 trades (42% of all ADX-tagged trades — the single largest
bucket), 45% win, −₹33,734 net. This single band alone accounts for more than the
strategy's entire realized loss pool, and includes its single worst loss ever (LT,
ADX=44.2, −₹24,671 — short put blown through −207%, held 6 days) and its worst BEAR_CALL
loss (FORCEMOT, ADX=40.7, −₹12,120). Both BULL_PUT and BEAR_CALL lose in this specific
band, ruling out a direction-specific explanation — an already-extended trend this close to
the ceiling is prone to a sharp reversal through the short strike, the same lesson already
proven for `ema_crossover_v1`'s own ADX ceiling tuning.

**Fix**: ceiling tightened 45 → 40 — precisely targeting the newly-resolved bad sub-band
while leaving the strategy's actual best range (25-40) completely untouched. The floor
(currently 0, effectively dead code since ADX can't be negative) shows a weaker, smaller
signal in the same data (ADX<25: 5 trades, 60% win, −₹5,191) — **not** changed this round,
too thin a sample to act on with any confidence; noted for a future revisit once more data
exists there too.

**Tests touched**: `test_gate_consolidation.py`'s `test_credit_spread_adx_still_blocks`
updated for the new threshold (45 → 40). Full suite: 1212 passed, 3 skipped, 0 failed.
`verify_invariants.py`: 57 passed, 1 warning (pre-existing/environmental), 0 failed.

## 47. ema_crossover_v1 — EMA-reversal exit confirmation sped up 2 bars → 1 (user asked to look for data-driven fixes with available logs/trades, no waiting)

Investigated ema_crossover_v1 using the full available trade history (271 trades) rather
than waiting for a bigger post-fix sample, per explicit instruction. Classified
`exit_reason` by type across the whole history: `"Reversal exit (CE/PE signal)"` — the
EMA-reversal exit, promoted to this strategy's PRIMARY exit mechanism in the 2026-08-21
redesign — covers 29 trades with a **0% win rate**, −₹106,298 net. MFE/MAE profile confirms
why: these positions average only **+0.3%** favorable excursion ever (essentially never
"right" even briefly) before averaging **−8.9%** adverse (individual trades as deep as
−40% to −44%) by the time the exit actually fires.

**This is not a new problem — it's the same one, previously "fixed" in the wrong
direction.** The 2026-08-27 trade review found the *exact same symptom* ("44% of exits were
EMA-reversal, ALL losses") on a 28-trade sample and treated it as a noise problem — firing
on sub-tick EMA20/50 gaps. The fix then was `ema_reversal_min_gap_pct=0.001` (gap floor) and
`ema_reversal_confirm_bars` raised 1→2 (require 2 confirmed bars, not 1). Over the much
larger sample since (2026-08-27 → 2026-12-03), the win rate is still exactly 0%. Raising
`confirm_bars` didn't cure the mechanism — it just delayed the *same* eventual exit by a
full extra bar (5 min), during which theta/vega alone can crater an option's premium well
before any large underlying move ever trips the (separately-checked, earlier-in-priority)
underlying-based stop.

**Fix**: `ema_reversal_confirm_bars` lowered 2 → 1 (both the class default in
`ema_crossover.py` and the explicit override in `api/main.py`), the opposite direction from
the 2026-08-27 attempt — cuts the confirmation lag roughly in half. `ema_reversal_min_gap_pct`
(0.1%) kept unchanged — a single bar still can't fire on pure sub-tick noise, only this
specific lag-reduction lever was touched.

**Tests touched**: `test_trade_review_fixes_2026_08_27.py` — 5 existing tests that
implicitly relied on the old default (not an explicit override) updated to pass
`ema_reversal_confirm_bars=2` explicitly, since they're testing the multi-bar confirmation
*mechanism* (still fully supported, just no longer the default) rather than "what the
default happens to be"; 1 new test added confirming the new default (1) fires immediately;
the main.py-wiring assertion updated 2→1; 2 window-sizing fixes (7000→7600, 6500→6900) for
the new, larger inserted comment block pushing subsequent literals further into the dict —
same recurring pattern as every other large-comment addition this session.
`test_code_review_2026_08_28.py` — 4 more tests specifically about *partial* (not-yet-
complete) confirmation-count bookkeeping, which only exists when `confirm_bars > 1`,
updated to pass `ema_reversal_confirm_bars=2` explicitly for the same reason. Full suite:
1213 passed, 3 skipped, 0 failed. `verify_invariants.py`: 57 passed, 1 warning
(pre-existing/environmental), 0 failed.

## 48. momentum_v1 — stall_exit_minutes tightened 15 → 10, revisiting the 2026-10-21 "pick a starting point, revisit based on results" directive

Same investigation pass as entries 46/47 (user: look for data-driven fixes from available
logs/trades, no waiting). This exact pattern was already found once, on 2026-10-21: a
43-trade review found positions whose premium NEVER traded above entry
(`option_mfe_pct` stuck at 0.0) were 0% win rate (20 trades, −₹56,207), while positions
with ANY favorable excursion were roughly breakeven. `stall_exit_minutes=15` was picked
then as "a reasonable starting point... NOT derived from precise data... revisit based on
observed results" — an explicit invitation this entry acts on.

At 69 trades with MFE data now (vs ~43 then), the same "never favorable" group has grown
to **39 trades (56.5% of all momentum_v1 trades)**, still 0% win rate, −₹121,189 total —
effectively this strategy's **entire** realized loss (strategy total: −₹135,061). The
group that showed any real favorable move at all is only mildly negative (−₹3,699, 30
trades). The stall-exit mechanism is identifying exactly the right group — it just isn't
cutting it early enough: checked actual hold times for this group, and the large majority
exit at almost exactly 15-16 minutes (the stall timer firing at its own threshold), with
MAE already −3% to −9% individually by then.

**Fix**: `stall_exit_minutes` lowered 15 → 10 (class default in `momentum.py`, no explicit
`api/main.py` override existed to also change). Two 5-minute bars is still enough to
distinguish a real move from instant noise — the same reasoning already used elsewhere in
this codebase for 2-bar confirmation windows — while cutting a third off the window this
group's losses accumulate in.

**Tests touched**: `test_momentum_v1_redesign_round2_2026_08_21.py` — the explicit
default-value assertion renamed/updated (`test_stall_exit_minutes_default_is_15` →
`test_stall_exit_minutes_default_is_10`), one boundary test's `minutes_since_entry`
adjusted 14.9 → 9.9 to stay just below the new threshold, one comment corrected. Tests
using an explicit `stall_exit_minutes=` override (configurability/disable tests,
`test_momentum_exit_attribution_2026_11_18.py`'s STALL_EXIT tag test) needed no changes.
Full suite: 1213 passed, 3 skipped, 0 failed. `verify_invariants.py`: 57 passed, 1 warning
(pre-existing/environmental), 0 failed.

## 49. ema_crossover_v1 — require_rs/mtf_strict reverted to False, closing out the 2026-10-29 experiment per its own stated conditions

User asked "why no intraday trades?" — investigated live rather than re-citing the regime
gate explanation. Current gate-audit snapshot: 41 ema_crossover_v1 candidates passed the
ADX gate, only **1** survived the RS (relative-strength) gate the same day — a 97.6%
rejection rate at this single filter. Cross-referenced against the ## 47 entry's own
finding: only 3 ema_crossover_v1 trades total in the 2.5 weeks since 2026-11-19.

Traced `require_rs`/`mtf_strict` to their origin: both were flipped `False → True` on
2026-10-29 (commit `7f46397`, explicit user instruction, "even if just 2-3 trades per day,
they should result in net profit") as a forward-looking experiment — a 191-trade review
that day found neither ADX nor RVOL discriminated winners from losers anymore (rolling-30
PF had collapsed to 0.073), so RS/MTF were tried as the two remaining "already-built"
levers that might cut volume toward a 2-3/day target while biasing toward stronger setups.
That commit's own comment states the exact revert condition: **"Revert to False if volume
collapses to ~0/day or the loss rate doesn't improve after a real sample."** Over a month
later, both halves of that OR condition are met — volume has collapsed far below even the
2-3/day target the experiment was aiming for, and the loss rate never improved (rolling-30
PF has sat around 0.1-0.12 ever since, nowhere near the pre-experiment 1.21). This was
simply never revisited once it quietly failed.

**Fix**: `require_rs` and `mtf_strict` both reverted to `False` in `api/main.py`'s
EMA_CROSSOVER config — undoing the 2026-10-29 experiment in full, exactly as its own
authors said to. The class-level defaults in `ema_crossover.py` were never touched by that
experiment (confirmed still `False` there) — this was purely an `api/main.py`-wiring-level
override that had drifted out of sync with its own stated exit criteria.

**Tests touched**: `test_ema_crossover_v1_redesign_2026_08_21.py`'s and
`test_third_review_2026_08_21.py`'s main.py-wiring assertions flipped back to `False`
(renamed to match); 3 window-sizing fixes (6300/5700/7700, up from 5800/5500/6900) for the
new, larger inserted comment block pushing subsequent literals further into the dict — the
same recurring pattern as every other large-comment addition this session. Full suite:
1213 passed, 3 skipped, 0 failed. `verify_invariants.py`: 57 passed, 1 warning
(pre-existing/environmental), 0 failed.

## 50. ema_crossover_v1 — stopped losing in-progress crossover confirmations to transient "UNKNOWN" regime blips

User asked (again) why NIFTY/BANKNIFTY still weren't trading despite the Dec 3 tick-routing
fix. Checked both ticks directly: BANKNIFTY genuinely healthy, NIFTY genuinely healthy too
now (`zerodha_live_ticks`, fresh), EMA20/50 close (both near a cross, low ADX ~11-12).
Checked logs for any NIFTY/BANKNIFTY signal activity and found something that explains more
than just the index question: both symbols repeatedly appear in
`"[ema_crossover_v1] on_pause: clearing pending signals for [...]"` log lines, each time
paired with `"RegimeSwitching: PAUSED ema_crossover_v1 — regime=UNKNOWN not in its allowed
set"` followed by a resume roughly 50-70 seconds later.

**Root cause**: `detect()` correctly publishes the literal string `"UNKNOWN"` (not a guess)
when VIX/NIFTY regime inputs are briefly unavailable (the 2026-09-15 fix this exact
behavior is documented under). But `enforce_regime_switching()` computed
`should_run = REGIME_STRATEGY_MAP.get("UNKNOWN", [])` — naturally empty, since `"UNKNOWN"`
isn't a real regime key — so it paused **every** currently-active strategy on even a
~60-second data blip. `ema_crossover_v1` is the only strategy listed under all 4 real
regime keys (TRENDING/RANGE_BOUND/VOLATILE/LOW_VOL) — there is no real regime it would
ever be excluded from, so pausing it on UNKNOWN protects against nothing. But
`on_pause()` destructively clears every symbol's in-progress multi-bar entry confirmation
(`_pending_signal`/`_pending_count`/`_pending_bar_key`) — confirmed live: 4 occurrences in
the prior 5 days, each wiping dozens of pending candidates (including NIFTY and BANKNIFTY,
both caught mid-confirmation) that then had to restart their 2-bar confirmation from zero.

**Fix**: `enforce_regime_switching()` now special-cases `regime == "UNKNOWN"` —
`should_run` becomes the intersection of every real regime's strategy list (currently just
`{ema_crossover_v1}`) instead of the empty set. A strategy eligible under every possible
real regime keeps running through a classification blip; any strategy that ISN'T
universally eligible (`credit_spread_v1`/`iron_condor_v1`/`momentum_v1`) still correctly
pauses on UNKNOWN exactly as before — the fix changes nothing for them.

**Tests touched**: `test_regime_detector.py` — the existing
`test_unknown_regime_blocks_all_new_entries_but_is_not_a_special_case_in_enforce` renamed
to `test_unknown_regime_still_pauses_a_strategy_not_eligible_in_every_real_regime` (same
assertion, now-accurate name and comment — `credit_spread_v1` correctly still pauses); 1
new test added confirming `ema_crossover_v1` specifically does NOT pause on UNKNOWN. The
two existing tests for a genuine Redis miss/error (`regime is None`, a different code path
entirely, untouched by this fix) needed no changes. Full suite: 1214 passed, 3 skipped, 0
failed. `verify_invariants.py`: 57 passed, 1 warning (pre-existing/environmental), 0
failed.

## 51. credit_spread_v1 — entry cutoff tightened 14:30 → 11:00 IST, a new lever beyond re-tuning existing gates

User asked directly whether there's scope to fine-tune or ADD something to tilt
credit_spread_v1 further toward profitable, rather than just re-checking existing gates.
Re-ran the full 37-trade history fresh rather than assuming the Dec 3 ADX-ceiling fix was
the only lever left.

**Two things checked and set aside** (no action, evidence too weak or already handled):
BULL_PUT vs BEAR_CALL asymmetry (73.3% win/+₹82,720 vs 42.9% win/−₹14,550) is real but the
BEAR_CALL side is still only 7 trades with no new ones since Nov 2 — not enough to act on
beyond what's already understood. The ADX[40,45) loss concentration found on Dec 3 is
confirmed even more clearly with the fuller dataset (7 trades, 43% win, −₹39,732) — but
already excluded going forward by the Dec 3 ceiling fix; it's still inside the rolling-30
window (explaining the recent PF dip to ~1.1) and will age out on its own over the next few
weeks as new, ADX-capped trades replace it.

**The new finding**: hour-of-day breakdown shows a sharp, consistent split that's been
sitting in the data the whole time. Hour=9 (market-open entries, 21 of 37 trades) is 85.7%
win, **+₹84,209 alone** — more than the strategy's entire lifetime total. Hour=10 (4
trades) is also net positive (+₹10,966). Every hour from 11 onward, combined, is a net
**loser** (12 trades, −₹27,006) despite one locally-positive hour within that span (12:00,
+₹4,337) — hour=13 alone is 0% win on 2 trades, −₹15,597. Individual hour buckets past
10am are thin (3-6 trades each), but the aggregate "after 10am" split (25 good vs 12 bad
trades) is a much more robust comparison than any single hour. Plausible mechanism: this
strategy's pool scorer picks its single best-ranked candidate fresh each cycle — the
earliest cycles of the trading day get first pick of the *entire* day's opportunity set,
while entries surviving into an already-skimmed, later-cycle pool are structurally weaker
leftovers, not a genuine time-of-day effect on the market itself.

**Fix**: the existing "no new entries after 14:30 IST" cutoff (added 2026-08-13, originally
just to leave room before EOD square-off) tightened to 11:00 IST. `iron_condor_v1`'s
identical, separately-coded cutoff left untouched — its own hour-of-day data shows no
equivalent "golden hour," every hour there is a net loser, so there's no evidence this
same lever applies to it.

**Tests touched**: new `test_credit_spread_entry_cutoff_2026_12_10.py` (2 tests: the new
11:00 boundary is in place and blocking, `iron_condor_v1`'s cutoff is confirmed untouched
at 14:30). `test_trade_review_fixes_2026_08_27.py`'s existing log-level test updated for
the new cutoff string (same assertion, just the literal text matched). Full suite: 1216
passed, 3 skipped, 0 failed. `verify_invariants.py`: 58 passed, 2 warnings
(pre-existing/environmental), 0 failed.

## 52. New minimum entry option premium floor (₹2) — live incident, kill switch tripped on "Max Daily Loss Reached"

The kill switch tripped today on the daily loss limit. Traced the single biggest
contributor: `ema_crossover_v1` entered `IDEA26DEC12PE` at ₹0.79 premium — a 71,475-lot
position (IDEA's own share price is ~₹11.59, so lot sizes are naturally huge to
compensate) — held 2 minutes, exited at ₹0.45 actual fill (the decision was made off a
stale ₹0.59 "current premium" the exit_reason string quoted, a real fill-vs-decision-price
gap on an illiquid contract), for −₹24,436.

**Checked how widespread this is — not a one-off.** Across the full trade history, **37
trades entered below ₹2 premium, spanning all four strategies, sum to −₹2,48,238 — over
30% of the system's entire lifetime realized loss.** Bucketed by entry price: `<₹1`
averages −₹6,748/trade; `₹1-2` averages −₹6,673/trade (5.3% win rate on 19 trades) — both
categorically worse than every other band (₹2-3 onward averages only −₹764 to −₹1,983).
`IDEA` alone appears 4 times across `momentum_v1`/`ema_crossover_v1` (−₹86,751 combined);
`SUZLON` 5 times in `ema_crossover_v1` (−₹20,355); `ONGC` repeatedly across
`credit_spread_v1`/`iron_condor_v1`.

**Root cause**: this matches `PaperBroker`'s own fill-simulation bucketing exactly
(`_fill_simulation()`'s docstring: options `≤₹1.00` get up to 15% extra slippage, `≤₹0.30`
up to 30% — the system already internally classifies these as genuinely illiquid). A tiny
absolute premium means a tiny absolute price move is simultaneously (a) a huge percentage
move, destabilizing every %-based stop/target this codebase relies on everywhere, and (b)
paired with a correspondingly enormous lot quantity to reach normal position sizing — the
combination is what turns a 2-minute hold into a 5-figure loss. The system had a
*simulated-realism* signal for "this is dangerous" the whole time; nothing was gating
entries on it.

**Fix**: new `_MIN_ENTRY_OPTION_PREMIUM = 2.0` class constant, checked at all three entry
points uniformly — the single-leg path (`ema_crossover_v1`/`momentum_v1`, right after the
real quote is confirmed), `credit_spread_v1`'s short leg, and `iron_condor_v1`'s both short
legs independently (either one being too cheap blocks the whole structure — confirmed live:
POWERGRID's put short leg at ₹1.01 was this strategy's single worst loss ever, −₹40,554).
New `OPTION_PREMIUM_TOO_LOW` rejection reason under the existing `option_quality_passed`
gate (already shared by the bid-ask-spread quality check, same convention).

**Tests touched**: `test_trade_quality_layer_2026_09_16.py` — 2 new behavioral tests (blocks
below the floor using the exact IDEA incident price, passes at exactly ₹2.00 — guard
against over-fixing); the existing `_FakeOptionQualityEngine` fixture needed the new class
constant bound (same `SimpleNamespace`-style binding gap hit before). New
`test_min_entry_premium_floor_2026_12_14.py` (5 source-inspection tests for
`credit_spread_v1`/`iron_condor_v1` — too deep a precondition chain for behavioral
coverage, same established convention — confirming both check their short leg(s), and run
before the more expensive liquidity check). Full suite: 1223 passed, 3 skipped, 0 failed.
`verify_invariants.py`: 58 passed, 2 warnings (pre-existing/environmental), 0 failed.

**Note**: kill switch is correctly still active live (`"Max Daily Loss Reached"`, confirmed
via direct API check, independent of what `verify_invariants.py`'s own snapshot showed) —
it re-derives from real DB state every cycle, not a one-time in-memory flag, so it will
immediately re-trip through this deploy's restart if today's loss condition still holds.
Deliberately not touched or reset as part of this fix.

## 53. iron_condor_v1 asymmetric put-wing risk control (2026-12-16, cross-strategy review)

User asked for a fix/add pass across all four strategies. Pulled the full 609-trade
history rather than re-checking already-known gates, and found a new, specific asymmetry
in `iron_condor_v1`'s 39 trades: **PUT-wing failures average −₹8,750/trade vs CALL-wing
failures averaging −₹3,008/trade — 2.9x worse per trade — despite PUT failing LESS often
(7 vs 13 times)**. Strike selection is confirmed symmetric (same delta targets both
sides, unchanged in this fix); the asymmetry tracks the market's own `market_direction`,
which has sat persistently BEARISH for weeks (see entry ## 39, the direction-neutral entry
filter) — when this market actually drops, the put wing is the one that blows through
hard.

**Fix**: `IronCondorStrategy` gets two new put-only, tighter risk parameters —
`put_stop_loss_multiple` (1.5x, vs the call wing's unchanged `stop_loss_multiple` 2.0x)
and `put_delta_breach_threshold` (0.35, vs the call wing's unchanged hardcoded 0.40). Both
consumed in the engine's condor-exit loop (`_check_condor_exits`) with a `getattr(...,
default)` fallback to the old symmetric value when no strategy instance is resolvable
(e.g. a test double with `active_strategies={}`) — zero behavior change for anything that
doesn't pass a real `IronCondorStrategy`. Call-wing thresholds are deliberately untouched;
this is a put-only tightening, not a general de-risking of the whole structure.

Also checked (same investigation pass, no code change yet):
- `momentum_v1`: since the 2026-10-22 TRENDING-only regime restriction, it's run
  **3.4% win rate (1 win in 29 trades), −₹65,094 total** — worse than its RANGE_BOUND-era
  average. Checked whether RVOL breakout-confirmation strength (weak "flat ≥0.3" tier vs
  strong "expansion ≥1.3" tier) explains it — both tiers show **0% win rate**, ruling that
  out as the lever. Two redesign rounds plus this regime restriction have not produced an
  edge in any regime tested. No new parameter change proposed here — flagged for an
  explicit keep/exclude-from-go-live decision rather than another tuning pass.
- `ema_crossover_v1`: losers are "wrong almost immediately" (avg MFE 1.83% before −10.37%
  MAE) — same signature as momentum_v1. The Dec 4 RANGE_BOUND ADX tightening (no-OR-rising
  bypass) is the right-shaped fix but only 2 days old (38 trades, 27.5% WR) — too early to
  grade. No hour-of-day lever exists here (every hour is a net loser, unlike
  credit_spread_v1) so no cutoff added.
- `credit_spread_v1`: rolling-30 PF at 0.859 (below the 1.0 tripwire). One outlier — the
  2026-11-11 LT trade lost −₹24,671 against roughly double its apparent defined-risk max
  for that wing width — checked two other large recent losers (JSWSTEEL, HINDALCO) and
  both stayed well inside their theoretical max loss, so this reads as a one-off
  fill/slippage issue on an illiquid leg, not a systemic flaw. No parameter change — per
  the existing monitoring plan, don't touch a strategy that's still net-positive lifetime
  on a 15-trade sample.

**Tests**: 4 new tests in `test_live_trading_engine.py` using the existing
`_FakeCondorExitEngine` harness — put wing at 1.6x sold price closes (above its new 1.5x
floor, below the call wing's unchanged 2.0x), the same 1.6x move on the call wing does
NOT close, the `active_strategies={}` fallback preserves the old symmetric 2.0x behavior,
and a source-inspection test for the delta-breach threshold (too deep a precondition
chain — real Black-Scholes delta via `_get_live_sigma` — to drive end-to-end, same
established convention as `test_gate_consolidation.py`). Full suite: 1227 passed, 3
skipped, 0 failed. `verify_invariants.py`: 58 passed, 2 warnings (pre-existing), 0 failed.
