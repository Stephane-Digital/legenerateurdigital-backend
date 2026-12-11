"""A.8: internal SMS orchestration, intentionally not exposed to HTTP yet.

Call only after a validated new trial link, Turnstile and verified ingress.
The future HTTP integration must derive activation_id server-side and never
accept it from the caller. No raw phone number or OTP is stored.
"""
from __future__ import annotations

import ipaddress
import os
import re

from fastapi import HTTPException
from sqlalchemy import text

from services import twilio_verify_service as provider
from services.trial_shield_service import pseudonym

# A separate advisory lock namespace for the global outbound SMS budget.
_BUDGET_LOCK = 748121084


def normalize_phone(value: str) -> str:
    """Initial scope: metropolitan French mobile format, not proof of ownership."""
    if not isinstance(value, str) or len(value) > 40:
        raise HTTPException(400, detail="Numéro de téléphone invalide.")
    clean = re.sub(r"[ .()\-]", "", value.strip())
    if clean.startswith("00"):
        clean = "+" + clean[2:]
    if re.fullmatch(r"0[67][0-9]{8}", clean):
        clean = "+33" + clean[1:]
    if not re.fullmatch(r"\+33[67][0-9]{8}", clean):
        raise HTTPException(400, detail="Utilise un numéro mobile français au format +33.")
    return clean


def _secret() -> bytes:
    secret = os.getenv("LGD_TRIAL_SMS_HMAC_SECRET", "").encode("utf-8")
    if len(secret) < 32:
        raise HTTPException(503, detail="Vérification SMS non configurée.")
    return secret


def _keys(activation_id: int, phone: str):
    if not isinstance(activation_id, int) or activation_id <= 0:
        raise HTTPException(400, detail="Dossier de vérification invalide.")
    secret = _secret()
    return pseudonym(secret, "sms_activation", str(activation_id)), pseudonym(secret, "phone", phone)


def start_trial_sms(session_factory, *, activation_id: int, phone: str, trusted_ip: str) -> int:
    """Reserve and commit a send slot before any outbound provider call.

    No automatic retries. A timeout/failure still consumes the reserved budget.
    Requires a server-resolved IP; no untrusted forwarded header.
    """
    config = provider.live_config()
    normalized = normalize_phone(phone)
    activation_key, phone_key = _keys(activation_id, normalized)
    try:
        addr = ipaddress.ip_address(trusted_ip)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        if not addr.is_global or addr.is_multicast or addr.is_reserved or "%" in str(addr):
            raise ValueError("Untrusted address")
    except (ValueError, TypeError):
        raise HTTPException(503, detail="Vérification SMS indisponible.") from None
    ip_key = pseudonym(_secret(), "sms_ip", addr.compressed)
    with session_factory() as db:
        with db.begin():
            db.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": _BUDGET_LOCK})
            already_granted = db.execute(text("""
                SELECT EXISTS (SELECT 1 FROM public.trial_shield_phone_grants
                    WHERE phone_key=:phone OR activation_key=:activation)
            """), {"phone":phone_key,"activation":activation_key}).scalar_one()
            if already_granted:
                raise HTTPException(403, detail="Un essai a déjà été associé à cette vérification. Contacte le support LGD.")
            counts = db.execute(text("""
                SELECT COUNT(*) AS total,
                  COUNT(*) FILTER (WHERE phone_key=:phone) AS phone_count,
                  COUNT(*) FILTER (WHERE activation_key=:activation) AS activation_count,
                  COUNT(*) FILTER (WHERE ip_key=:ip) AS ip_count,
                  COUNT(*) FILTER (WHERE (phone_key=:phone OR activation_key=:activation)
                    AND created_at >= statement_timestamp()-INTERVAL '60 seconds') AS recent,
                  COUNT(*) FILTER (WHERE phone_key=:phone AND activation_key<>:activation
                    AND created_at >= statement_timestamp()-INTERVAL '10 minutes') AS other_recent
                FROM public.trial_shield_sms_attempts
                WHERE created_at >= statement_timestamp()-INTERVAL '24 hours'
            """), {"phone":phone_key,"activation":activation_key,"ip":ip_key}).mappings().one()
            if (counts["total"] >= config.daily_limit or counts["phone_count"] >= 3
                    or counts["activation_count"] >= 3 or counts["ip_count"] >= 5
                    or counts["recent"] or counts["other_recent"]):
                raise HTTPException(429, detail="Limite de vérification SMS atteinte. Réessaie plus tard.")
            attempt_id = db.execute(text("""
                INSERT INTO public.trial_shield_sms_attempts(activation_key,phone_key,ip_key)
                VALUES (:activation,:phone,:ip) RETURNING id
            """), {"activation":activation_key,"phone":phone_key,"ip":ip_key}).scalar_one()
    # The independent transaction has committed the budget reservation.
    # An ambiguous provider timeout is NOT retried automatically.
    sid = provider._start(config, normalized)
    with session_factory() as db:
        with db.begin():
            # A resend can return the same Twilio SID. Keep its original binding;
            # never associate a provider SID with a different activation/phone.
            existing = db.execute(text("""
                SELECT id,activation_key,phone_key,status FROM public.trial_shield_sms_attempts
                WHERE verification_sid=:sid FOR UPDATE
            """), {"sid":sid}).mappings().one_or_none()
            if existing:
                if (existing["activation_key"] != activation_key or existing["phone_key"] != phone_key
                        or existing["status"] != "pending"):
                    raise HTTPException(409, detail="Vérification SMS déjà associée à un dossier.")
                return int(existing["id"])
            result = db.execute(text("""
                UPDATE public.trial_shield_sms_attempts
                SET verification_sid=:sid,status='pending',
                    expires_at=created_at+INTERVAL '10 minutes'
                WHERE id=:id AND status='reserved'
                  AND created_at > clock_timestamp()-INTERVAL '10 minutes'
            """), {"sid":sid,"id":attempt_id})
            if result.rowcount != 1:
                raise HTTPException(409, detail="Vérification SMS indisponible.")
    return int(attempt_id)


