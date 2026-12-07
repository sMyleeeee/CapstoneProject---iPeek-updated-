"""
services/token_limiter.py
-------------------------
Shared in-process sliding 60-second Groq token budget.

Ask calls (rewrite, resolver, answer) reserve an estimate before each provider
call and settle it to the provider-reported total afterwards. The librarian
evaluation judge uses the same window but may only reserve tokens that leave a
full Ask reserve (ASK_EVAL_RESERVE_TOKENS) untouched, and only while no Ask is
in flight. That gives Ask priority: evaluation may wait, Ask never waits behind
evaluation.

Only log_eval_admission() logs here, and only numbers. Callers log reason
codes and numbers only.
"""
import threading
import time
from collections import deque

from config import (
    ASK_EVAL_MAX_CALL_TOKENS,
    ASK_EVAL_RESERVE_TOKENS,
    ASK_EVAL_TPM_BUDGET,
)


def clamp_eval_reserve(
    budget: int, reserve_tokens: int, max_call_tokens: int,
) -> int:
    """Clamp the Ask reserve so one judge call always fits an empty window.

    With budget > 0 the effective reserve is at most
    ``budget - max_call_tokens``. A budget of 0 or less disables the window,
    so the configured reserve is kept unchanged.
    """
    budget = int(budget)
    reserve = max(0, int(reserve_tokens))
    max_call = max(1, int(max_call_tokens))
    if budget <= 0:
        return reserve
    return max(0, min(reserve, budget - max_call))


