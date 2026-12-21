"""Trial Shield A.6: authoritative decision ledger for new trial activations."""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from services.trial_email_service import classify_email_domain, UNAVAILABLE
from services.trial_risk_engine import assess, mailbox_identity, POLICY_VERSION
from services.trial_shield_service import pseudonym
from services.turnstile_service import required_for_trial

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Verdict:
    applied: str = "allow"
    retry_after: int = 0
    check_id: int | None = None


def _config():
    mode = os.getenv("LGD_TRIAL_SHIELD_MODE", "off").strip().lower()
    if mode == "off":
        return mode, None
    if mode not in {"observe", "enforce"}:
        raise HTTPException(503, detail="Vérification de sécurité indisponible.")
    secret = os.getenv("LGD_TRIAL_SHIELD_HMAC_SECRET", "").encode("utf-8")
    if len(secret) < 32 or (mode == "enforce" and not required_for_trial()):
        if mode == "observe":
            log.warning("Trial Shield observation disabled: missing secret")
            return "off", None
        raise HTTPException(503, detail="Vérification de sécurité indisponible.")
    return mode, secret


def _lock_signals(db, *keys):
    ids = {int.from_bytes(bytes.fromhex(key)[:8], "big", signed=True) for key in keys if key}
    for lock_id in sorted(ids):
        db.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": lock_id})


def _evaluate(db, *, mode, secret, email, activation_id, client_ip):
    if activation_id <= 0 or not email.strip():
        raise ValueError("Invalid activation context")
    activation_key = pseudonym(secret, "activation", str(activation_id))
    mailbox_key = pseudonym(secret, "mailbox", mailbox_identity(email))
    ip_key = pseudonym(secret, "ip", client_ip) if client_ip else None
    signal = classify_email_domain(email)
    if signal == UNAVAILABLE and mode == "enforce":
        raise HTTPException(503, detail="Vérification de sécurité indisponible. Réessaie.")

    # Lock before reading, so two simultaneous requests cannot both claim a
    # new mailbox or exceed a submission limit under READ COMMITTED.
    _lock_signals(db, activation_key, mailbox_key, ip_key)
    override_id = None
    if mode == "enforce":
        sticky = db.execute(text("""
            SELECT id, applied_decision FROM public.trial_shield_checks
            WHERE activation_key = :key AND applied_decision IN ('review', 'deny')
              AND created_at >= clock_timestamp() - INTERVAL '30 days'
            ORDER BY id DESC LIMIT 1
        """), {"key": activation_key}).mappings().one_or_none()
        if sticky:
            check_id = int(sticky["id"])
            if sticky["applied_decision"] == "deny":
                return Verdict("deny", check_id=check_id)
            event = db.execute(text("""
                SELECT id, action, expires_at > clock_timestamp() AS active
                FROM public.trial_shield_review_events
                WHERE check_id = :id ORDER BY id DESC LIMIT 1
            """), {"id": check_id}).mappings().one_or_none()
            if event and event["action"] == "deny":
                return Verdict("deny", check_id=check_id)
            if not event or event["action"] != "allow" or not event["active"]:
                return Verdict("review", check_id=check_id)
            override_id = int(event["id"])

    # Use one statement timestamp for all windows, after acquiring locks.
    mailbox = db.execute(text("""
        SELECT COUNT(*) FILTER (WHERE applied_decision = 'allow') AS grants,
               COUNT(*) FILTER (WHERE created_at >= statement_timestamp() - INTERVAL '10 minutes') AS recent
        FROM public.trial_shield_checks
        WHERE mailbox_key = :key
          AND created_at >= statement_timestamp() - INTERVAL '30 days'
    """), {"key": mailbox_key}).mappings().one()
    ip = None
    if ip_key:
        ip = db.execute(text("""
            SELECT COUNT(*) FILTER (WHERE created_at >= statement_timestamp() - INTERVAL '10 minutes') AS recent,
                   COUNT(*) FILTER (WHERE created_at >= statement_timestamp() - INTERVAL '24 hours') AS daily,
                   COUNT(*) FILTER (WHERE applied_decision = 'allow' AND created_at >= statement_timestamp() - INTERVAL '24 hours') AS grants_day,
                   COUNT(*) FILTER (WHERE applied_decision = 'allow') AS grants_week
            FROM public.trial_shield_checks
            WHERE ip_key = :key
              AND created_at >= statement_timestamp() - INTERVAL '7 days'
        """), {"key": ip_key}).mappings().one()
    risk = assess(email_signal=signal, prior_grants=int(mailbox["grants"]),
                  mailbox_10m=int(mailbox["recent"]),
                  ip_10m=int(ip["recent"]) if ip else None,
                  ip_24h=int(ip["daily"]) if ip else None,
                  ip_grants_24h=int(ip["grants_day"]) if ip else None,
                  ip_grants_7d=int(ip["grants_week"]) if ip else None)

    # An administrative exception can resolve a review, never a prior-grant
    # denial, rate limit, invalid activation or mandatory Turnstile failure.
    reasons = list(risk.reasons)
    recommended = risk.decision
    if override_id is not None and recommended in {"review", "allow"}:
        recommended = "allow"
        reasons.append("admin_review_authorized")
    else:
        override_id = None
    applied = recommended if mode == "enforce" else "allow"
    # Repeated throttled requests do not create rows or extend the window.
    # This also bounds the ledger for the same mailbox or trusted IP.
    if applied == "rate_limited":
        return Verdict(applied, risk.retry_after)

    check_id = db.execute(text("""
        INSERT INTO public.trial_shield_checks
        (activation_key, mailbox_key, ip_key, email_signal, mode, policy_version,
         risk_score, recommended_decision, applied_decision, reason_codes,
         prior_mailbox_grants, mailbox_attempts_10m, ip_attempts_10m, ip_attempts_24h,
         ip_grants_24h, ip_grants_7d, review_event_id)
        VALUES (:activation, :mailbox, :ip, :signal, :mode, :version, :score,
                :recommended, :applied, CAST(:reasons AS JSONB),
                :grants, :recent, :ip_recent, :ip_daily, :ip_grants_day, :ip_grants_week, :event_id)
        RETURNING id
    """), {"activation": activation_key, "mailbox": mailbox_key, "ip": ip_key,
           "signal": signal, "mode": mode, "version": POLICY_VERSION, "score": risk.score,
           "recommended": recommended, "applied": applied, "reasons": json.dumps(reasons),
           "event_id": override_id,
           "grants": int(mailbox["grants"]), "recent": int(mailbox["recent"]),
           "ip_recent": int(ip["recent"]) if ip else None,
           "ip_daily": int(ip["daily"]) if ip else None,
           "ip_grants_day": int(ip["grants_day"]) if ip else None,
           "ip_grants_week": int(ip["grants_week"]) if ip else None}).scalar_one()
    return Verdict(applied, check_id=int(check_id))


def evaluate_trial_activation(db: Session, *, email: str, activation_id: int,
                              client_ip: str | None = None) -> Verdict:
    mode, secret = _config()
    if mode == "off":
        return Verdict()
    try:
        # Keep the ledger in the outer account transaction. A successful allow
        # row is a grant only when the account transaction commits.
        with db.begin_nested():
            return _evaluate(db, mode=mode, secret=secret, email=email,
                             activation_id=activation_id, client_ip=client_ip)
    except HTTPException:
        raise
    except Exception as exc:
        log.warning("Trial Shield decision unavailable: %s", type(exc).__name__)
        if mode == "observe":
            return Verdict()
        raise HTTPException(503, detail="Vérification de sécurité indisponible. Réessaie.") from None