def check_trial_sms(session_factory, *, activation_id: int, attempt_id: int, phone: str, code: str) -> bool:
    config = provider.live_config()
    normalized = normalize_phone(phone)
    activation_key, phone_key = _keys(activation_id, normalized)
    if not isinstance(code,str) or not re.fullmatch(r"[0-9]{6}",code):
        raise HTTPException(400, detail="Code SMS invalide.")
    # Reserve one check in an independent transaction; concurrent checks fail.
    with session_factory() as db:
        with db.begin():
            sid = db.execute(text("""
                UPDATE public.trial_shield_sms_attempts
                SET status='checking',check_count=check_count+1
                WHERE id=:id AND activation_key=:activation AND phone_key=:phone
                  AND status='pending' AND expires_at>clock_timestamp() AND check_count<5
                RETURNING verification_sid
            """), {"id":attempt_id,"activation":activation_key,"phone":phone_key}).scalar_one_or_none()
            if not sid:
                raise HTTPException(400, detail="Vérification SMS invalide ou expirée.")
    # If the provider call raises, the attempt remains 'checking' and expires.
    # No automatic retry of an ambiguous verification.
    approved = provider._check(config, normalized, sid, code)
    with session_factory() as db:
        with db.begin():
            result = db.execute(text("""
                UPDATE public.trial_shield_sms_attempts
                SET status=CASE WHEN :approved THEN 'approved' ELSE 'pending' END,
                    approved_at=CASE WHEN :approved THEN clock_timestamp() ELSE NULL END
                WHERE id=:id AND activation_key=:activation AND phone_key=:phone
                  AND status='checking' AND expires_at>clock_timestamp()
            """), {"id":attempt_id,"activation":activation_key,"phone":phone_key,"approved":approved})
            if result.rowcount != 1:
                raise HTTPException(400, detail="Vérification SMS expirée.")
    return approved


def reserve_verified_phone(db, *, activation_id: int, attempt_id: int, phone: str) -> None:
    """Future activation hook: reserve exactly one trial per retained phone key.

    No provider call and no commit. Caller must already hold the valid trial
    activation lock and apply all other security controls. Roll back together
    with account/quota creation on failure. Never accept a client approval flag.
    """
    provider.live_config()
    activation_key, phone_key = _keys(activation_id, normalize_phone(phone))
    proof = db.execute(text("""
        UPDATE public.trial_shield_sms_attempts
        SET status='consumed'
        WHERE id=:id AND activation_key=:activation AND phone_key=:phone
          AND status='approved' AND expires_at>clock_timestamp()
        RETURNING id
    """), {"id":attempt_id,"activation":activation_key,"phone":phone_key}).scalar_one_or_none()
    if not proof:
        raise HTTPException(400, detail="Confirmation SMS requise.")
    grant = db.execute(text("""
        INSERT INTO public.trial_shield_phone_grants(phone_key,activation_key)
        VALUES (:phone,:activation) ON CONFLICT DO NOTHING RETURNING phone_key
    """), {"phone":phone_key,"activation":activation_key}).scalar_one_or_none()
    if not grant:
        raise HTTPException(403, detail="Un essai a déjà été associé à cette vérification. Contacte le support LGD.")
