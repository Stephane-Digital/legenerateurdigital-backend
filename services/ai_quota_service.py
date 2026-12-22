from __future__ import annotations

import datetime
from typing import Any

from sqlalchemy.orm import Session

from services.user_entitlements import clear_plan_override, get_effective_plan, get_plan_state, set_base_plan
from services.ai_generation_access import require_generation_access

try:
    from models.ia_quota_model import IAQuota as QuotaModel  # type: ignore
except Exception:
    try:
        from models.ia_quota_model import IaQuota as QuotaModel  # type: ignore
    except Exception:
        QuotaModel = None  # type: ignore


# ======================================================
# LGD — SOURCE DE VÉRITÉ QUOTAS = ia_quota
#
# Trial = 150 000 total (20 000 / jour sur 7 jours)
# Essentiel = 2 000 000
# Pro = 6 000 000
# Ultime = 15 000 000
#
# Correctif coût IA 2026-05 :
# - Tous les appels IA consomment le bucket canonique "global".
# - Le plafond journalier est réellement bloquant SANS migration DB.
# - Le suivi journalier utilise une ligne technique ia_quota par jour :
#   feature="global_daily:YYYY-MM-DD".
# - Le frontend continue de lire /ai-quota/global comme avant.
# ======================================================

_CANONICAL_FEATURE = "global"
_DAILY_FEATURE_PREFIX = "global_daily:"
_LEGACY_FEATURES_TO_SYNC = ("coach",)


def _to_int(v: Any, default: int = 0) -> int:
    try:
        if v is None:
            return default
        return int(v)
    except Exception:
        try:
            return int(float(v))
        except Exception:
            return default


def _default_limit_for_plan(plan: str) -> int:
    p = (plan or "").lower()
    if "cancel" in p or "inactive" in p or "stopped" in p:
        return 0
    if "trial" in p or "azur" in p or "starter" in p or "decouverte" in p or "découverte" in p:
        return 150_000
    if "ult" in p:
        return 15_000_000
    if "pro" in p:
        return 6_000_000
    return 2_000_000


def _daily_limit_for_plan(plan: str, monthly_limit: int) -> int:
    p = (plan or "").lower()
    if "cancel" in p or "inactive" in p or "stopped" in p or int(monthly_limit or 0) <= 0:
        return 0
    if "trial" in p or "azur" in p or "starter" in p or "decouverte" in p or "découverte" in p:
        return 20_000
    if "ult" in p or int(monthly_limit or 0) == 15_000_000:
        return 500_000
    if "pro" in p or int(monthly_limit or 0) == 6_000_000:
        return 250_000
    return 80_000


def _today_key() -> str:
    return datetime.datetime.now(datetime.timezone.utc).date().isoformat()


def _daily_feature() -> str:
    return f"{_DAILY_FEATURE_PREFIX}{_today_key()}"


def _get_used(quota: Any) -> int:
    if hasattr(quota, "tokens_used"):
        return _to_int(getattr(quota, "tokens_used", 0), 0)
    if hasattr(quota, "used_tokens"):
        return _to_int(getattr(quota, "used_tokens", 0), 0)
    return 0


def _set_used(quota: Any, value: int) -> None:
    v = max(0, int(value))
    if hasattr(quota, "tokens_used"):
        setattr(quota, "tokens_used", v)
        return
    if hasattr(quota, "used_tokens"):
        setattr(quota, "used_tokens", v)
        return


def _get_limit(quota: Any) -> int:
    if hasattr(quota, "credits") and getattr(quota, "credits", None) is not None:
        return _to_int(getattr(quota, "credits", 0), 0)
    if hasattr(quota, "tokens_limit") and getattr(quota, "tokens_limit", None) is not None:
        return _to_int(getattr(quota, "tokens_limit", 0), 0)
    if hasattr(quota, "limit_tokens") and getattr(quota, "limit_tokens", None) is not None:
        return _to_int(getattr(quota, "limit_tokens", 0), 0)
    return 0


