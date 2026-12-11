"""Trial Shield A.3: opt-in, observation only; no blocking or external services."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os

from sqlalchemy import text
from sqlalchemy.orm import Session

from services.trial_email_service import classify_email_domain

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
    if kind not in {"email", "activation", "ip", "mailbox", "phone", "sms_activation", "sms_ip"} or len(secret) < 32 or not value:
        raise ValueError("Invalid Trial Shield signal")
    return hmac.new(secret, ("lgd:trial:v1:" + kind + ":" + value).encode("utf-8"),
                    hashlib.sha256).hexdigest()


def _record_observation(db: Session, *, secret: bytes, email: str, activation_id: int, client_ip: str | None = None) -> bool:
    clean_email = email.strip().lower()
    if not clean_email or activation_id <= 0:
        raise ValueError("Invalid activation context")
    email_key = pseudonym(secret, "email", clean_email)
    activation_key = pseudonym(secret, "activation", str(activation_id))

    email_signal = classify_email_domain(clean_email)
    ip_key = pseudonym(secret, "ip", client_ip) if client_ip else None
    # Acquire locks in a stable order across workers and signals.
    lock_ids = {int.from_bytes(bytes.fromhex(key)[:8], "big", signed=True)
                for key in (email_key, ip_key) if key}
    for lock_id in sorted(lock_ids):
        db.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": lock_id})
    prior = db.execute(text("""
        SELECT COUNT(*) FROM public.trial_shield_attempts
        WHERE email_key = :email_key
          AND created_at >= CURRENT_TIMESTAMP - INTERVAL '30 days'
    """), {"email_key": email_key}).scalar_one()

    ip_24h = ip_7d = None
    if ip_key:
        counts = db.execute(text("""
            SELECT COUNT(*) FILTER (WHERE created_at >= CURRENT_TIMESTAMP - INTERVAL '24 hours') AS h24,
                   COUNT(*) AS d7
            FROM public.trial_shield_attempts
            WHERE ip_key = :ip_key AND created_at >= CURRENT_TIMESTAMP - INTERVAL '7 days'
        """), {"ip_key": ip_key}).mappings().one()
        ip_24h, ip_7d = int(counts["h24"]), int(counts["d7"])

    attempt_id = db.execute(text("""
        INSERT INTO public.trial_shield_attempts (activation_key, email_key, ip_key)
        VALUES (:activation_key, :email_key, :ip_key)
        ON CONFLICT (activation_key) DO NOTHING
        RETURNING id
    """), {"activation_key": activation_key, "email_key": email_key, "ip_key": ip_key}).scalar_one_or_none()
    if attempt_id is None:
        return False

    db.execute(text("""
        INSERT INTO public.trial_shield_decisions
            (attempt_id, mode, decision, prior_email_activations,
             prior_ip_activations_24h, prior_ip_activations_7d, reason_codes)
        VALUES (:attempt_id, 'observe', 'observed', :prior, :ip_24h, :ip_7d,
                CAST(:reasons AS JSONB))
    """), {"attempt_id": attempt_id, "prior": int(prior), "ip_24h": ip_24h, "ip_7d": ip_7d,
           "reasons": json.dumps([email_signal])})
    return True


def observe_trial_activation(db: Session, *, email: str, activation_id: int, client_ip: str | None = None) -> bool:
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
            return _record_observation(db, secret=secret, email=email, activation_id=activation_id, client_ip=client_ip)
    except Exception as exc:
        log.warning("Trial Shield observation unavailable: %s", type(exc).__name__)
        return False
