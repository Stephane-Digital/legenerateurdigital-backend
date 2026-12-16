from fastapi import APIRouter, HTTPException, Request, Depends
from sqlalchemy.orm import Session

from database import get_db
from services.lgd_billing_shield import ingress_decision
from services.integrations.systeme_subscription_service import apply_webhook_event
from services.tracking.systeme_tracking_service import handle_systeme_event

router = APIRouter(prefix="/systeme-webhooks")


@router.post("/events")
async def systeme_webhook(request: Request, db: Session = Depends(get_db)):
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}") from exc

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid JSON object")
    event_name = payload.get("event") or payload.get("type") or payload.get("name")
    shield = ingress_decision(event_name, payload)
    if shield is not None:
        if shield.status == "ignored":
            return {"status": "ignored", "reason": shield.reason}
        raise HTTPException(status_code=409, detail="Commercial event requires verified reconciliation")

    try:
        result = apply_webhook_event(db, payload=payload, event_name=event_name)
        if result.get("status") != "ignored":
            return result
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()

    return handle_systeme_event(payload)
