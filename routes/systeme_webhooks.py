"""SB.3 B.9.5 A: legacy alternate ingress, same mandatory quarantine."""
from fastapi import APIRouter, Request

from config.settings import settings
from services.lgd_commercial_ingress_guard import receive_legacy

router = APIRouter(prefix="/systeme-webhooks")


@router.post("/events")
async def systeme_webhook(request: Request):
    return await receive_legacy(request, settings.SYSTEMEIO_WEBHOOK_SECRET)
