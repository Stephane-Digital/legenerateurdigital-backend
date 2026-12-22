import secrets
import os
from datetime import datetime, timedelta

from fastapi import APIRouter, Request, HTTPException, Depends
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from database import get_db
from routes.auth import get_current_user
from config.settings import settings
from services.ai_quota_service import sync_commercial_plan, renew_native_commercial_quota
from services.pending_access_service import ensure_pending_access_table, upsert_pending_access
from services.commercial_event_guard import MAX_BODY, authenticate, classify, Command
from services import commercial_event_ledger as ledger
from services import native_commercial_contract as native_contract
from services import native_commercial_lifecycle as native_lifecycle
from services.native_stripe_observer import capture as capture_stripe
from services.commercial_native_proof import Review as StripeReview
from services.email_activation_service import send_activation_email_safely

router = APIRouter(prefix="/webhooks/systemeio", tags=["Systeme.io Webhook"])

DEFAULT_FRONT_URL = "https://legenerateurdigital-front.vercel.app"
DEFAULT_TOKEN_HOURS = 24
ROUTE_VERSION = "LGD_FINAL_PROD_2_NATIVE_AUTHORITY"


class SystemeioTestPayload(BaseModel):
    event: str
    payload: dict


def _get_user_by_email(db: Session, email: str):
    rows = db.execute(
        text("SELECT id FROM users WHERE LOWER(email)=LOWER(:email) ORDER BY id LIMIT 2"),
        {"email": email},
    ).fetchall()
    if len(rows) > 1:
        raise HTTPException(409, detail="Identité commerciale ambiguë.")
    return rows[0][0] if rows else None


def _current_database_name(db: Session) -> str:
    try:
        row = db.execute(text("SELECT current_database() AS db_name")).mappings().first()
        return str(row["db_name"]) if row and row.get("db_name") else "unknown"
    except Exception:
        return "unknown"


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


def _name(body):
    root = body.get("data") if isinstance(body.get("data"), dict) else body
    for value in (root.get("full_name"), root.get("name")):
        if isinstance(value, str) and 0 < len(value.strip()) <= 255:
            return value.strip()
    for key in ("customer", "contact"):
        obj = root.get(key)
        if isinstance(obj, dict):
            parts = [obj.get("first_name"), obj.get("last_name")]
            value = " ".join(x.strip() for x in parts if isinstance(x, str) and x.strip())
            if 0 < len(value) <= 255:
                return value
    return None


def _process_event(*, db: Session, command: Command, full_name=None):
    """Only invoked after verification, scoped classification and receipt claim.

    The caller owns the transaction. This function never commits, never sends
    email and never resets an existing account's consumed quota.
    """
    email, plan, kind = command.email, command.plan, command.kind
    user_id = _get_user_by_email(db, email)
    # Keep historical pending records only with minimized, authenticated facts.
    facts = {"kind":kind, "business_key":command.business_key, "step_id":command.scope_id}
    if kind == "trial":
        if user_id:
            return {"status":"ignored","reason":"trial_existing_account"}, None
        pending = upsert_pending_access(db=db,email=email,full_name=full_name,
            access_type="trial",plan="trial",source_event="TRIAL_OPTIN",payload=facts,
            duration_days=7,commit=False)
        if not pending.get("created"):
            return {"status":"ignored","reason":"trial_already_requested"}, None
        package = _create_activation_package(db,email=email,access_type="trial",plan="trial",expires_in_hours=48)
        return {"status":"trial_pending","plan":"trial"}, package

    previous = ledger.binding(db, command)
    if kind == "cancel":
        # A sale for another product/order cannot cancel the current plan.
        if (previous is None or previous["business_key"] != command.business_key
                or previous["plan"] != plan):
            return {"status":"review","reason":"commercial_binding_required"}, None
        if previous["state"] == "canceled" or command.occurred_at < previous["occurred_at"]:
            return {"status":"ignored","reason":"obsolete_cancel"}, None
        ensure_pending_access_table(db, commit=False)
        db.execute(text("""
            UPDATE pending_access SET status='paid_canceled',updated_at=NOW()
            WHERE LOWER(email)=LOWER(:email) AND access_type='paid'
        """), {"email":email})
        # A cancellation arriving before activation must invalidate the link.
        db.execute(text("""
            UPDATE activation_tokens SET used=TRUE,used_at=NOW()
            WHERE LOWER(email)=LOWER(:email) AND used=FALSE
        """), {"email":email})
        if user_id:
            sync_commercial_plan(db,int(user_id),"canceled")
        ledger.record_binding(db,command,"canceled")
        return {"status":"canceled","plan":"canceled"}, None

    if kind != "sale":
        return {"status":"ignored","reason":"unsupported_event"}, None
    if ledger.prior_cancel(db, command):
        return {"status":"review","reason":"order_already_canceled"}, None
    if previous is not None and (command.occurred_at <= previous["occurred_at"]
                                or command.business_key == previous["business_key"]):
        return {"status":"ignored","reason":"obsolete_sale"}, None
    pending = upsert_pending_access(db=db,email=email,full_name=full_name,
        access_type="paid",plan=plan,source_event="NEW_SALE",payload=facts,duration_days=None,commit=False)
    if not pending.get("created"):
        raise HTTPException(409, detail="Accès commercial à rapprocher.")
    ledger.record_binding(db,command,"active")
    if user_id:
        # Existing users keep their current login and entire consumption.
        sync_commercial_plan(db,int(user_id),plan)
        db.execute(text("""
            UPDATE pending_access SET status='paid_active',updated_at=NOW()
            WHERE email=:email AND status='paid_pending'
        """), {"email":email})
        return {"status":"success_existing_user","plan":plan}, None
    package = _create_activation_package(db,email=email,access_type="paid",plan=plan,expires_in_hours=48)
    return {"status":"paid_pending","plan":plan}, package


