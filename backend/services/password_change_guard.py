"""
services/password_change_guard.py
---------------------------------
Tracks wrong `current_password` attempts for the logged-in password-change
endpoints so guessing is bounded even though the endpoint is authenticated.

Memory-only on purpose: no schema change, and the existing OTP cooldown is
reused for the lockout window. Only counts/timestamps are held here — never
a password.
"""
import time

from config import OTP_MAX_ATTEMPTS, OTP_RESEND_COOLDOWN_SECONDS

_failures: dict[int, list[float]] = {}
_locked_until: dict[int, float] = {}


def retry_after_seconds(user_id: int) -> int:
    """Seconds left in the current lockout, or 0 when not locked."""
    until = _locked_until.get(int(user_id))
    if not until:
        return 0
    remaining = int(until - time.monotonic())
    if remaining <= 0:
        _locked_until.pop(int(user_id), None)
        return 0
    return remaining + 1


def record_failure(user_id: int) -> None:
    """Count one wrong current password; lock the user out once the attempt
    cap is reached, then clear the counter for the next window."""
    uid = int(user_id)
    now = time.monotonic()
    bucket = _failures.setdefault(uid, [])
    bucket.append(now)
    if len(bucket) >= OTP_MAX_ATTEMPTS:
        _locked_until[uid] = now + OTP_RESEND_COOLDOWN_SECONDS
        bucket.clear()


def clear(user_id: int) -> None:
    uid = int(user_id)
    _failures.pop(uid, None)
    _locked_until.pop(uid, None)
