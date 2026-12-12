from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.orm import Session

from database import get_db
from routes.auth import get_current_user
from services.ai_quota_service import update_quota
from services.user_entitlements import get_plan_state
from services.ai_generation_access import generation_access
from services.ai_quota_service import (
    _query_quota, _get_limit, _get_used, _get_plan, _today_key,
    _default_limit_for_plan, _daily_limit_for_plan, _next_midnight_utc,
)

router = APIRouter(prefix="/ai-quota", tags=["AI Quota"])


def _user_id(user) -> int:
    if isinstance(user, dict):
        return int(user["id"])
    return int(user.id)


def _get_display_quota(db: Session, user):
    """Use the same read-only entitlement and balance calculation as /status."""
    status = _read_status(db, user)
    return {
        **status,
        "feature": "global",
        "plan": status["effective_plan"],
        "display_plan": status["effective_plan"],
        "plan_key": "trial" if status["effective_plan"] == "azur" else status["effective_plan"],
        "tokens_used": status["monthly_used"],
        "tokens_limit": status["monthly_limit"],
        "remaining": status["monthly_remaining"],
        "reset_at": status["monthly_reset_at"],
    }


@router.get("/")
def get_quota(db: Session = Depends(get_db), user=Depends(get_current_user)):
    return _get_display_quota(db, user)


@router.get("/global")
def get_quota_global(db: Session = Depends(get_db), user=Depends(get_current_user)):
    return _get_display_quota(db, user)


@router.post("/consume")
def consume_quota(amount: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if amount <= 0:
        raise HTTPException(422, detail="Montant de consommation invalide")
    try:
        row = update_quota(db, _user_id(user), amount, feature="global", commit=False)
        if row is None:
            raise HTTPException(400, detail="Quota insuffisant")
        # Read flushed balances while still holding the global quota lock.
        data = _get_display_quota(db, user)
        if data["subscription_inactive"]:
            raise HTTPException(402, detail="Droits IA inactifs")
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise HTTPException(503, detail="Consommation non confirmée") from None
    data["message"] = "Quota mis à jour"
    return data


def _business_level(remaining: int) -> str:
    if remaining <= 0:
        return "standby"
    if remaining <= 5_000:
        return "eco"
    if remaining <= 20_000:
        return "vigilance"
    return "active"


def _surveillance_snapshot(db: Session, user):
    uid = _user_id(user)
    quota = _query_quota(db, uid, "global")
    if quota is None:
        raise HTTPException(status_code=503, detail="Quota status unavailable")
    state = get_plan_state(db, user_id=uid, base_plan=_get_plan(quota))
    base = state["base_plan"]
    effective = state["effective_plan"]
    # Do not advertise capacity that the stored bucket does not yet have.
    limit = min(_get_limit(quota), _default_limit_for_plan(effective))
    used = _get_used(quota)
    day = _today_key()
    daily = _query_quota(db, uid, "global_daily:" + day)
    if day != _today_key():
        raise HTTPException(status_code=503, detail="Quota status refreshing")
    daily_limit = _daily_limit_for_plan(effective, limit)
    daily_used = _get_used(daily) if daily is not None else 0
    if min(limit, used, daily_limit, daily_used) < 0:
        raise HTTPException(status_code=503, detail="Quota status unavailable")
    monthly_remaining = max(0, limit - used)
    daily_remaining = max(0, daily_limit - daily_used)
    available = min(monthly_remaining, daily_remaining)
    access = generation_access(db, uid, state=state)
    inactive = not access["allowed"]
    if inactive:
        # Preserve historical usage, never expose an inactive allowance.
        limit = daily_limit = monthly_remaining = daily_remaining = available = 0
    scope = "subscription" if inactive else (
        "monthly" if monthly_remaining <= daily_remaining else "daily"
    )
    # A full trial day starts at 20k: do not show a warning before any usage.
    monthly_level = _business_level(monthly_remaining)
    daily_level = _business_level(daily_remaining) if daily_used else (
        "standby" if daily_remaining == 0 else "active"
    )
    level = _business_level(available)
    if available > 0 and daily_used == 0 and scope == "daily":
        level = monthly_level
    order = ("azur", "essentiel", "pro", "ultime")
    next_plan = None
    if not inactive and base in order and effective in order:
        index = max(order.index(base), order.index(effective)) + 1
        if index < len(order):
            next_plan = order[index]
    return {
        "user_id": uid,
        "base_plan": base,
        "effective_plan": effective,
        "temporary_active": state["temporary_active"],
        "temporary_until": state["temporary_until"],
        "monthly_limit": limit,
        "monthly_used": used,
        "monthly_remaining": monthly_remaining,
        "daily_limit": daily_limit,
        "daily_used": daily_used,
        "daily_remaining": daily_remaining,
        "available": available,
        "level": level,
        "monthly_level": monthly_level,
        "daily_level": daily_level,
        "limiting_scope": scope,
        "subscription_inactive": inactive,
        "access_reason": access["reason"],
        "trial_ends_at": access["trial_ends_at"],
        "next_plan": next_plan,
        "daily_key": day,
        "daily_reset_at": _next_midnight_utc().isoformat(),
        "created_at": str(quota.created_at) if getattr(quota, "created_at", None) else None,
        "monthly_reset_at": quota.reset_at.isoformat() if quota.reset_at else None,
        "generation_available": available > 0,
    }


@router.get("/status")
def get_quota_status(response: Response, db: Session = Depends(get_db), user=Depends(get_current_user)):
    response.headers["Cache-Control"] = "private, no-store"
    return _read_status(db, user)


def _read_status(db: Session, user):
    try:
        return _surveillance_snapshot(db, user)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503, detail="Quota status unavailable") from None