async def _handle_systemeio_webhook(request: Request, db: Session) -> dict:
    try:
        # Bound incoming bodies before parsing or persistence.
        body = bytearray()
        async for part in request.stream():
            if len(body) + len(part) > MAX_BODY:
                raise HTTPException(413, detail="Notification trop volumineuse.")
            body.extend(part)
        verified = authenticate(bytes(body),request.headers,settings.SYSTEMEIO_WEBHOOK_SECRET or "")
        full_name = _name(verified.body)
        if native_contract.enabled(os.environ) and verified.kind in native_contract.KINDS:
            # Native authority replaces legacy commercial grants in this mode.
            # A trusted legacy relay alone cannot bypass the signed SIO pair.
            if not verified.native:
                return {"status":"review","reason":"native_authority_required"}
            result,package=native_lifecycle.handle(db,verified,env=os.environ,process=_process_event,
                         find_user=_get_user_by_email,renew=renew_native_commercial_quota,full_name=full_name)
            if package is not None:
                delivery_email=str(verified.body["customer"]["email"]).lower()
                delivery_kind="paid"
                delivery_plan=result["plan"]
        else:
            command = classify(verified)
            if not isinstance(command, Command):
                return command
            ledger.lock_subject(db, command.email)
            if not ledger.claim(db, command):
                db.rollback()
                return {"status":"ignored","reason":"duplicate_event"}
            result, package = _process_event(db=db,command=command,full_name=full_name)
            ledger.finish(db,command,result["status"])
            delivery_email=command.email
            delivery_kind="trial" if command.kind=="trial" else "paid"
            delivery_plan=command.plan
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        print("WEBHOOK ERROR:", type(e).__name__)
        raise HTTPException(503, detail="Réception commerciale indisponible.") from None

    # Commit receipt + rights + pending access + token first. Mail is not part
    # of the DB transaction. A duplicate cannot create another token or email.
    # An unconfirmed delivery requires controlled operator recovery, never a
    # second commercial mutation or invented provider success.
    if package is not None:
        try:
            delivery = send_activation_email_safely(
                to_email=delivery_email,activation_url=package["activation_url"],
                access_type=delivery_kind,
                plan=delivery_plan,expires_in_hours=48,full_name=full_name)
            result["email_sent"] = isinstance(delivery,dict) and delivery.get("sent") is True
        except Exception:
            result["email_sent"] = False
    return result


@router.post("")
async def systemeio_webhook_no_slash(request: Request, db: Session = Depends(get_db)):
    return await _handle_systemeio_webhook(request=request, db=db)


@router.post("/")
async def systemeio_webhook(request: Request, db: Session = Depends(get_db)):
    return await _handle_systemeio_webhook(request=request, db=db)



@router.post("/stripe-proof")
async def observe_stripe_native(request: Request, db: Session = Depends(get_db)):
    # Independent observation only, never calls commercial rights/usage code.
    if os.environ.get("LGD_NATIVE_PROOF_ENABLED", "0") != "1":
        raise HTTPException(503, detail="Observation commerciale désactivée.")
    try:
        signatures=request.headers.getlist("stripe-signature")
        if len(signatures)!=1:
            raise HTTPException(401,detail="Signature commerciale invalide.")
        body=bytearray()
        async for part in request.stream():
            if len(body)+len(part)>MAX_BODY:
                raise HTTPException(413,detail="Notification trop volumineuse.")
            body.extend(part)
        result=capture_stripe(db,bytes(body),signatures[0],os.environ)
        db.commit()
        return result
    except StripeReview as exc:
        db.rollback()
        # Unrecognized, malformed, or ambiguous proof never changes rights.
        code=401 if str(exc) in {"signature","signature_stale","wrong_account","stripe_event_scope"} else 409
        raise HTTPException(code,detail="Observation commerciale à rapprocher.") from None
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise HTTPException(503,detail="Observation commerciale indisponible.") from None

@router.post("/test")
async def systemeio_webhook_test(data: SystemeioTestPayload, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user.get("is_admin", False):
        raise HTTPException(403, detail="Accès administrateur requis")
    # Admin diagnostics must never be an alternative unsigned commercial path.
    return {"status":"review","reason":"manual_test_read_only"}


@router.get("/version")
def systemeio_webhook_version(db: Session = Depends(get_db)):
    return {
        "route_version": ROUTE_VERSION,
        "front_base_used": _frontend_base_url(),
        "db_name": _current_database_name(db),
    }