class TokenLimiter:
    """Thread-safe sliding window of token events over `WINDOW_SECONDS`."""

    WINDOW_SECONDS = 60

    def __init__(self, budget: int, reserve_tokens: int = 0, clock=None,
                 sleeper=None):
        self.budget = int(budget)
        self.configured_reserve_tokens = max(0, int(reserve_tokens))
        self.max_call_tokens = max(1, int(ASK_EVAL_MAX_CALL_TOKENS))
        self.reserve_tokens = clamp_eval_reserve(
            self.budget, self.configured_reserve_tokens, self.max_call_tokens,
        )
        # Events are [recorded_at, tokens, kind]; `kind` is "ask" or "eval".
        self._events: deque[list] = deque()
        self._lock = threading.Lock()
        self._asks_in_flight = 0
        self._clock = clock or time.monotonic
        self._sleeper = sleeper or time.sleep

    # ── internal ────────────────────────────────────────────────────

    def _prune(self, now: float) -> None:
        while self._events and self._events[0][0] <= now - self.WINDOW_SECONDS:
            self._events.popleft()

    def _used(self) -> int:
        return sum(int(event[1]) for event in self._events)

    def _fits(self, tokens: int) -> bool:
        return self.budget <= 0 or self._used() + max(0, tokens) <= self.budget

    def eval_admission(self) -> dict:
        """Numbers-only diagnostic for startup logging.

        ``ok`` is False only when a positive budget can never admit one judge
        call even with an empty window and a zero reserve.
        """
        if self.budget <= 0:
            ok = True
        else:
            ok = self.max_call_tokens <= self.budget
        return {
            "ok": ok,
            "budget": self.budget,
            "reserve_configured": self.configured_reserve_tokens,
            "reserve_effective": self.reserve_tokens,
            "max_call": self.max_call_tokens,
            "admissible_call": (
                self.budget if self.budget <= 0
                else max(0, self.budget - self.reserve_tokens)
            ),
        }

    def log_eval_admission(self, logger) -> None:
        """Log one numbers-only WARNING when evaluation can never start."""
        info = self.eval_admission()
        if info["ok"]:
            return
        logger.warning(
            "Ask evaluation admission impossible "
            "(budget=%d reserve_configured=%d reserve_effective=%d "
            "max_call=%d admissible_call=%d)",
            info["budget"], info["reserve_configured"],
            info["reserve_effective"], info["max_call"],
            info["admissible_call"],
        )

    def _ask_capacity_wait(self, tokens: int) -> float | None:
        """Seconds until `tokens` fit, or None when it fits now."""
        if self.budget <= 0:
            return None
        excess = self._used() + max(0, tokens) - self.budget
        if excess <= 0:
            return None
        if not self._events:
            return None
        # Expire oldest events until the excess is gone.
        remaining = excess
        for recorded_at, amount, _kind in self._events:
            remaining -= int(amount)
            if remaining <= 0:
                return max(0.05, self.WINDOW_SECONDS
                           - (self._clock() - recorded_at) + 0.05)
        return float(self.WINDOW_SECONDS)

    # ── usage recording ─────────────────────────────────────────────

    def record(self, tokens: int | None) -> None:
        """Record already-spent tokens (never waits)."""
        if not tokens or tokens <= 0:
            return
        with self._lock:
            now = self._clock()
            self._prune(now)
            self._events.append([now, int(tokens), "record"])

    def settle(self, event, actual_tokens: int | None) -> None:
        if event is None:
            return
        with self._lock:
            event[1] = max(0, int(actual_tokens or 0))

    def clear(self) -> None:
        with self._lock:
            self._events.clear()
            self._asks_in_flight = 0

    # ── Ask priority ────────────────────────────────────────────────

    def begin_ask(self) -> None:
        with self._lock:
            self._asks_in_flight += 1

    def end_ask(self) -> None:
        with self._lock:
            if self._asks_in_flight > 0:
                self._asks_in_flight -= 1

    def asks_in_flight(self) -> int:
        with self._lock:
            return self._asks_in_flight

    def has_ask_capacity(self, tokens: int | None = None) -> bool:
        """True when the window can hold a full Ask right now."""
        amount = self.reserve_tokens if tokens is None else max(0, int(tokens))
        with self._lock:
            self._prune(self._clock())
            return self._fits(amount)

    def wait_for_ask_capacity(
        self, max_wait_seconds: float, tokens: int | None = None,
    ) -> tuple[bool, int]:
        """Wait up to `max_wait_seconds` for room for a full Ask.

        Returns (available, retry_after_seconds). `retry_after_seconds` is 0
        when available, otherwise the provider-window wait the caller should
        report to the client.
        """
        amount = self.reserve_tokens if tokens is None else max(0, int(tokens))
        deadline = self._clock() + max(0.0, float(max_wait_seconds))
        while True:
            with self._lock:
                now = self._clock()
                self._prune(now)
                wait = self._ask_capacity_wait(amount)
                if wait is None:
                    return True, 0
            if self._clock() >= deadline:
                # Report the provider window, clamped to at least 1 second.
                return False, max(1, min(int(wait) + 1, self.WINDOW_SECONDS))
            remaining = max(0.0, deadline - self._clock())
            self._sleeper(max(0.05, min(wait, remaining)))

    # ── reservations ────────────────────────────────────────────────

    def reserve(self, tokens: int, deadline: float | None = None,
                kind: str = "ask"):
        """Block until `tokens` fit, then reserve the estimate.

        Used for Ask calls (and any non-judge caller). Never blocked by the
        evaluation reserve, so Ask keeps priority.
        """
        estimate = max(0, int(tokens))
        while True:
            with self._lock:
                now = self._clock()
                self._prune(now)
                wait = self._ask_capacity_wait(estimate)
                if wait is None:
                    event = [now, estimate, kind]
                    self._events.append(event)
                    return event
            wait = max(0.05, wait)
            if deadline is not None and self._clock() + min(wait, 1.0) > deadline:
                raise LimiterTimeout()
            self._sleeper(min(wait, 1.0) if deadline is not None else wait)

    def eval_capacity_wait(self, tokens: int) -> float | None:
        """Seconds until a judge-sized call fits, or None when it fits now.

        Read-only: used by callers that waited for room and timed out, so
        their reported ``retry_after_seconds`` reflects the real window.
        """
        with self._lock:
            self._prune(self._clock())
            return self._ask_capacity_wait(
                max(0, int(tokens)) + self.reserve_tokens
            )

    def reserve_for_eval(self, tokens: int, deadline: float | None = None,
                         should_stop=None):
        """Reserve judge tokens only with the full Ask reserve untouched.

        Also waits while any Ask is in flight, so evaluation never competes
        with an active Ask. ``should_stop`` is polled on every loop (including
        while waiting on the budget) so a client abort or a newer Ask stops the
        wait within about one second instead of at the deadline.
        """
        estimate = max(0, int(tokens))
        while True:
            if should_stop is not None and should_stop():
                raise LimiterCancelled()
            with self._lock:
                now = self._clock()
                self._prune(now)
                if (
                    self._asks_in_flight == 0
                    and (
                        self.budget <= 0
                        or self._used() + estimate + self.reserve_tokens
                        <= self.budget
                    )
                ):
                    event = [now, estimate, "eval"]
                    self._events.append(event)
                    return event
                wait = self._ask_capacity_wait(estimate + self.reserve_tokens)
                if wait is None:
                    # Room exists but an Ask is in flight; poll briefly.
                    wait = 0.5
            wait = max(0.05, wait)
            if deadline is not None and self._clock() + min(wait, 1.0) > deadline:
                raise LimiterTimeout()
            self._sleeper(min(wait, 1.0) if deadline is not None else wait)


class LimiterTimeout(Exception):
    """Internal: the caller's deadline would pass before room is available."""


class LimiterCancelled(Exception):
    """Internal: the caller's should_stop() asked to abandon the wait."""


# Process-wide instance shared by Ask and evaluation. Tests may replace the
# service attribute, but production always uses this one.
shared_token_limiter = TokenLimiter(
    ASK_EVAL_TPM_BUDGET, reserve_tokens=ASK_EVAL_RESERVE_TOKENS,
)
