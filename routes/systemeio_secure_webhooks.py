"""A.9.3 A — native signed ingress, deliberately no entitlement side effects."""
import os
from services.lgd_billing_bridge import capture_candidate
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.orm import Session

from database import get_db
from services.systemeio_signed_event_service import MAX_BODY, authenticate, parse_event, record_event

router = APIRouter(prefix="/webhooks/systemeio/v2", tags=["Systeme.io signed capture"])


@router.post("/{kind}")
async def receive(kind: str, request: Request, response: Response, db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "private, no-store"
    raw = bytearray()
    try:
        async for part in request.stream():
            if len(raw) + len(part) > MAX_BODY:
                raise HTTPException(413, detail="Notification trop volumineuse.")
            raw.extend(part)
        mode = os.getenv("LGD_BILLING_BRIDGE_MODE", "off")
        if mode == "off":
            body, message_id, digest = authenticate(kind, bytes(raw), request.headers)
            event = parse_event(kind, body, digest)
        else:
            event, message_id, digest = capture_candidate(kind, bytes(raw), request.headers)
        if event is None:
            return {"status": "ignored", "mode": "capture"}
        result = record_event(db, event, message_id, digest)
        db.commit()
        return {"status": result, "mode": "capture"}
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise HTTPException(503, detail="Réception Systeme.io indisponible.") from None
