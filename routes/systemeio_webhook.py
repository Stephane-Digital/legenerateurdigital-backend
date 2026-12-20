import json
import hmac
import hashlib
import secrets
from datetime import datetime, timedelta
from typing import Any, Optional, Set

from fastapi import APIRouter, Request, HTTPException, Depends
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from database import get_db
from routes.auth import get_current_user
from config.settings import settings
from services.ai_quota_service import sync_plan_quotas
from services.user_entitlements import clear_plan_override
from services.pending_access_service import (
    mark_pending_access_active,
    upsert_pending_access,
)
from services.email_activation_service import send_activation_email_safely
from services.lgd_commercial_ingress_guard import receive_legacy, review_event

router = APIRouter(prefix="/webhooks/systemeio", tags=["Systeme.io Webhook"])

DEFAULT_FRONT_URL = "https://legenerateurdigital-front.vercel.app"
DEFAULT_TOKEN_HOURS = 24
ROUTE_VERSION = "LGD_SB3_B9_5_A_TEST_COMMERCIAL_GUARDS"


class SystemeioTestPayload(BaseModel):
    event: str
    payload: dict


def _compute_signature(secret: str, raw_body: bytes) -> str:
    return hmac.new(
        secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()


def _ids_from_settings(name: str) -> Set[int]:
    raw = getattr(settings, name, "") or ""
    raw = str(raw).strip()
    if not raw:
        return set()

    out: Set[int] = set()
    for part in raw.split(","):
        p = part.strip()
        if not p:
            continue
        try:
            out.add(int(p))
        except Exception:
            pass
    return out


def _resolve_plan(priceplan_id: Optional[int]) -> Optional[str]:
    if priceplan_id is None:
        return None

    if priceplan_id in _ids_from_settings("SYSTEMEIO_PRICEPLAN_ULTIME_IDS"):
        return "ultime"
    if priceplan_id in _ids_from_settings("SYSTEMEIO_PRICEPLAN_PRO_IDS"):
        return "pro"
    if priceplan_id in _ids_from_settings("SYSTEMEIO_PRICEPLAN_ESSENTIEL_IDS"):
        return "essentiel"

    return None


def _get_user_by_email(db: Session, email: str):
    result = db.execute(
        text("SELECT id FROM users WHERE LOWER(email) = LOWER(:email) LIMIT 1"),
        {"email": email},
    ).fetchone()

    return result[0] if result else None


def _current_database_name(db: Session) -> str:
    try:
        row = db.execute(text("SELECT current_database() AS db_name")).mappings().first()
        return str(row["db_name"]) if row and row.get("db_name") else "unknown"
    except Exception:
        return "unknown"


def _payload_text(payload: Any) -> str:
    try:
        return json.dumps(payload, ensure_ascii=False).lower()
    except Exception:
        return str(payload).lower()


def _find_first_value_by_keys(data: Any, keys: set[str]) -> Optional[Any]:
    if isinstance(data, dict):
        for key, value in data.items():
            if str(key).strip().lower() in keys and value not in (None, ""):
                return value

        for value in data.values():
            found = _find_first_value_by_keys(value, keys)
            if found not in (None, ""):
                return found

    if isinstance(data, list):
        for item in data:
            found = _find_first_value_by_keys(item, keys)
            if found not in (None, ""):
                return found

    return None


def _extract_email(payload: dict) -> str:
    customer = payload.get("customer") if isinstance(payload, dict) else None
    contact = payload.get("contact") if isinstance(payload, dict) else None

    candidates = [
        customer.get("email") if isinstance(customer, dict) else None,
        contact.get("email") if isinstance(contact, dict) else None,
        payload.get("email") if isinstance(payload, dict) else None,
        payload.get("contact_email") if isinstance(payload, dict) else None,
        payload.get("customer_email") if isinstance(payload, dict) else None,
        _find_first_value_by_keys(payload, {"email", "contact_email", "customer_email"}),
    ]

    for candidate in candidates:
        clean = str(candidate or "").strip().lower()
        if "@" in clean:
            return clean

    return ""


def _extract_full_name(payload: dict) -> Optional[str]:
    customer = payload.get("customer") if isinstance(payload, dict) else None
    contact = payload.get("contact") if isinstance(payload, dict) else None

    direct = (
        customer.get("name") if isinstance(customer, dict) else None
    ) or (
        contact.get("name") if isinstance(contact, dict) else None
    ) or (
        payload.get("name") if isinstance(payload, dict) else None
    ) or (
        payload.get("full_name") if isinstance(payload, dict) else None
    ) or (
        payload.get("fullName") if isinstance(payload, dict) else None
    ) or _find_first_value_by_keys(payload, {"name", "full_name", "fullname"})

    if direct:
        return str(direct).strip()

    first_name = _find_first_value_by_keys(payload, {"first_name", "firstname", "prenom", "prénom"})
    last_name = _find_first_value_by_keys(payload, {"last_name", "lastname", "nom"})

    joined = " ".join([str(v).strip() for v in (first_name, last_name) if str(v or "").strip()])
    return joined or None


def _is_trial_event(event: str, payload: dict) -> bool:
    event_value = str(event or "").strip().lower()
    raw = _payload_text(payload)

    trial_keywords = (
        "trial",
        "essai",
        "7 jours",
        "7j",
        "gratuit",
        "free trial",
        "essai gratuit",
        "lgd_trial_7j",
    )

    if any(keyword in event_value for keyword in trial_keywords):
        return True

    if any(keyword in raw for keyword in trial_keywords):
        return True

    return False


def _is_cancellation_event(event: str, payload: dict) -> bool:
    event_value = str(event or "").strip().lower()
    raw = _payload_text(payload)

    cancel_keywords = (
        "sale_canceled", "sale_cancelled",
        "subscription_canceled", "subscription_cancelled",
        "subscription.canceled", "subscription.cancelled",
        "abonnement annul", "désabonnement", "desabonnement",
        "canceled", "cancelled", "refund", "refunded",
    )

    return any(keyword in event_value for keyword in cancel_keywords) or any(keyword in raw for keyword in cancel_keywords)


def _infer_event_from_payload(payload: dict, fallback: str = "") -> str:
    direct = (
        fallback
        or (payload.get("event") if isinstance(payload, dict) else "")
        or (payload.get("type") if isinstance(payload, dict) else "")
        or (payload.get("event_type") if isinstance(payload, dict) else "")
    )

    direct = str(direct or "").strip().upper()
    if direct:
        return direct

    if _is_cancellation_event("", payload):
        return "SUBSCRIPTION_CANCELED"

    if _is_trial_event("", payload):
        return "TRIAL_OPTIN"

    raw = _payload_text(payload)
    if "new_sale" in raw or "sale" in raw or "priceplan" in raw or "price_plan" in raw:
        return "NEW_SALE"

    return "UNKNOWN"


def _frontend_base_url() -> str:
    return DEFAULT_FRONT_URL.rstrip("/")


def _token_expiration(hours: int) -> datetime:
    return datetime.utcnow() + timedelta(hours=hours)


def _ensure_systemeio_webhook_logs_table(db: Session) -> None:
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS systemeio_webhook_logs (
                id SERIAL PRIMARY KEY,
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                event TEXT NULL,
                email TEXT NULL,
                payload_json JSONB NOT NULL,
                headers_json JSONB NULL,
                route_version TEXT NULL,
                db_name TEXT NULL
            )
            """
        )
    )
    db.execute(
        text(
            """
            CREATE INDEX IF NOT EXISTS ix_systemeio_webhook_logs_created_at
            ON systemeio_webhook_logs (created_at DESC)
            """
        )
    )
    db.execute(
        text(
            """
            CREATE INDEX IF NOT EXISTS ix_systemeio_webhook_logs_email
            ON systemeio_webhook_logs (LOWER(email))
            """
        )
    )
    db.flush()


def _safe_headers_for_log(request: Request) -> dict:
    safe_headers: dict[str, str] = {}
    hidden_headers = {
        "authorization",
        "cookie",
        "x-api-key",
        "x-webhook-signature",
    }

    try:
        for key, value in request.headers.items():
            clean_key = str(key or "").strip()
            if not clean_key:
                continue
            if clean_key.lower() in hidden_headers:
                safe_headers[clean_key] = "***hidden***"
            else:
                safe_headers[clean_key] = str(value or "")
    except Exception:
        return {}

    return safe_headers


def _log_systemeio_payload(
    db: Session,
    *,
    event: str,
    email: str,
    payload: dict,
    headers: dict,
) -> None:
    try:
        _ensure_systemeio_webhook_logs_table(db)
        db.execute(
            text(
                """
                INSERT INTO systemeio_webhook_logs (
                    event,
                    email,
                    payload_json,
                    headers_json,
                    route_version,
                    db_name
                )
                VALUES (
                    :event,
                    :email,
                    CAST(:payload_json AS JSONB),
                    CAST(:headers_json AS JSONB),
                    :route_version,
                    :db_name
                )
                """
            ),
            {
                "event": str(event or "UNKNOWN"),
                "email": str(email or "").strip().lower() or None,
                "payload_json": json.dumps(payload or {}, ensure_ascii=False),
                "headers_json": json.dumps(headers or {}, ensure_ascii=False),
                "route_version": ROUTE_VERSION,
                "db_name": _current_database_name(db),
            },
        )
        db.flush()
    except Exception as e:
        # Diagnostic non bloquant : le webhook doit continuer même si la table/log échoue.
        print("⚠️ WEBHOOK SIO LOG SKIPPED:", repr(e))


def _ensure_activation_tokens_table(db: Session) -> None:
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS activation_tokens (
                id SERIAL PRIMARY KEY,
                email TEXT NOT NULL,
                token TEXT UNIQUE NOT NULL,
                access_type TEXT NULL,
                plan TEXT NULL,
                expires_at TIMESTAMP NOT NULL,
                used BOOLEAN NOT NULL DEFAULT FALSE,
                used_at TIMESTAMP NULL,
                created_at TIMESTAMP NOT NULL DEFAULT NOW()
            )
            """
        )
    )
    db.execute(
        text(
            """
            CREATE INDEX IF NOT EXISTS ix_activation_tokens_email
            ON activation_tokens (email)
            """
        )
    )
    db.execute(
        text(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ix_activation_tokens_token
            ON activation_tokens (token)
            """
        )
    )
    db.execute(
        text(
            """
            ALTER TABLE activation_tokens
            ALTER COLUMN created_at SET DEFAULT NOW()
            """
        )
    )
    db.flush()


def _create_activation_package(
    db: Session,
    *,
    email: str,
    access_type: str,
    plan: str,
    expires_in_hours: int,
) -> dict:
    clean_email = str(email or "").strip().lower()
    clean_access_type = str(access_type or "").strip().lower()
    clean_plan = str(plan or "").strip().lower()

    if not clean_email:
        raise HTTPException(status_code=400, detail="Missing email")

    _ensure_activation_tokens_table(db)

    db.execute(
        text(
            """
            UPDATE activation_tokens
            SET used = TRUE,
                used_at = NOW()
            WHERE LOWER(email) = LOWER(:email)
              AND COALESCE(access_type, '') = COALESCE(:access_type, '')
              AND used = FALSE
            """
        ),
        {
            "email": clean_email,
            "access_type": clean_access_type,
        },
    )

    token_value = secrets.token_urlsafe(32)
    expires_at = _token_expiration(expires_in_hours)

    row = db.execute(
        text(
            """
            INSERT INTO activation_tokens (
                email,
                token,
                access_type,
                plan,
                expires_at,
                used,
                created_at
            )
            VALUES (
                :email,
                :token,
                :access_type,
                :plan,
                :expires_at,
                FALSE,
                NOW()
            )
            RETURNING token, expires_at, created_at
            """
        ),
        {
            "email": clean_email,
            "token": token_value,
            "access_type": clean_access_type,
            "plan": clean_plan,
            "expires_at": expires_at,
        },
    ).mappings().first()

    activation_url = f"{_frontend_base_url()}/auth/activate?token={row['token']}"

    return {
        "activation_token": row["token"],
        "activation_url": activation_url,
        "token_expires_at": row["expires_at"].isoformat() if row["expires_at"] else None,
        "route_version": ROUTE_VERSION,
        "front_base_used": _frontend_base_url(),
        "db_name": _current_database_name(db),
    }


def _process_event(*, db: Session, event: str, payload: dict) -> dict:
    # Historical direct callers have no entitlement authority either.
    return review_event(event, payload)


async def _handle_systemeio_webhook(request: Request) -> dict:
    return await receive_legacy(request, settings.SYSTEMEIO_WEBHOOK_SECRET)


@router.post("")
async def systemeio_webhook_no_slash(request: Request):
    return await _handle_systemeio_webhook(request=request)


@router.post("/")
async def systemeio_webhook(request: Request):
    return await _handle_systemeio_webhook(request=request)


@router.post("/test")
async def systemeio_webhook_test(data: SystemeioTestPayload, user=Depends(get_current_user)):
    if not user.get("is_admin", False):
        raise HTTPException(403, detail="Accès administrateur requis")
    # Admin diagnostics are not signed provider evidence and never mutate.
    return review_event(data.event, data.payload)


@router.get("/version")
def systemeio_webhook_version(db: Session = Depends(get_db)):
    return {
        "route_version": ROUTE_VERSION,
        "front_base_used": _frontend_base_url(),
        "db_name": _current_database_name(db),
    }