def _set_limit(quota: Any, value: int) -> None:
    v = max(0, int(value))
    if hasattr(quota, "credits"):
        setattr(quota, "credits", v)
        return
    if hasattr(quota, "tokens_limit"):
        setattr(quota, "tokens_limit", v)
        return
    if hasattr(quota, "limit_tokens"):
        setattr(quota, "limit_tokens", v)
        return


def _set_remaining(quota: Any, remaining: int) -> None:
    if hasattr(quota, "remaining"):
        try:
            setattr(quota, "remaining", max(0, int(remaining)))
        except Exception:
            pass


def _set_plan(quota: Any, plan: str) -> None:
    if hasattr(quota, "plan"):
        try:
            setattr(quota, "plan", str(plan or "essentiel").lower())
        except Exception:
            pass


def _get_plan(quota: Any) -> str:
    return str(getattr(quota, "plan", None) or "essentiel").lower()


def _set_reset_at(quota: Any, value: datetime.datetime | None) -> None:
    if hasattr(quota, "reset_at"):
        try:
            setattr(quota, "reset_at", value)
        except Exception:
            pass


def _next_midnight_utc() -> datetime.datetime:
    now = datetime.datetime.now(datetime.timezone.utc)
    tomorrow = now.date() + datetime.timedelta(days=1)
    return datetime.datetime.combine(tomorrow, datetime.time.min, tzinfo=datetime.timezone.utc)


def _query_quota(db: Session, user_id: int, feature: str):
    if QuotaModel is None:
        raise RuntimeError("QuotaModel introuvable (models.ia_quota_model)")

    query = db.query(QuotaModel).filter(QuotaModel.user_id == int(user_id))  # type: ignore
    if hasattr(QuotaModel, "feature"):
        query = query.filter(QuotaModel.feature == feature)  # type: ignore
    return query.first()


def _create_quota(db: Session, user_id: int, feature: str, *, plan: str, limit: int, used: int = 0):
    if QuotaModel is None:
        raise RuntimeError("QuotaModel introuvable (models.ia_quota_model)")

    quota = QuotaModel()  # type: ignore
    setattr(quota, "user_id", int(user_id))
    if hasattr(quota, "feature"):
        setattr(quota, "feature", feature)
    _set_plan(quota, plan)
    _set_limit(quota, limit)
    _set_used(quota, used)
    _set_remaining(quota, max(limit - used, 0))
    if feature.startswith(_DAILY_FEATURE_PREFIX):
        _set_reset_at(quota, _next_midnight_utc())
    db.add(quota)
    db.flush()
    db.refresh(quota)
    return quota


def get_or_create_quota(db: Session, user_id: int, feature: str = _CANONICAL_FEATURE):
    """Retourne le quota demandé, en gardant `global` comme source d'affichage.

    Les anciennes features restent lisibles pour compatibilité, mais toute consommation
    réelle passe par update_quota(), qui force le bucket global + daily.
    """
    if QuotaModel is None:
        raise RuntimeError("QuotaModel introuvable (models.ia_quota_model)")

    feature = (feature or _CANONICAL_FEATURE).strip() or _CANONICAL_FEATURE
    quota = _query_quota(db, int(user_id), feature)

    if quota:
        limit = _get_limit(quota)
        if not feature.startswith(_DAILY_FEATURE_PREFIX):
            plan = _get_plan(quota)
            plan_limit = _default_limit_for_plan(plan)
            if limit <= 0 or limit < plan_limit:
                _set_limit(quota, plan_limit)
                _set_remaining(quota, max(_get_limit(quota) - _get_used(quota), 0))
                db.add(quota)
                db.flush()
                db.refresh(quota)
        return quota

    # Si on crée une feature non-global, on récupère le plan du global si possible.
    plan = "essentiel"
    global_quota = None
    if feature != _CANONICAL_FEATURE:
        global_quota = _query_quota(db, int(user_id), _CANONICAL_FEATURE)
        if global_quota:
            plan = _get_plan(global_quota)

    if feature.startswith(_DAILY_FEATURE_PREFIX):
        monthly_limit = _get_limit(global_quota) if global_quota else _default_limit_for_plan(plan)
        limit = _daily_limit_for_plan(plan, monthly_limit)
    else:
        limit = _default_limit_for_plan(plan)

    return _create_quota(db, int(user_id), feature, plan=plan, limit=limit, used=0)


