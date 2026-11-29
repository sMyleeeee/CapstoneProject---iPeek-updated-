"""
services/session_revocation.py
------------------------------
Minimal, in-process session invalidation for the logged-in password-change
flow.

There is no server-side session store and `sid` is otherwise informational,
so this keeps a small map of user_id -> (invalid_before_epoch, current_sid).
Tokens issued BEFORE the change are rejected; the sid that performed the
change stays valid so the caller is not logged out of the current tab.

This is deliberately memory-only (no schema change). It resets when the
process restarts, which is acceptable for the local single-process backend.
"""
import time

# user_id -> (invalid_before_epoch_seconds, sid_kept_valid)
_revocations: dict[int, tuple[int, str]] = {}


def revoke_other_sessions(user_id: int, current_sid: str | None) -> None:
    _revocations[int(user_id)] = (int(time.time()), current_sid or "")


def is_token_revoked(
    user_id: int,
    issued_at: int | None,
    sid: str | None,
) -> bool:
    entry = _revocations.get(int(user_id))
    if not entry:
        return False
    invalid_before, kept_sid = entry
    if sid and kept_sid and sid == kept_sid:
        return False
    if issued_at is None:
        return True
    return int(issued_at) < invalid_before
