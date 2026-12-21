from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from typing import List
from datetime import datetime
import json
from pydantic import BaseModel

from database import get_db
from services.auth_service import get_current_user
from models.content_history_model import ContentHistory

router = APIRouter(prefix="/content-history", tags=["Content History"])


class ContentHistoryOut(BaseModel):
    id: int
    user_id: int
    content_type: str
    payload: dict
    created_at: datetime

    class Config:
        from_attributes = True


def _payload_object(value):
    if value is None:
        return {}
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return {"raw": value}
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    return value if isinstance(value, dict) else {"value": value}


@router.get("/", response_model=List[ContentHistoryOut])
def list_history(
    db: Session = Depends(get_db),
    user=Depends(get_current_user)
):
    uid = user.get("id") if isinstance(user, dict) else getattr(user, "id", None)
    if type(uid) is not int or uid <= 0:
        raise HTTPException(401, "Not authenticated")
    history = (
        db.query(ContentHistory)
        .filter(ContentHistory.user_id == uid)
        .order_by(ContentHistory.created_at.desc(), ContentHistory.id.desc())
        .limit(200)
        .all()
    )
    return [ContentHistoryOut(id=row.id, user_id=row.user_id, content_type=row.action,
                              payload=_payload_object(row.payload), created_at=row.created_at)
            for row in history]
