"""TER.4.2 A.2 BIS — activation policy; no writes or external calls."""
from datetime import datetime, timezone

from fastapi import HTTPException


def _utc(value):
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def token_is_valid(record, *, now=None):
    if not record or record.get("used") is not False:
        return False
    expiry = _utc(record.get("expires_at"))
    current = _utc(now) if now is not None else datetime.now(timezone.utc)
    return bool(expiry and current and expiry > current)


def _plan(value):
    value = str(value or "").strip().lower()
    return "azur" if value == "trial" else value


def validate_password(password):
    if len(password) < 6 or len(password.encode("utf-8")) > 72:
        raise HTTPException(400, detail="Mot de passe : au moins 6 caractères et au maximum 72 octets.")


def validate_activation(record, pending, *, existing_user=False, now=None):
    current = _utc(now) if now is not None else datetime.now(timezone.utc)
    if not token_is_valid(record, now=current):
        raise HTTPException(400, detail="Lien invalide, expiré ou déjà utilisé.")
    if existing_user:
        raise HTTPException(409, detail="Compte existant. Connectez-vous ou réinitialisez votre mot de passe.")
    if not pending:
        raise HTTPException(403, detail="Accès associé indisponible.")
    email = str(record.get("email") or "").strip().lower()
    pending_email = str(pending.get("email") or "").strip().lower()
    access_type = str(record.get("access_type") or "").strip().lower()
    plan = _plan(record.get("plan"))
    if not email or email != pending_email:
        raise HTTPException(403, detail="Lien d'activation obsolète.")
    if access_type not in {"trial", "paid"} or pending.get("access_type") != access_type:
        raise HTTPException(403, detail="Lien d'activation obsolète.")
    if plan != _plan(pending.get("plan")) or pending.get("status") != access_type + "_pending":
        raise HTTPException(403, detail="Lien d'activation obsolète.")
    if access_type == "trial":
        start, end = _utc(pending.get("starts_at")), _utc(pending.get("ends_at"))
        if plan != "azur" or start is None or end is None or not start <= current < end:
            raise HTTPException(403, detail="Votre accès d'essai est expiré ou indisponible.")
    elif plan not in {"essentiel", "pro", "ultime"}:
        raise HTTPException(403, detail="Plan d'activation indisponible.")
    return access_type, plan
