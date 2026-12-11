"""TER.4.2 A — access to new provider work, independent of stored assets.

No quota reset, user deactivation, trial extension or Business data mutation.
Dates in pending_access are stored as naive UTC by pending_access_service.
"""
from datetime import datetime, timezone
import os

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from services.user_entitlements import get_plan_state

_PAID = {"essentiel", "pro", "ultime"}


def _utc(value):
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def classify_generation_access(state, trial=None, *, now=None):
    """Pure policy. The persisted trial_active label is not sufficient."""
    now = _utc(now) if now is not None else datetime.now(timezone.utc)
    base = state["base_plan"]
    effective = state["effective_plan"]
    result = {"allowed": False, "reason": "subscription_inactive", "trial_ends_at": None}
    if base == "canceled" or effective == "canceled":
        return result
    if base in _PAID and effective in _PAID:
        return {**result, "allowed": True, "reason": "active"}
    if base == "azur" and state.get("temporary_active") and effective in _PAID:
        return {**result, "allowed": True, "reason": "active"}
    if base != "azur" or effective != "azur":
        return result
    result["reason"] = "trial_unverified"
    if not trial or trial.get("access_type") != "trial":
        return result
    start, end = _utc(trial.get("starts_at")), _utc(trial.get("ends_at"))
    if end is not None:
        result["trial_ends_at"] = end.isoformat()
    if trial.get("status") == "trial_expired" or (end is not None and end <= now):
        result["reason"] = "trial_expired"
        return result
    if start is None or end is None or not start <= now < end:
        return result
    if trial.get("status") != "trial_active":
        return result
    return {**result, "allowed": True, "reason": "active"}


def generation_access(db: Session, user_id: int, *, state=None):
    """Read the real plan plus the confirmed trial window; fail closed on errors."""
    uid = int(user_id)
    if state is None:
        plan = db.execute(text("""
            SELECT plan FROM ia_quota
            WHERE user_id = :uid AND feature = 'global'
        """), {"uid": uid}).scalar_one_or_none()
        if not plan:
            raise HTTPException(503, detail="Droits IA indisponibles")
        state = get_plan_state(db, user_id=uid, base_plan=plan)
    # Only managed subscriptions, only under the explicit staged apply mode.
    # Existing paid accounts without an imported commercial binding are unchanged.
    if state["base_plan"] in _PAID and os.getenv("LGD_SIO_V2_APPLY_MODE", "off") == "internal":
        period = db.execute(text("""
            SELECT status, period_end FROM public.lgd_sio_subscription_bindings
            WHERE user_id = :uid
        """), {"uid": uid}).mappings().one_or_none()
        if period and (period["status"] != "active" or _utc(period["period_end"]) <= datetime.now(timezone.utc)):
            return {"allowed": False, "reason": "subscription_inactive", "trial_ends_at": None}
    trial = None
    if state["base_plan"] == "azur" and state["effective_plan"] == "azur":
        rows = db.execute(text("""
            SELECT p.access_type, p.status, p.starts_at, p.ends_at
            FROM pending_access p JOIN users u ON LOWER(p.email) = LOWER(u.email)
            WHERE u.id = :uid
            LIMIT 2
        """), {"uid": uid}).mappings().all()
        if len(rows) == 1:
            trial = rows[0]
    return classify_generation_access(state, trial)


def require_generation_access(db: Session, user_id: int, *, state=None):
    access = generation_access(db, user_id, state=state)
    if not access["allowed"]:
        messages = {
            "trial_expired": "Votre période d'essai est terminée. Vos créations restent conservées.",
            "trial_unverified": "Vos droits d'essai doivent être vérifiés. Vos créations restent conservées.",
            "subscription_inactive": "Vos droits IA sont inactifs.",
        }
        raise HTTPException(402, detail={
            "code": access["reason"].upper(),
            "message": messages[access["reason"]],
        })
    return access