def _get_global_quota(db: Session, user_id: int):
    quota = get_or_create_quota(db, int(user_id), _CANONICAL_FEATURE)
    limit = _get_limit(quota)
    if limit <= 0:
        _set_limit(quota, _default_limit_for_plan(_get_plan(quota)))
        _set_remaining(quota, max(_get_limit(quota) - _get_used(quota), 0))
        db.add(quota)
        db.flush()
        db.refresh(quota)
    return quota


def _get_daily_quota(db: Session, user_id: int, *, plan: str, monthly_limit: int):
    feature = _daily_feature()
    daily_limit = _daily_limit_for_plan(plan, monthly_limit)
    quota = _query_quota(db, int(user_id), feature)
    if quota is None:
        quota = _create_quota(db, int(user_id), feature, plan=plan, limit=daily_limit, used=0)
    else:
        _set_plan(quota, plan)
        _set_limit(quota, daily_limit)
        _set_remaining(quota, max(daily_limit - _get_used(quota), 0))
        _set_reset_at(quota, _next_midnight_utc())
        db.add(quota)
        db.flush()
        db.refresh(quota)
    return quota


def sync_plan_quotas(db: Session, user_id: int, plan: str) -> None:
    """Synchronise le plan réel reçu depuis Systeme.io / auth.

    - le plan de base est stocké dans user_plan_state ;
    - un bonus actif reste respecté ;
    - canceled annule le bonus et bloque réellement l'IA.
    """
    clean_base_plan = str(plan or "essentiel").lower()

    if "cancel" in clean_base_plan or "inactive" in clean_base_plan or "stopped" in clean_base_plan:
        clean_base_plan = "canceled"
        try:
            clear_plan_override(db, user_id=int(user_id))
        except Exception:
            pass

    set_base_plan(db, user_id=int(user_id), base_plan=clean_base_plan, source="sync_plan_quotas")

    effective_plan, _override = get_effective_plan(db, user_id=int(user_id), base_plan=clean_base_plan)
    clean_plan = str(effective_plan or clean_base_plan or "essentiel").lower()
    limit_tokens = _default_limit_for_plan(clean_plan)

    global_quota = get_or_create_quota(db, int(user_id), feature=_CANONICAL_FEATURE)
    _set_plan(global_quota, clean_plan)
    _set_used(global_quota, 0)
    _set_limit(global_quota, limit_tokens)
    _set_remaining(global_quota, limit_tokens)
    db.add(global_quota)

    for feature_name in _LEGACY_FEATURES_TO_SYNC:
        quota = get_or_create_quota(db, int(user_id), feature=feature_name)
        _set_plan(quota, clean_plan)
        _set_used(quota, 0)
        _set_limit(quota, limit_tokens)
        _set_remaining(quota, limit_tokens)
        db.add(quota)

    daily_quota = _get_daily_quota(db, int(user_id), plan=clean_plan, monthly_limit=limit_tokens)
    _set_used(daily_quota, 0)
    _set_remaining(daily_quota, _daily_limit_for_plan(clean_plan, limit_tokens))
    db.add(daily_quota)

    db.flush()


