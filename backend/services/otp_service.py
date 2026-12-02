"""
services/otp_service.py
-------------------------
Handles OTP generation, storage/verification, and emailing — for the
Gmail-based registration flow.

Uses only Python's standard library (secrets, hashlib, smtplib, email) —
no new pip dependencies needed.

smtplib is synchronous/blocking, so the actual send is wrapped in
asyncio.to_thread(), matching the async-first pattern used everywhere
else in this codebase (ingestor.py, vectorstore.py, reranker.py).
"""
import asyncio
import hashlib
import logging
import secrets
import smtplib
from datetime import datetime, timedelta
from email.mime.text import MIMEText

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import (
    SMTP_HOST, SMTP_PORT, SMTP_USERNAME, SMTP_PASSWORD,
    OTP_EXPIRE_MINUTES, OTP_MAX_ATTEMPTS, OTP_RESEND_COOLDOWN_SECONDS,
    STUDENT_EMAIL_DOMAIN, STAFF_EMAIL_DOMAIN, LIBRARIAN_EMAILS,
)
from models import OTPVerification, RoleEnum

logger = logging.getLogger(__name__)

# OTP purposes: a code issued for one purpose can never verify another.
PURPOSE_REGISTRATION = "registration"
PURPOSE_PASSWORD_RESET = "password_reset"
PURPOSE_PASSWORD_CHANGE = "password_change"
VALID_PURPOSES = {
    PURPOSE_REGISTRATION, PURPOSE_PASSWORD_RESET, PURPOSE_PASSWORD_CHANGE,
}


class OTPError(ValueError):
    """ValueError carrying a stable reason code for API callers.

    `str(exc)` stays the human-safe message the existing registration and
    reset routes already return; `reason` is used by the change-password
    routes. Never contains a code, password or email body.
    """

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def _clean_purpose(purpose: str) -> str:
    if purpose not in VALID_PURPOSES:
        raise ValueError("Invalid OTP purpose")
    return purpose


def determine_role_from_email(email: str) -> RoleEnum:
    """
    Derives the account role from the institutional email — this is the
    actual access-control decision, not a client-supplied field.

    @students.isatu.edu.ph -> student
    @isatu.edu.ph          -> librarian, IF the address is on the
                               LIBRARIAN_EMAILS allowlist (config.py /
                               .env) — otherwise REJECTED.

    iPeek has exactly two roles: student and librarian. The allowlist
    step exists because the domain alone can't distinguish an actual
    librarian from other staff; anyone not on it is refused at the OTP
    request (400) instead of being given a faculty account.

    Raises ValueError for any other address/domain. Called both before
    sending an OTP (so we never email an ineligible address) and again at
    registration (so the role can never be spoofed by the client).
    """
    email_lower = email.strip().lower()
    if email_lower.endswith(STUDENT_EMAIL_DOMAIN):
        return RoleEnum.student
    if email_lower.endswith(STAFF_EMAIL_DOMAIN) and email_lower in LIBRARIAN_EMAILS:
        return RoleEnum.librarian
    raise ValueError("Only student school emails can register")


def _hash_code(code: str) -> str:
    """SHA-256 is sufficient here (not bcrypt) — OTPs are short-lived
    (10 min) and rate-limited, unlike passwords which must resist
    offline cracking indefinitely."""
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def _generate_code() -> str:
    """6-digit numeric code, cryptographically random (not random.randint,
    which is predictable and unsuitable for anything security-relevant)."""
    return f"{secrets.randbelow(1_000_000):06d}"


def _send_email_sync(to_email: str, code: str) -> None:
    """Blocking SMTP send — always call via asyncio.to_thread(), never
    directly from an async route."""
    msg = MIMEText(
        f"Your iPeek verification code is: {code}\n\n"
        f"This code expires in {OTP_EXPIRE_MINUTES} minutes. "
        f"If you didn't request this, you can ignore this email."
    )
    msg["Subject"] = "iPeek — Your verification code"
    msg["From"] = SMTP_USERNAME
    msg["To"] = to_email

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
        server.starttls()
        server.login(SMTP_USERNAME, SMTP_PASSWORD)
        server.send_message(msg)


def _send_password_email_sync(to_email: str, password: str) -> None:
    """Delivers the auto-generated password ONCE, right after account
    creation. Blocking SMTP send — always call via asyncio.to_thread().
    SECURITY: the plaintext password lives only in this message body —
    never logged, never in the subject, never stored anywhere."""
    msg = MIMEText(
        f"Your iPeek account has been created.\n\n"
        f"Email: {to_email}\n"
        f"Password: {password}\n\n"
        f"After your first login, change this password from your Profile "
        f"page, then delete this email.\n"
        f"If you didn't create this account, please contact the library."
    )
    msg["Subject"] = "iPeek — Your account password"
    msg["From"] = SMTP_USERNAME
    msg["To"] = to_email

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
        server.starttls()
        server.login(SMTP_USERNAME, SMTP_PASSWORD)
        server.send_message(msg)


