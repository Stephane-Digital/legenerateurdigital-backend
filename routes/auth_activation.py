from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from database import get_db
from services.ai_quota_service import sync_plan_quotas
from services.auth_service import (
    _fetch_user_by_identity,
    create_access_token,
    hash_password,
)
from services.activation_policy import validate_activation, token_is_valid, validate_password
from services import systemeio_access_service as commercial
from services.trial_decision_service import evaluate_trial_activation
from services.trial_ip_service import trusted_client_ip
from services.turnstile_service import public_config, required_for_trial, verify_and_reserve

router = APIRouter(prefix="/auth", tags=["Auth Activation"])


class ActivationTokenPayload(BaseModel):
    token: str


class ConsumeTokenPayload(ActivationTokenPayload):
    email: Optional[str] = None
    full_name: Optional[str] = None
    password: Optional[str] = None
    turnstile_token: Optional[str] = None


# ============================================================
# 🔐 Activation tokens — schema guard
# ============================================================
# Activation tables are provisioned by the existing webhook flow.
def _get_token_metadata(db: Session, token_value: str) -> dict[str, Any] | None:
    clean_token = str(token_value or "").strip()
    if not clean_token:
        return None

    row = db.execute(
        text(
            """
            SELECT id, email, token, access_type, plan, expires_at, used, used_at, created_at
            FROM activation_tokens
            WHERE token = :token
            LIMIT 1
            """
        ),
        {"token": clean_token},
    ).mappings().first()

    return dict(row) if row else None


def _is_token_valid(row: dict[str, Any] | None) -> bool:
    return token_is_valid(row)


def _lock_token_for_consumption(db: Session, token_value: str) -> dict[str, Any] | None:
    clean_token = str(token_value or "").strip()
    if not clean_token:
        return None

    row = db.execute(
        text(
            """
            SELECT id, email, token, access_type, plan, expires_at, used, used_at, created_at
            FROM activation_tokens
            WHERE token = :token
            LIMIT 1
            FOR UPDATE
            """
        ),
        {"token": clean_token},
    ).mappings().first()

    token_row = dict(row) if row else None
    if not _is_token_valid(token_row):
        return None

    return token_row


def _mark_token_used(db: Session, token_id: int) -> None:
    result = db.execute(
        text(
            """
            UPDATE activation_tokens
            SET used = TRUE,
                used_at = NOW()
            WHERE id = :token_id
              AND used = FALSE
            """
        ),
        {"token_id": int(token_id)},
    )
    if result.rowcount != 1:
        raise HTTPException(409, detail="Lien déjà utilisé.")
    db.flush()


