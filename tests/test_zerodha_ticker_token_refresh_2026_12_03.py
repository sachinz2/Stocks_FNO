"""
ZerodhaTicker._retry_with_fresh_token() (2026-12-03, live incident, recurring
every 1-3 days).

A WebSocket disconnect (code 1006) occasionally gets a 403 on KiteTicker's
own automatic reconnect, even with a perfectly valid access token -- a known
Zerodha quirk when reconnecting too soon after a disconnect. _on_error()
closes the ticker and hands off to this retry loop, which polls Redis for a
token different from the one this process started with (the 08:30 daily
auth job writes a fresh one there every morning; this process's in-memory
self._access_token is just a snapshot from whenever it last booted, and is
never updated when the daily job runs).

Found live: this retry loop found Redis's fresh token immediately and
logged "reconnecting" -- but its OLD recovery path called self.start(),
which spins up a brand-new KiteTicker().connect() call IN THE SAME PROCESS.
KiteTicker runs on Twisted's global, process-wide reactor, which (per
api/main.py's self-heal watchdog's own long-documented history) can only be
started once per process -- a second connect() attempt in the same process
can silently never deliver another real callback. Ticks stayed dead for
~4-5 more minutes until the SEPARATE main watchdog (api/main.py) noticed and
did a full process exit anyway. Fixed: do the full-process-exit directly
here the moment a fresh token is found, instead of waiting for the slower,
separate watchdog to rediscover the same dead-reactor problem.
"""
import threading
from unittest.mock import MagicMock

import pytest

from src.market_data.zerodha_ticker import ZerodhaTicker


def _bare_ticker(access_token="old-token"):
    t = ZerodhaTicker.__new__(ZerodhaTicker)
    t._access_token = access_token
    t._redis = None
    t._redis_url = "redis://fake"
    t._retry_lock = threading.Lock()
    t._retry_in_progress = False
    return t


def test_exits_process_when_a_fresh_token_is_found(monkeypatch):
    t = _bare_ticker(access_token="old-token")
    fake_redis = MagicMock()
    fake_redis.get.return_value = "fresh-token"
    t._redis = fake_redis

    monkeypatch.setattr("time.sleep", lambda *_: None)
    exit_calls = []
    monkeypatch.setattr("os._exit", lambda code: exit_calls.append(code))
    start_calls = []
    monkeypatch.setattr(t, "start", lambda: start_calls.append(True))

    t._retry_with_fresh_token()

    assert exit_calls == [1], "must exit the process on finding a fresh token"
    assert start_calls == [], "must NOT reconnect in-process (dead-Twisted-reactor risk)"


def test_gives_up_after_max_attempts_without_a_fresh_token(monkeypatch):
    t = _bare_ticker(access_token="old-token")
    fake_redis = MagicMock()
    fake_redis.get.return_value = "old-token"  # never changes
    t._redis = fake_redis

    monkeypatch.setattr("time.sleep", lambda *_: None)
    exit_calls = []
    monkeypatch.setattr("os._exit", lambda code: exit_calls.append(code))
    import src.market_data.zerodha_ticker as zt_module
    monkeypatch.setattr(zt_module, "TOKEN_REFRESH_CHECK_MAX_ATTEMPTS", 3)

    t._retry_with_fresh_token()

    assert exit_calls == []
    assert fake_redis.get.call_count == 3


def test_a_redis_read_error_does_not_abort_the_retry_loop(monkeypatch):
    t = _bare_ticker(access_token="old-token")
    fake_redis = MagicMock()
    fake_redis.get.side_effect = [Exception("boom"), "fresh-token"]
    t._redis = fake_redis

    monkeypatch.setattr("time.sleep", lambda *_: None)
    exit_calls = []
    monkeypatch.setattr("os._exit", lambda code: exit_calls.append(code))

    t._retry_with_fresh_token()

    assert exit_calls == [1]
    assert fake_redis.get.call_count == 2


def test_retry_in_progress_flag_is_cleared_even_after_exit_is_mocked(monkeypatch):
    # In real life os._exit(1) never returns -- but if a test or any other
    # caller mocks it out, the `finally` block still runs, same as any
    # other exception path. Confirms the lock bookkeeping isn't skipped.
    t = _bare_ticker(access_token="old-token")
    fake_redis = MagicMock()
    fake_redis.get.return_value = "fresh-token"
    t._redis = fake_redis
    t._retry_in_progress = True

    monkeypatch.setattr("time.sleep", lambda *_: None)
    monkeypatch.setattr("os._exit", lambda code: None)

    t._retry_with_fresh_token()

    assert t._retry_in_progress is False


def test_schedule_token_refresh_retry_guards_against_concurrent_threads():
    t = _bare_ticker()
    t._retry_in_progress = True
    calls = []
    # If a second call were allowed through, it would spawn a real thread --
    # patching Thread lets us detect that without actually running one.
    import threading as _threading
    orig_thread = _threading.Thread
    _threading.Thread = lambda *a, **kw: calls.append(1) or MagicMock()
    try:
        t._schedule_token_refresh_retry()
    finally:
        _threading.Thread = orig_thread
    assert calls == [], "must not start a second retry thread while one is already in progress"