def _send_password_changed_notice_sync(to_email: str) -> None:
    """Short notice after a logged-in password change. Contains NO password
    or OTP. Blocking SMTP send — always call via asyncio.to_thread()."""
    msg = MIMEText(
        "Your iPeek password was changed.\n\n"
        "If you made this change, no action is needed. If you did not, "
        "contact the library immediately."
    )
    msg["Subject"] = "iPeek — Your password was changed"
    msg["From"] = SMTP_USERNAME
    msg["To"] = to_email

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
        server.starttls()
        server.login(SMTP_USERNAME, SMTP_PASSWORD)
        server.send_message(msg)


def _send_password_reset_email_sync(to_email: str, password: str) -> None:
    """Self-service reset: delivers the NEW generated password. Blocking —
    always call via asyncio.to_thread(). SECURITY: the plaintext password
    lives only in this message body — never logged, never in the subject,
    never stored anywhere."""
    msg = MIMEText(
        f"Your iPeek password has been reset.\n\n"
        f"Email: {to_email}\n"
        f"New password: {password}\n\n"
        f"Sign in and change this password from your Profile page, then "
        f"delete this email.\n"
        f"If you didn't request this reset, contact the library immediately."
    )
    msg["Subject"] = "iPeek — Your password was reset"
    msg["From"] = SMTP_USERNAME
    msg["To"] = to_email

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
        server.starttls()
        server.login(SMTP_USERNAME, SMTP_PASSWORD)
        server.send_message(msg)