def sync_commercial_plan(db: Session, user_id: int, plan: str) -> None:
    """Change rights without minting tokens or changing historical daily buckets.

    Must share the ingress receipt transaction. Lock the canonical global row
    before entitlements, matching update_quota's lock order. Missing global
    state is a reconciliation problem, not an implicit Essentiel entitlement.
    """
    from fastapi import HTTPException
    if plan not in {"essentiel", "pro", "ultime", "canceled"}:
        raise HTTPException(409, detail="Plan commercial à vérifier.")
    if QuotaModel is None:
        raise HTTPException(503, detail="Droits IA indisponibles.")
    uid = int(user_id)
    row = db.query(QuotaModel).filter(QuotaModel.user_id == uid,
                                    QuotaModel.feature == _CANONICAL_FEATURE
                                    ).populate_existing().with_for_update().one_or_none()
    if row is None:
        raise HTTPException(409, detail="Quota canonique à rapprocher.")
    if plan == "canceled":
        clear_plan_override(db, user_id=uid)
    set_base_plan(db, user_id=uid, base_plan=plan, source="verified_commercial_event")
    effective, _ = get_effective_plan(db, user_id=uid, base_plan=plan)
    if plan == "canceled":
        effective = "canceled"
    if effective not in {"essentiel", "pro", "ultime", "azur", "canceled"}:
        raise HTTPException(409, detail="Droits IA à rapprocher.")
    limit = _default_limit_for_plan(effective)
    _set_plan(row, effective)
    _set_limit(row, limit)
    _set_remaining(row, max(limit - _get_used(row), 0))
    db.add(row)
    for feature in _LEGACY_FEATURES_TO_SYNC:
        old = _query_quota(db, uid, feature)
        if old is not None:
            _set_plan(old, effective)
            _set_limit(old, limit)
            _set_remaining(old, max(limit - _get_used(old), 0))
            db.add(old)
    # Update the current day only; never reset usage. The creation of a daily
    # bucket for a new UTC day naturally starts at zero as in normal quota use.
    _get_daily_quota(db, uid, plan=effective, monthly_limit=limit)
    db.flush()



def renew_native_commercial_quota(db: Session, user_id: int, plan: str) -> dict:
    """Only called inside the verified native payment receipt transaction.

    Reset monthly buckets once; keep effective rights, override, daily usage,
    historical daily buckets, and all business data intact. Canonical row lock
    serializes this operation against generation and Coach reservation/settlement.
    Caller stores the returned consumption snapshot with the paid-cycle receipt.
    """
    from fastapi import HTTPException
    from sqlalchemy import text
    if plan not in {"essentiel", "pro", "ultime"} or QuotaModel is None:
        raise HTTPException(409, detail="Renouvellement à rapprocher.")
    uid=int(user_id)
    row=db.query(QuotaModel).filter(QuotaModel.user_id==uid,QuotaModel.feature==_CANONICAL_FEATURE).populate_existing().with_for_update().one_or_none()
    if row is None:
        raise HTTPException(409, detail="Quota canonique à rapprocher.")
    base=db.execute(text("SELECT base_plan FROM user_plan_state WHERE user_id=:uid FOR UPDATE"),{"uid":uid}).scalar_one_or_none()
    if base!=plan:
        raise HTTPException(409, detail="Plan commercial à rapprocher.")
    state=get_plan_state(db,user_id=uid,base_plan=plan)
    require_generation_access(db,uid,state=state)
    effective=state.get("effective_plan")
    if effective not in {"essentiel","pro","ultime","azur"} or _get_plan(row)!=effective or _get_limit(row)!=_default_limit_for_plan(effective):
        raise HTTPException(409, detail="Quota effectif à rapprocher.")
    legacy=db.query(QuotaModel).filter(QuotaModel.user_id==uid,QuotaModel.feature=="coach").populate_existing().with_for_update().one_or_none()
    if legacy is not None and (_get_plan(legacy)!=effective or _get_limit(legacy)!=_get_limit(row)):
        raise HTTPException(409, detail="Quota historique à rapprocher.")
    before={"global_used":_get_used(row),"coach_used":_get_used(legacy) if legacy is not None else None}
    if any(v is not None and v<0 for v in before.values()):
        raise HTTPException(409, detail="Compteur à rapprocher.")
    for bucket in (row,legacy):
        if bucket is not None:
            _set_used(bucket,0)
            _set_remaining(bucket,_get_limit(bucket))
            db.add(bucket)
    db.flush()
    return before

