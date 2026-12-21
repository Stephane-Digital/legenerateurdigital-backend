from __future__ import annotations

import hmac
import hashlib
import inspect as pyinspect
import json
import os
from typing import Any, Dict, Optional, Set

import requests
from fastapi import HTTPException
from sqlalchemy import inspect as sqla_inspect, text
from sqlalchemy.orm import Session

from services.ai_quota_service import sync_commercial_plan
from services.commercial_event_ledger import lock_subject


DEFAULT_PLAN = "essentiel"
PLAN_LIMITS = {
    "essentiel": 2_000_000,
    "pro": 6_000_000,
    "ultime": 15_000_000,
    "canceled": 0,
}


def _setting(name: str, default: Any = None) -> Any:
    value = os.getenv(name, default)
    return value if value not in (None, "") else default


def _normalize_plan(plan: Any) -> str:
    p = str(plan or "").strip().lower()
    if p in {"canceled", "cancelled", "inactive", "stopped"}:
        return "canceled"
    if p in {"ultimate", "ultime"}:
        return "ultime"
    if p in {"pro", "professional"}:
        return "pro"
    return DEFAULT_PLAN


def _normalize_cancel_mode(mode: Any) -> str:
    raw = str(mode or "").strip().lower()
    if raw in {"immediate", "now", "cancel_now"}:
        return "immediate"
    return "end_of_period"


def _limit_for_plan(plan: Any) -> int:
    return int(PLAN_LIMITS.get(_normalize_plan(plan), PLAN_LIMITS[DEFAULT_PLAN]))


def _ids_from_env(name: str) -> Set[int]:
    raw = str(_setting(name, "") or "").strip()
    if not raw:
        return set()

    out: Set[int] = set()
    for chunk in raw.split(','):
        part = chunk.strip()
        if not part:
            continue
        try:
            out.add(int(part))
        except Exception:
            pass
    return out


def plan_from_priceplan_id(priceplan_id: Optional[int]) -> Optional[str]:
    if priceplan_id is None:
        return None
    if int(priceplan_id) in _ids_from_env('SYSTEMEIO_PRICEPLAN_ULTIME_IDS'):
        return 'ultime'
    if int(priceplan_id) in _ids_from_env('SYSTEMEIO_PRICEPLAN_PRO_IDS'):
        return 'pro'
    if int(priceplan_id) in _ids_from_env('SYSTEMEIO_PRICEPLAN_ESSENTIEL_IDS'):
        return 'essentiel'
    return None


