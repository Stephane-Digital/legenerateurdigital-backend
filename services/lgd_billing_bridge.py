"""B.7: optional signed capture bridge; never grants rights."""
import os
from fastapi import HTTPException
from services import systemeio_signed_event_service as signed
from services.lgd_billing_shield import CATALOG, SALE_STEP

def capture_candidate(kind, raw, headers):
    body, message, digest = signed.authenticate(kind, raw, headers)
    if os.getenv("LGD_BILLING_BRIDGE_MODE", "off") != "capture-v1":
        raise HTTPException(503, detail="Billing bridge disabled")
    if kind != "trial":
        if signed._plan_map() != CATALOG or os.getenv("LGD_SIO_V2_SALE_STEP_ID") != str(SALE_STEP):
            raise HTTPException(503, detail="Billing catalogue mismatch")
    event = signed.parse_event(kind, body, digest)
    return event, message, digest