def update_quota(db: Session, user_id: int, amount: int, feature: str = _CANONICAL_FEATURE, *, commit: bool = True):
    """Décrémente réellement le quota IA.

    Important : `feature` est conservé dans la signature pour compatibilité,
    mais la consommation est volontairement centralisée sur `global` pour éviter
    les contournements coach/lead/emailing.
    """
    amt = _to_int(amount, 0)
    if amt <= 0:
        amt = 1

    global_quota = _get_global_quota(db, int(user_id))
    # Serialize canonical quota writers and refresh any previously loaded ORM row.
    global_quota = db.query(QuotaModel).filter(
        QuotaModel.id == global_quota.id
    ).populate_existing().with_for_update().one()

    state = get_plan_state(db, user_id=int(user_id), base_plan=_get_plan(global_quota))
    require_generation_access(db, int(user_id), state=state)
    effective_plan = state["effective_plan"]
    effective_limit = _default_limit_for_plan(effective_plan)
    if _get_plan(global_quota) != effective_plan or _get_limit(global_quota) != effective_limit:
        _set_plan(global_quota, effective_plan)
        _set_limit(global_quota, effective_limit)
        _set_remaining(global_quota, max(effective_limit - _get_used(global_quota), 0))
        db.add(global_quota)
        db.flush()
        db.refresh(global_quota)

    plan = _get_plan(global_quota)
    monthly_limit = _get_limit(global_quota)
    monthly_used = _get_used(global_quota)

    daily_quota = _get_daily_quota(db, int(user_id), plan=plan, monthly_limit=monthly_limit)
    daily_limit = _get_limit(daily_quota)
    daily_used = _get_used(daily_quota)

    if monthly_limit <= 0 or daily_limit <= 0:
        return None

    if daily_used + amt > daily_limit:
        return None

    if monthly_used + amt > monthly_limit:
        return None

    _set_used(global_quota, monthly_used + amt)
    _set_remaining(global_quota, max(monthly_limit - _get_used(global_quota), 0))
    db.add(global_quota)

    _set_used(daily_quota, daily_used + amt)
    _set_remaining(daily_quota, max(daily_limit - _get_used(daily_quota), 0))
    _set_reset_at(daily_quota, _next_midnight_utc())
    db.add(daily_quota)

    if commit:
        db.commit()
    else:
        db.flush()
    db.refresh(global_quota)
    return global_quota


def reserve_coach_quota(db: Session, user_id: int, amount: int):
    """Reserve inside the caller transaction; never commit before settlement.

    Caller must settle exactly once or roll back, using the same session.
    The canonical row lock remains held until transaction completion.
    """
    if type(amount) is not int or amount <= 0:
        raise ValueError("Invalid reservation amount")
    daily_feature = _daily_feature()
    quota = update_quota(db, user_id, amount, commit=False)
    if quota is None:
        return None
    daily = _query_quota(db, user_id, daily_feature)
    if daily is None:
        raise RuntimeError("Reservation daily bucket missing")
    return {"global": quota, "daily": daily, "amount": amount,
            "transaction": db.get_transaction(), "settled": False}


def settle_coach_quota(db: Session, reservation: dict, actual: int):
    """Adjust both reserved buckets atomically, without calling update_quota again.

    If actual exceeds available capacity, fail closed; caller rolls back and
    must not deliver the generated response. Zero releases the reservation.
    """
    if type(actual) is not int or actual < 0:
        raise ValueError("Invalid measured usage")
    if reservation["settled"] or reservation["transaction"] is not db.get_transaction() or not db.in_transaction():
        raise RuntimeError("Invalid or already settled reservation")
    delta = actual - reservation["amount"]
    quotas = (reservation["global"], reservation["daily"])
    for quota in quotas:
        used = _get_used(quota) + delta
        if used < 0 or used > _get_limit(quota):
            raise ValueError("Measured usage exceeds quota capacity")
    for quota in quotas:
        _set_used(quota, _get_used(quota) + delta)
        _set_remaining(quota, _get_limit(quota) - _get_used(quota))
        db.add(quota)
    db.flush()
    reservation["settled"] = True
    return reservation["global"]