def compute_webhook_signature(secret: str, raw_body: bytes) -> str:
    return hmac.new(secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()


def verify_webhook_signature(secret: str, raw_body: bytes, provided_signature: str) -> bool:
    if not isinstance(secret, str) or len(secret.encode('utf-8')) < 32 or not isinstance(provided_signature, str):
        return False
    expected = compute_webhook_signature(secret, raw_body)
    return bool(provided_signature) and hmac.compare_digest(provided_signature, expected)


def _extract_user_id(user: Any) -> int:
    if isinstance(user, dict):
        return int(user['id'])
    return int(getattr(user, 'id'))


def _extract_user_email(user: Any) -> str:
    if isinstance(user, dict):
        return str(user.get('email') or '').strip().lower()
    return str(getattr(user, 'email', '') or '').strip().lower()


def _extract_user_plan(user: Any) -> str:
    if isinstance(user, dict):
        return _normalize_plan(user.get('plan'))
    return _normalize_plan(getattr(user, 'plan', None))


def _users_columns(db: Session) -> set[str]:
    try:
        engine = db.get_bind()
        return {col['name'] for col in sqla_inspect(engine).get_columns('users')}
    except Exception:
        return set()


def _set_users_plan(db: Session, user_id: int, plan: str) -> None:
    columns = _users_columns(db)
    plan_col = 'plan' if 'plan' in columns else ('subscription_plan' if 'subscription_plan' in columns else None)
    if not plan_col:
        return
    db.execute(text(f"UPDATE users SET {plan_col} = :plan WHERE id = :uid"), {'plan': plan, 'uid': int(user_id)})


def _all_quota_features_for_user(db: Session, user_id: int) -> list[str]:
    rows = db.execute(
        text("SELECT DISTINCT feature FROM ia_quota WHERE user_id = :uid"),
        {'uid': int(user_id)},
    ).fetchall()
    features = [str(r[0]).strip() for r in rows if r and r[0]]
    for fallback in ('global', 'coach'):
        if fallback not in features:
            features.append(fallback)
    return features


def sync_local_subscription_state(
    db: Session,
    *,
    user_id: int,
    plan: str,
    reset_usage: bool,
    source: str,
    commit: bool = True,
) -> Dict[str, Any]:
    # Kept for the authenticated account-cancellation caller. The requested
    # reset flag is intentionally NOT an authorization to mint tokens.
    if plan not in PLAN_LIMITS:
        raise HTTPException(409, detail="Plan commercial à rapprocher.")
    sync_commercial_plan(db, int(user_id), plan)
    if commit:
        db.commit()
    return {
        'ok': True,
        'user_id': int(user_id),
        'plan': plan,
        'tokens_limit': _limit_for_plan(plan),
        'quota_features_updated': ['global', 'coach'],
        'reset_usage': False,
        'source': source,
    }


def _remote_headers() -> Dict[str, str]:
    headers = {
        'Accept': 'application/json',
        'Content-Type': 'application/json',
    }
    api_key = str(_setting('SYSTEME_IO_API_KEY', '') or '').strip()
    if api_key:
        headers['X-API-Key'] = api_key
    bearer = str(_setting('SYSTEME_IO_API_BEARER', '') or '').strip()
    if bearer:
        headers['Authorization'] = f'Bearer {bearer}'
    return headers


def _post_json(url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    response = requests.post(url, json=payload, headers=_remote_headers(), timeout=30)
    content_type = (response.headers.get('content-type') or '').lower()
    body: Any
    if 'application/json' in content_type:
        try:
            body = response.json()
        except Exception:
            body = {'raw': response.text}
    else:
        body = {'raw': response.text}

    if response.status_code not in (200, 201, 202, 204):
        raise HTTPException(
            status_code=502,
            detail={
                'message': 'Annulation Systeme.io refusée',
                'status_code': response.status_code,
                'response': body,
            },
        )

    return {
        'status_code': response.status_code,
        'response': body,
    }


def cancel_subscription_remote(
    *,
    email: str,
    cancel_mode: str,
    user_id: Optional[int] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    clean_email = str(email or '').strip().lower()
    if not clean_email:
        raise HTTPException(status_code=400, detail='Email utilisateur introuvable')

    mode = _normalize_cancel_mode(cancel_mode)
    payload = {
        'email': clean_email,
        'cancel_mode': mode,
        'reason': str(reason or '').strip() or None,
        'user_id': int(user_id) if user_id is not None else None,
    }

    direct_url = str(_setting('SYSTEME_IO_CANCEL_SUBSCRIPTION_URL', '') or '').strip()
    if direct_url:
        result = _post_json(direct_url, payload)
        result['transport'] = 'direct_url'
        return result

    base_url = str(_setting('SYSTEME_IO_API_BASE_URL', '') or '').rstrip('/')
    cancel_path = str(_setting('SYSTEME_IO_CANCEL_SUBSCRIPTION_PATH', '') or '').strip()
    if base_url and cancel_path:
        final_url = f"{base_url}/{cancel_path.lstrip('/')}"
        result = _post_json(final_url, payload)
        result['transport'] = 'api_path'
        return result

    webhook_url = str(_setting('SYSTEME_IO_CANCEL_SUBSCRIPTION_WEBHOOK_URL', '') or '').strip()
    if webhook_url:
        result = _post_json(webhook_url, payload)
        result['transport'] = 'webhook_url'
        return result

    raise HTTPException(
        status_code=503,
        detail=(
            'Aucune action réelle Systeme.io configurée. '
            'Ajoute SYSTEME_IO_CANCEL_SUBSCRIPTION_URL, '
            'ou SYSTEME_IO_API_BASE_URL + SYSTEME_IO_CANCEL_SUBSCRIPTION_PATH, '
            'ou SYSTEME_IO_CANCEL_SUBSCRIPTION_WEBHOOK_URL.'
        ),
    )


def cancel_subscription_for_user(
    db: Session,
    *,
    user: Any,
    cancel_mode: str,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    user_id = _extract_user_id(user)
    email = _extract_user_email(user)
    base_plan = _extract_user_plan(user)

    remote = cancel_subscription_remote(
        email=email,
        cancel_mode=cancel_mode,
        user_id=user_id,
        reason=reason,
    )

    if _normalize_cancel_mode(cancel_mode) == 'immediate':
        # The remote call has succeeded. Preserve usage and serialize local
        # cancellation against verified webhooks for the same subject.
        try:
            lock_subject(db, email)
            local = sync_local_subscription_state(
                db, user_id=user_id, plan="canceled", reset_usage=False,
                source="auth_cancel_immediate", commit=False,
            )
            subject = hashlib.sha256(("sio:subject:" + email.lower()).encode()).hexdigest()
            db.execute(text("""
                UPDATE lgd_commercial_bindings SET state='canceled',
                   occurred_at=GREATEST(occurred_at,CURRENT_TIMESTAMP)
                WHERE subject_key=:subject
            """), {"subject":subject})
            db.commit()
        except Exception:
            db.rollback()
            raise
    else:
        local = {
            'ok': True,
            'user_id': user_id,
            'plan': base_plan,
            'tokens_limit': _limit_for_plan(base_plan),
            'quota_features_updated': [],
            'reset_usage': False,
            'source': 'auth_cancel_end_of_period_pending_webhook',
        }

    return {
        'ok': True,
        'user_id': user_id,
        'email': email,
        'cancel_mode': _normalize_cancel_mode(cancel_mode),
        'remote': remote,
        'local': local,
    }


def _extract_event_name(event_name: Any, payload: Dict[str, Any]) -> str:
    raw = str(event_name or payload.get('event') or payload.get('type') or payload.get('name') or '').strip().upper()
    return raw.replace(' ', '_').replace('-', '_')


def _extract_payload_email(payload: Dict[str, Any]) -> str:
    customer = payload.get('customer') or {}
    contact = payload.get('contact') or {}
    for value in (
        customer.get('email'),
        contact.get('email'),
        payload.get('email'),
        payload.get('customer_email'),
    ):
        clean = str(value or '').strip().lower()
        if clean:
            return clean
    return ''


def _extract_priceplan_id(payload: Dict[str, Any]) -> Optional[int]:
    candidates = [
        (payload.get('pricePlan') or {}).get('id'),
        (payload.get('price_plan') or {}).get('id'),
        payload.get('pricePlanId'),
        payload.get('price_plan_id'),
        payload.get('offer_id'),
    ]
    for candidate in candidates:
        try:
            if candidate is not None and str(candidate).strip() != '':
                return int(candidate)
        except Exception:
            pass
    return None


def _get_user_id_by_email(db: Session, email: str) -> Optional[int]:
    row = db.execute(
        text('SELECT id FROM users WHERE LOWER(email) = LOWER(:email) ORDER BY id DESC LIMIT 1'),
        {'email': str(email or '').strip().lower()},
    ).fetchone()
    return int(row[0]) if row else None


def apply_webhook_event(
    db: Session,
    *,
    payload: Dict[str, Any],
    event_name: Any,
) -> Dict[str, Any]:
    """Compatibility symbol only: raw dictionaries are not authenticated proof."""
    raise HTTPException(401, detail="Utilisez la réception commerciale authentifiée.")