# ============================================================
# 👤 Users — schema compatible helpers
# ============================================================
def _users_columns(db: Session) -> set[str]:
    rows = db.execute(
        text(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_name = 'users'
            """
        )
    ).fetchall()
    return {str(r[0]).lower() for r in rows}


def _password_column(columns: set[str]) -> str:
    for candidate in ("hashed_password", "password_hash", "password"):
        if candidate in columns:
            return candidate
    raise HTTPException(
        status_code=500,
        detail="Aucune colonne mot de passe compatible trouvée dans users.",
    )


def _find_existing_user_id(db: Session, email: str) -> int | None:
    row = db.execute(
        text("SELECT id FROM users WHERE LOWER(email) = LOWER(:email) LIMIT 1"),
        {"email": email},
    ).mappings().first()
    if not row:
        return None
    return int(row["id"])


def _create_new_user(
    db: Session,
    *,
    email: str,
    password: str,
    full_name: str | None,
    plan: str,
) -> int:
    columns = _users_columns(db)
    password_col = _password_column(columns)
    hashed = hash_password(password)

    insert_columns: list[str] = []
    values_sql: list[str] = []
    params: dict[str, Any] = {}

    def add(column: str, placeholder: str, value: Any = None) -> None:
        insert_columns.append(column)
        values_sql.append(placeholder)
        if placeholder.startswith(":"):
            params[placeholder[1:]] = value

    if "email" not in columns:
        raise HTTPException(status_code=500, detail="Colonne email introuvable dans users.")

    add("email", ":email", email)
    add(password_col, ":password_value", hashed)

    clean_full_name = str(full_name or "").strip()
    if clean_full_name:
        if "full_name" in columns:
            add("full_name", ":full_name", clean_full_name)
        elif "name" in columns:
            add("name", ":full_name", clean_full_name)

    if "plan" in columns:
        add("plan", ":plan", plan)

    if "is_active" in columns:
        add("is_active", "TRUE")

    if "created_at" in columns:
        add("created_at", "NOW()")

    if "updated_at" in columns:
        add("updated_at", "NOW()")

    row = db.execute(
        text(
            f"""
            INSERT INTO users ({', '.join(insert_columns)})
            VALUES ({', '.join(values_sql)})
            RETURNING id
            """
        ),
        params,
    ).mappings().first()

    if not row:
        raise HTTPException(status_code=500, detail="Impossible de créer le compte utilisateur.")

    db.flush()
    return int(row["id"])


def _pending_for_activation(db: Session, email: str, *, lock: bool = False):
    # No DDL, commit or status change during validation.
    sql = """
        SELECT id, email, full_name, status, access_type, plan, starts_at, ends_at
        FROM pending_access WHERE email = :email
    """
    if lock:
        sql += " FOR UPDATE"
    return db.execute(text(sql), {"email": email}).mappings().one_or_none()


def _activate_new_user(db: Session, *, email: str, password: str, full_name: str | None,
                       plan: str, pending, access_type: str) -> dict[str, Any]:
    # Caller holds pending_access row lock. Existing accounts must use login/reset.
    user_id = _create_new_user(db=db, email=email, password=password, full_name=full_name, plan=plan)
    sync_plan_quotas(db=db, user_id=user_id, plan=plan)
    result = db.execute(text("""
        UPDATE pending_access SET status = :active, updated_at = NOW()
        WHERE id = :id AND status = :pending
    """), {"id": pending["id"], "pending": access_type + "_pending",
           "active": access_type + "_active"})
    if result.rowcount != 1:
        raise HTTPException(409, detail="Accès modifié. Recommencez la vérification.")
    user = _fetch_user_by_identity(db, user_id=user_id, email=email)
    if not user:
        raise HTTPException(500, detail="Impossible de finaliser le compte.")
    user["plan"] = plan
    user["existing_user"] = False
    return user


# ============================================================
# 🌐 API
# ============================================================
@router.get("/activate-token")
def legacy_activate_token():
    raise HTTPException(405, detail="Rechargez la page d'activation LGD.")


@router.post("/activate-token")
def activate_token(payload: ActivationTokenPayload, response: Response, db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "private, no-store"
    record = _get_token_metadata(db, payload.token)
    if not _is_token_valid(record):
        raise HTTPException(400, detail="Lien invalide, expiré ou déjà utilisé.")
    email = str(record["email"] or "").strip().lower()
    pending = _pending_for_activation(db, email)
    access_type, plan = validate_activation(record, pending, existing_user=bool(_find_existing_user_id(db, email)))
    commercial.check_managed_pending(db, email, access_type)
    return {
        "valid": True,
        "email": email,
        "access_type": access_type,
        "plan": plan,
        "expires_at": record["expires_at"].isoformat(),
        "used": False,
        "turnstile": public_config(access_type),
    }


@router.post("/consume-token")
def consume_token(payload: ConsumeTokenPayload, request: Request = None, db: Session = Depends(get_db)):
    try:
        if commercial.enabled():
            # Serialize provisioning/recovery/activation before taking row locks.
            metadata = _get_token_metadata(db, payload.token)
            if not _is_token_valid(metadata):
                raise HTTPException(400, detail="Lien invalide, expiré ou déjà utilisé.")
            commercial.lock_activation(db, str(metadata["email"]).strip().lower())
        record = _lock_token_for_consumption(db, payload.token)
        if not record:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Token invalide, expiré ou déjà utilisé.",
            )

        token_email = str(record["email"] or "").strip().lower()
        payload_email = str(payload.email or "").strip().lower()
        if payload_email and payload_email != token_email:
            raise HTTPException(403, detail="Ce lien ne correspond pas à cet email.")

        raw_password = str(payload.password or "")
        validate_password(raw_password)
        pending = _pending_for_activation(db, token_email, lock=True)
        access_type, plan = validate_activation(
            record, pending, existing_user=bool(_find_existing_user_id(db, token_email))
        )
        managed = commercial.check_managed_pending(db, token_email, access_type)
        if access_type == "trial":
            if required_for_trial():
                verify_and_reserve(db, payload.turnstile_token)
                # Recheck the link and trial window after the bounded provider call.
                validate_activation(record, pending)
            verdict = evaluate_trial_activation(db, email=token_email, activation_id=int(record["id"]),
                                                client_ip=trusted_client_ip(request))
            if verdict.applied != "allow":
                # Commit only the security record/Turnstile receipt, never an account.
                # Returning a response avoids the HTTPException rollback handler.
                code = 429 if verdict.applied == "rate_limited" else 403
                message = ("Trop de tentatives récentes. Réessaie plus tard."
                           if code == 429 else
                           "Ton essai nécessite une vérification complémentaire. Contacte le support LGD.")
                if verdict.check_id is not None:
                    message += f" Référence : TS-{verdict.check_id}."
                headers = {"Cache-Control": "private, no-store"}
                if code == 429:
                    headers["Retry-After"] = str(verdict.retry_after)
                response = JSONResponse(status_code=code, content={"detail": message}, headers=headers)
                db.commit()
                return response
            # A waiting signal lock must not extend an expired activation.
            validate_activation(record, pending)
        user = _activate_new_user(
            db=db,
            email=token_email,
            password=raw_password,
            full_name=payload.full_name or pending.get("full_name"),
            plan=plan,
            pending=pending,
            access_type=access_type,
        )
        if managed is not None:
            commercial.finalize_paid_activation(db, managed, int(user["id"]))
        _mark_token_used(db, int(record["id"]))

        access_token = create_access_token(
            {
                "sub": str(user["id"]),
                "email": user["email"],
                "user_id": user["id"],
            }
        )

        response = JSONResponse(
            {
                "status": "ok",
                "message": "Compte activé et connecté.",
                "token": access_token,
                "access_token": access_token,
                "token_type": "bearer",
                "email": token_email,
                "access_type": access_type,
                "plan": plan,
                "auto_login": True,
                "user": {
                    "id": user["id"],
                    "email": user["email"],
                    "full_name": user.get("full_name"),
                    "plan": user.get("plan") or plan,
                    "is_active": user.get("is_active", True),
                    "is_admin": user.get("is_admin", False),
                    "existing_user": user.get("existing_user", False),
                },
            }
        )
        response.set_cookie(
            key="lgd_token",
            value=access_token,
            httponly=True,
            secure=True,
            samesite="None",
            max_age=60 * 60 * 24 * 7,
            path="/",
        )
        response.headers["Cache-Control"] = "private, no-store"
        db.commit()
        return response

    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        print("CONSUME_TOKEN_ERROR:", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Impossible de finaliser le compte.")
