"""A.7 — authenticated administrative review of Trial Shield decisions."""
from __future__ import annotations

import os
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from database import get_db
from routes.admin_ia_quotas import _require_admin_key
from services.auth_service import get_current_user
from services.trial_decision_service import _lock_signals


def require_trial_admin(user=Depends(get_current_user), _key=Depends(_require_admin_key)):
    # Bearer only (auth_service), plus existing administrator key.
    if user.get("is_admin") is not True or user.get("is_active") is not True:
        raise HTTPException(403, detail="Accès administrateur requis.")
    if not isinstance(user.get("id"), int) or user["id"] <= 0:
        raise HTTPException(403, detail="Identité administrateur indisponible.")
    return user["id"]


router = APIRouter(prefix="/admin/trial-shield", tags=["admin-trial-shield"])
NO_STORE = "private, no-store"


class ReviewAction(BaseModel):
    action: Literal["allow", "deny", "revoke"]
    reason: Literal["legitimate_user", "confirmed_abuse", "administrative_correction"]


@router.get("/access")
def access(response: Response, admin_id=Depends(require_trial_admin)):
    response.headers["Cache-Control"] = NO_STORE
    return {"allowed": True}


@router.get("/checks")
def list_checks(response: Response, page: int = Query(1, ge=1, le=10000),
                status: Literal["all", "allow", "review", "deny", "rate_limited"] = "all",
                check_id: int | None = Query(None, ge=1),
                admin_id=Depends(require_trial_admin), db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = NO_STORE
    try:
        # All numbers are recorded ledger rows, not total HTTP traffic.
        summary = db.execute(text("""
            SELECT COUNT(*) AS recorded,
              COUNT(*) FILTER (WHERE applied_decision='allow') AS granted,
              COUNT(*) FILTER (WHERE applied_decision='review') AS reviewed,
              COUNT(*) FILTER (WHERE applied_decision='deny') AS denied,
              COUNT(*) FILTER (WHERE recommended_decision='rate_limited') AS simulated_limits
            FROM public.trial_shield_checks
            WHERE created_at >= statement_timestamp() - INTERVAL '30 days'
        """)).mappings().one()
        params = {"status": status, "check_id": check_id, "offset": (page-1)*15}
        where = """WHERE c.created_at >= statement_timestamp() - INTERVAL '30 days'
          AND (CAST(:check_id AS BIGINT) IS NULL OR c.id=:check_id)
          AND (:status='all' OR c.recommended_decision=:status)"""
        total = db.execute(text("SELECT COUNT(*) FROM public.trial_shield_checks c " + where), params).scalar_one()
        rows = db.execute(text("""
            SELECT c.id, c.created_at, c.mode, c.risk_score, c.recommended_decision,
                   c.applied_decision, c.reason_codes, c.prior_mailbox_grants,
                   c.ip_grants_24h, c.ip_grants_7d,
                   e.action AS review_action, e.expires_at, e.admin_user_id,
                   e.reason AS review_reason,
                   COALESCE(e.expires_at > statement_timestamp(), FALSE) AS exception_active,
                   EXISTS (SELECT 1 FROM public.trial_shield_checks g
                           WHERE g.activation_key=c.activation_key AND g.applied_decision='allow') AS already_granted
            FROM public.trial_shield_checks c
            LEFT JOIN LATERAL (
                SELECT action, expires_at, admin_user_id, reason
                FROM public.trial_shield_review_events WHERE check_id=c.id ORDER BY id DESC LIMIT 1
            ) e ON TRUE
        """ + where + " ORDER BY c.id DESC LIMIT 15 OFFSET :offset"), params).mappings().all()
        return {"summary": dict(summary), "items": [dict(row) for row in rows],
                "total": int(total), "page": page, "page_size": 15,
                "mode": os.getenv("LGD_TRIAL_SHIELD_MODE", "off").strip().lower()}
    except Exception as exc:
        db.rollback()
        raise HTTPException(503, detail="Registre Trial Shield indisponible.") from None


@router.post("/checks/{check_id}/review")
def review(check_id: int, payload: ReviewAction, response: Response,
           admin_id=Depends(require_trial_admin), db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = NO_STORE
    expected_reason = {"allow": "legitimate_user", "deny": "confirmed_abuse", "revoke": "administrative_correction"}
    if payload.reason != expected_reason[payload.action]:
        raise HTTPException(400, detail="Motif incompatible avec la décision.")
    try:
        target = db.execute(text("""
            SELECT activation_key FROM public.trial_shield_checks
            WHERE id=:id AND mode='enforce' AND applied_decision='review'
              AND created_at >= clock_timestamp() - INTERVAL '30 days'
        """), {"id": check_id}).mappings().one_or_none()
        if not target:
            raise HTTPException(404, detail="Dossier à examiner introuvable.")
        key = target["activation_key"]
        # Same activation advisory lock as the enrollment service.
        _lock_signals(db, key)
        latest = db.execute(text("""
            SELECT id, applied_decision FROM public.trial_shield_checks
            WHERE activation_key=:key AND applied_decision IN ('review','deny')
            ORDER BY id DESC LIMIT 1
        """), {"key": key}).mappings().one_or_none()
        granted = db.execute(text("""
            SELECT EXISTS (SELECT 1 FROM public.trial_shield_checks
              WHERE activation_key=:key AND applied_decision='allow')
        """), {"key": key}).scalar_one()
        if granted or not latest or latest["id"] != check_id or latest["applied_decision"] != "review":
            raise HTTPException(409, detail="Ce dossier n'est plus modifiable.")
        current = db.execute(text("""
            SELECT action, COALESCE(expires_at > clock_timestamp(), FALSE) AS active
            FROM public.trial_shield_review_events WHERE check_id=:id ORDER BY id DESC LIMIT 1
        """), {"id": check_id}).mappings().one_or_none()
        if payload.action == "revoke" and (not current or current["action"] == "revoke"):
            raise HTTPException(409, detail="Aucune décision à révoquer.")
        if current and current["action"] == payload.action and (payload.action != "allow" or current["active"]):
            raise HTTPException(409, detail="Cette décision est déjà enregistrée.")
        event = db.execute(text("""
            INSERT INTO public.trial_shield_review_events(check_id, admin_user_id, action, reason, expires_at)
            VALUES (:id,:admin,:action,:reason,
                    CASE WHEN :action='allow' THEN clock_timestamp()+INTERVAL '24 hours' ELSE NULL END)
            RETURNING id, expires_at
        """), {"id": check_id, "admin": admin_id, "action": payload.action, "reason": payload.reason}).mappings().one()
        result = {"id": int(event["id"]), "expires_at": event["expires_at"], "action": payload.action}
        db.commit()
        return result
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise HTTPException(503, detail="Impossible d'enregistrer la décision.") from None