class OTPService:

    async def request_otp(
        self,
        email: str,
        db: AsyncSession,
        purpose: str = PURPOSE_REGISTRATION,
        validate_role: bool = True,
    ) -> None:
        # Normalized here too (not just at the schema layer) so this
        # method is safe to call from anywhere, not only via the route.
        email = email.strip().lower()
        purpose = _clean_purpose(purpose)

        # Validated FIRST — never send an OTP to a non-institutional
        # address, and fail fast with a clear message instead of
        # silently "succeeding" for an address that could never register.
        # The password-change flow skips this: the address comes from an
        # existing account row, and role derivation is irrelevant there.
        if validate_role:
            determine_role_from_email(email)

        # Per-(email, purpose) resend cooldown: a code issued less than
        # OTP_RESEND_COOLDOWN_SECONDS ago must not be replaced yet. Prevents
        # mail-bombing one address and keeps purposes independent.
        result = await db.execute(
            select(OTPVerification)
            .where(
                OTPVerification.email == email,
                OTPVerification.purpose == purpose,
                OTPVerification.verified == False,  # noqa: E712
            )
            .order_by(OTPVerification.created_at.desc())
        )
        pending = list(result.scalars().all())
        newest = pending[0] if pending else None
        if newest and newest.created_at:
            elapsed = (datetime.utcnow() - newest.created_at).total_seconds()
            if 0 <= elapsed < OTP_RESEND_COOLDOWN_SECONDS:
                wait = int(OTP_RESEND_COOLDOWN_SECONDS - elapsed) + 1
                raise OTPError(
                    "otp_cooldown",
                    f"Please wait {wait} seconds before requesting another code.",
                )

        code = _generate_code()

        # Invalidate any previous unverified OTPs for this email+purpose so
        # only the newest code for that purpose is valid. Other purposes are
        # left untouched.
        for old in pending:
            await db.delete(old)

        record = OTPVerification(
            email=email,
            purpose=purpose,
            code_hash=_hash_code(code),
            expires_at=datetime.utcnow() + timedelta(minutes=OTP_EXPIRE_MINUTES),
        )
        db.add(record)
        await db.commit()

        try:
            await asyncio.to_thread(_send_email_sync, email, code)
        except Exception as e:
            logger.error(f"Failed to send OTP email to {email}: {e}")
            raise OTPError(
                "email_failed",
                "Could not send verification email. Please try again.",
            )

    async def verify_otp(
        self,
        email: str,
        code: str,
        db: AsyncSession,
        purpose: str = PURPOSE_REGISTRATION,
    ) -> bool:
        email = email.strip().lower()
        purpose = _clean_purpose(purpose)

        result = await db.execute(
            select(OTPVerification)
            .where(
                OTPVerification.email == email,
                OTPVerification.purpose == purpose,
                OTPVerification.verified == False,  # noqa: E712
            )
            .order_by(OTPVerification.created_at.desc())
        )
        record = result.scalars().first()

        if not record:
            raise OTPError(
                "otp_required",
                "No pending verification for this email. Please request a new code.",
            )

        if datetime.utcnow() > record.expires_at:
            raise OTPError(
                "otp_expired",
                "This code has expired. Please request a new one.",
            )

        if record.attempts >= OTP_MAX_ATTEMPTS:
            raise OTPError(
                "otp_too_many_attempts",
                "Too many incorrect attempts. Please request a new code.",
            )

        if not secrets.compare_digest(_hash_code(code), record.code_hash):
            record.attempts += 1
            await db.commit()
            raise OTPError("otp_invalid", "Incorrect code.")

        record.verified = True
        await db.commit()
        return True

    async def send_generated_password_email(self, to_email: str, password: str) -> None:
        """Emails the freshly generated password to the verified address.
        Raises ValueError on failure so the caller can roll back account
        creation — never leave a user with an unknown password."""
        try:
            await asyncio.to_thread(_send_password_email_sync, to_email, password)
        except Exception as e:
            # Log the address and the exception only — NEVER the password.
            logger.error(f"Failed to send password email to {to_email}: {e}")
            raise ValueError(
                "We couldn't email your password, so no account was created. "
                "Please try verifying again."
            )

    async def send_password_reset_email(self, to_email: str, password: str) -> None:
        """Emails the NEW password generated by a self-service reset. Raises
        ValueError on failure so the caller can roll back the password change
        and keep the old password working."""
        try:
            await asyncio.to_thread(_send_password_reset_email_sync, to_email, password)
        except Exception as e:
            # Log the address and the exception only — NEVER the password.
            logger.error(f"Failed to send password-reset email to {to_email}: {e}")
            raise ValueError("Could not send the new password by email.")

    async def send_password_changed_notice(self, to_email: str) -> None:
        """Best-effort notice after a logged-in password change. Never
        contains the password or the OTP."""
        try:
            await asyncio.to_thread(_send_password_changed_notice_sync, to_email)
        except Exception:
            # Reason code only — no address, subject or body.
            logger.warning("Password-change notice email failed (reason=email_failed)")

    async def consume(
        self,
        email: str,
        db: AsyncSession,
        purpose: str = PURPOSE_REGISTRATION,
    ) -> None:
        """Deletes every OTP row for this email+purpose after a successful
        flow (and when a flow cannot proceed) so a code is single-use."""
        email = email.strip().lower()
        purpose = _clean_purpose(purpose)
        result = await db.execute(
            select(OTPVerification).where(
                OTPVerification.email == email,
                OTPVerification.purpose == purpose,
            )
        )
        for record in result.scalars().all():
            await db.delete(record)
        await db.commit()

    async def unconsume(
        self,
        email: str,
        db: AsyncSession,
        purpose: str = PURPOSE_REGISTRATION,
    ) -> None:
        """Rolls a verified OTP back to unverified so the same code can be
        re-submitted (used when account creation fails after verification,
        e.g. the password email could not be sent)."""
        email = email.strip().lower()
        purpose = _clean_purpose(purpose)
        result = await db.execute(
            select(OTPVerification)
            .where(
                OTPVerification.email == email,
                OTPVerification.purpose == purpose,
                OTPVerification.verified == True,  # noqa: E712
            )
            .order_by(OTPVerification.created_at.desc())
        )
        record = result.scalars().first()
        if record:
            record.verified = False
            await db.commit()

    async def is_email_verified(
        self,
        email: str,
        db: AsyncSession,
        purpose: str = PURPOSE_REGISTRATION,
    ) -> bool:
        """Called by /auth/register to confirm this email completed OTP
        verification before an account is created."""
        email = email.strip().lower()
        purpose = _clean_purpose(purpose)

        result = await db.execute(
            select(OTPVerification)
            .where(
                OTPVerification.email == email,
                OTPVerification.purpose == purpose,
                OTPVerification.verified == True,  # noqa: E712
            )
            .order_by(OTPVerification.created_at.desc())
        )
        record = result.scalars().first()
        # Verified OTPs are only valid to redeem for a short window after
        # verification — reuse the same expiry so a verified-but-old
        # record can't be used to register weeks later.
        if not record:
            return False
        return datetime.utcnow() <= record.expires_at + timedelta(minutes=OTP_EXPIRE_MINUTES)


otp_service = OTPService()