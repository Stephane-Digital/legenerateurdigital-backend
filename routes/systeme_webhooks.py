from fastapi import APIRouter, Request, Depends
from sqlalchemy.orm import Session

from database import get_db
from routes.systemeio_webhook import _handle_systemeio_webhook

router = APIRouter(prefix="/systeme-webhooks")


@router.post("/events")
async def systeme_webhook(request: Request, db: Session = Depends(get_db)):
    # The historic alternative path must never bypass authentication, scope
    # checks, a shared receipt or the canonical quota transaction.
    return await _handle_systemeio_webhook(request=request, db=db)
