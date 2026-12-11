"""Trial Shield A.3: opt-in, observation only; no blocking or external services."""
from __future__ import annotations

import hashlib
import hmac
import logging
import os

from sqlalchemy import text
from sqlalchemy.orm import Session

log = logging.getLogger(__name__)


def observation_secret() -> bytes | None:
    if os.getenv("LGD_TRIAL_SHIELD_MODE", "off").strip().lower() != "observe":
        return None
    secret = os.getenv("LGD_TRIAL_SHIELD_HMAC_SECRET", "").encode("utf-8")
    if len(secret) < 32:
        log.warning("Trial Shield observation disabled: missing or short secret")
        return None
    return secret


def pseudonym(secret: bytes, kind: str, value: str) -> str:
    if kind not in {"email", "activation"} or len(secret) < 32 or not value:
        raise ValueError("Invalid Trial Shield signal")
    return hmac.new(secret, ("lgd:trial:v1:" + kind + ":" + value).encode("utf-8"),
                    hashlib.sha256).hexdigest()


def _record_observation(db: Session, *, secret: bytes, email: str, activation_id: int) -> bool:
    clean_email = email.strip().lower()
    if not clean_email or activation_id <= 0:
        raise ValueError("Invalid activation context")
    email_key = pseudonym(secret, "email", clean_email)
    activation_key = pseudonym(secret, "activation", str(activation_id))

    # Serialize observations for the same signal across workers.
    # This is not a rate limit; A.4 will add trusted IP signals.
    lock_id = int.from_bytes(bytes.fromhex(email_key)[:8], "big", signed=True)
    db.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": lock_id})
    prior = db.execute(text("""
        SELECT COUNT(*) FROM public.trial_shield_attempts
        WHERE email_key = :email_key
          AND created_at >= CURRENT_TIMESTAMP - INTERVAL '30 days'
    """), {"email_key": email_key}).scalar_one()

    attempt_id = db.execute(text("""
        INSERT INTO public.trial_shield_attempts (activation_key, email_key)
        VALUES (:activation_key, :email_key)
        ON CONFLICT (activation_key) DO NOTHING
        RETURNING id
    """), {"activation_key": activation_key, "email_key": email_key}).scalar_one_or_none()
    if attempt_id is None:
        return False

    db.execute(text("""
        INSERT INTO public.trial_shield_decisions
            (attempt_id, mode, decision, prior_email_activations)
        VALUES (:attempt_id, 'observe', 'observed', :prior)
    """), {"attempt_id": attempt_id, "prior": int(prior)})
    return True


def observe_trial_activation(db: Session, *, email: str, activation_id: int) -> bool:
    """Called only after activation policy passes, before account creation.

    Successful observations commit with the account. Failed activations roll
    back the observation. Invalid links and paid accounts are not observed.
    No commit, no DDL, no raw email/token in storage or logs.
    """
    secret = observation_secret()
    if secret is None:
        return False
    try:
        # Keep observation failure isolated from the activation transaction.
        with db.begin_nested():
            return _record_observation(db, secret=secret, email=email, activation_id=activation_id)
    except Exception as exc:
        log.warning("Trial Shield observation unavailable: %s", type(exc).__name__)
        return False
