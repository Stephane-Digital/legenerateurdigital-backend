from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from schemas.coach_profile_schema import CoachProfileOut, CoachProfileReplaceIn, CoachProfileUpdateIn
from services.coach_profile_service import read_profile, write_profile_patch, write_profile_replace

try:
    from services.coach_profile_service import patch_business_project
except Exception:  # pragma: no cover - compat prod si service non encore mis à jour
    patch_business_project = None  # type: ignore

# --- deps: get_db + current user ---
try:
    from db import get_db  # type: ignore
except Exception:
    from database import get_db  # type: ignore

# Auth dependency (robust import)
get_current_user = None
for _path in (
    "auth",
    "routes.auth",
    "routes.auth_routes",
    "routes.auth_user",
    "utils.auth",
    "dependencies.auth",
):
    try:
        mod = __import__(_path, fromlist=["get_current_user"])
        get_current_user = getattr(mod, "get_current_user")
        break
    except Exception:
        continue

if get_current_user is None:
    # last resort: import from routes/auth.py typical LGD
    try:
        from routes.auth import get_current_user  # type: ignore
    except Exception:
        get_current_user = None

router = APIRouter(prefix="/coach-profile", tags=["CoachProfile"])


class CoachBusinessProjectPatchIn(BaseModel):
    """
    Patch dédié au futur moteur FormAction.
    Tous les champs sont optionnels pour permettre des sauvegardes progressives.
    """
    project_type: Optional[str] = None
    business_mode: Optional[str] = None
    project_status: Optional[str] = None
    project_label: Optional[str] = None
    project_name: Optional[str] = None
    offer_name: Optional[str] = None
    niche: Optional[str] = None
    audience: Optional[str] = None
    pain: Optional[str] = None
    promise: Optional[str] = None
    product_type: Optional[str] = None
    price: Optional[str] = None
    recommended_platform: Optional[str] = None
    estimated_days_to_launch: Optional[int] = Field(default=None, ge=0)
    current_step: Optional[str] = None
    next_action: Optional[str] = None
    extra: Optional[Dict[str, Any]] = None


def _user_id_from_user(u) -> int:
    # LGD: user may be Pydantic model or SQLAlchemy model
    if hasattr(u, "id"):
        return int(getattr(u, "id"))
    if isinstance(u, dict) and "id" in u:
        return int(u["id"])
    raise HTTPException(status_code=401, detail="Utilisateur non authentifié")


def _clean_project_patch(payload: CoachBusinessProjectPatchIn) -> Dict[str, Any]:
    data = payload.model_dump(exclude_none=True)
    extra = data.pop("extra", None)

    if isinstance(extra, dict):
        data.update(extra)

    return data


def _fallback_patch_business_project(db: Session, user_id: int, patch: Dict[str, Any]):
    """
    Sécurité si le service dédié n'est pas encore déployé.
    On reste compatible avec write_profile_patch existant.
    """
    current = read_profile(db, user_id)
    existing = current.get("alex_business_project")
    if not isinstance(existing, dict):
        existing = {}

    merged = {
        **existing,
        **patch,
        "source": patch.get("source") or existing.get("source") or "coach_profile_route",
    }

    return write_profile_patch(db, user_id, patch={"alex_business_project": merged})



@router.get("/business-project")
def get_my_business_project(db: Session = Depends(get_db), user=Depends(get_current_user)):  # type: ignore
    """
    LGD — Coach Alex FormAction
    Retourne la mémoire projet business de l'utilisateur.
    """
    if get_current_user is None:
        raise HTTPException(status_code=500, detail="Auth dependency get_current_user introuvable")

    user_id = _user_id_from_user(user)
    profile = read_profile(db, user_id)
    project = profile.get("alex_business_project") or {}

    return {
        "user_id": user_id,
        "alex_business_project": project if isinstance(project, dict) else {},
    }


@router.patch("/business-project")
def patch_my_business_project(payload: CoachBusinessProjectPatchIn, db: Session = Depends(get_db), user=Depends(get_current_user)):  # type: ignore
    """
    LGD — Coach Alex FormAction
    Sauvegarde progressive du projet business : produit digital, affiliation, ebook, plateforme, étape, mission suivante.
    """
    if get_current_user is None:
        raise HTTPException(status_code=500, detail="Auth dependency get_current_user introuvable")

    user_id = _user_id_from_user(user)
    patch = _clean_project_patch(payload)

    if patch_business_project is not None:
        patch_business_project(db, user_id, patch=patch)  # type: ignore
    else:
        _fallback_patch_business_project(db, user_id, patch)

    profile = read_profile(db, user_id)
    project = profile.get("alex_business_project") or {}

    return {
        "user_id": user_id,
        "alex_business_project": project if isinstance(project, dict) else {},
    }


class BusinessPilotUpdate(BaseModel):
    scope: str = Field(min_length=1, max_length=100)
    revision: int = Field(ge=0)
    dailyMinutes: int = Field(ge=1, le=1440)
    monthlyTargetEUR: Optional[float] = Field(default=None, ge=0, le=100000000)
    priceEUR: Optional[float] = Field(default=None, ge=0, le=100000000)
    maturity: str = Field(max_length=100)
    modelDetails: str = Field(max_length=2000)
    emailCount: Optional[int] = Field(default=None, ge=0, le=100000000)
    emailPermission: str = Field(max_length=100)
    assets: list[str] = Field(max_length=20)
    blockers: list[str] = Field(max_length=20)


@router.patch("/business-project/pilot")
def update_business_pilot(payload: BusinessPilotUpdate, db: Session = Depends(get_db), user=Depends(get_current_user)):
    from models.coach_profile_model import CoachProfile
    from services.coach_profile_service import normalize_business_project, _safe_json_loads
    from datetime import datetime
    import json
    uid = _user_id_from_user(user)
    cp = db.query(CoachProfile).filter(CoachProfile.user_id == uid).populate_existing().with_for_update().one_or_none()
    profile = _safe_json_loads(cp.profile_json) if cp else {}
    project = profile.get("alex_business_project") or {}
    form = (profile.get("coach_v2") or {}).get("context") or {}
    memory = project.get("business_memory_v4") or {}
    if not cp or form.get("startedAtISO") != payload.scope or not project.get("offerDescription") or project.get("offerDescription") != form.get("offerDescription") or memory.get("revision", 0) != payload.revision:
        raise HTTPException(409, "Projet modifié ou non concordant")
    mission = profile.get("alex_dynamic_mission_v1") or {}
    if mission.get("status") == "active":
        raise HTTPException(409, "Termine la mission active avant de modifier les paramètres")
    resources = dict(project.get("businessResourcesV3") or {})
    email = dict(resources.get("emailAudience") or {})
    if payload.emailCount is not None:
        email.update(hasList=payload.emailCount > 0, contactCount=payload.emailCount, marketingPermission=payload.emailPermission if payload.emailCount else "", sources=email.get("sources", []) if payload.emailCount else [])
    resources.update(dailyMinutes=payload.dailyMinutes, monthlyTargetEUR=payload.monthlyTargetEUR, priceEUR=payload.priceEUR, maturity=payload.maturity, modelDetails=payload.modelDetails, emailAudience=email, assets=payload.assets, blockers=payload.blockers)
    if any(len(x) > 200 for x in payload.assets + payload.blockers):
        raise HTTPException(422, "Paramètre trop long")
    project = normalize_business_project({**project, "businessResourcesV3": resources})
    project["business_memory_v4"]["revision"] = payload.revision + 1
    profile["alex_business_project"] = project
    cp.profile_json = json.dumps(profile, ensure_ascii=False, allow_nan=False)
    cp.updated_at = datetime.utcnow()
    db.commit()
    return {"alex_business_project": project}


@router.get("", response_model=CoachProfileOut)
def get_my_profile(db: Session = Depends(get_db), user=Depends(get_current_user)):  # type: ignore
    if get_current_user is None:
        raise HTTPException(status_code=500, detail="Auth dependency get_current_user introuvable")

    user_id = _user_id_from_user(user)
    profile = read_profile(db, user_id)

    # convenience fields (stored in model) are fetched by service replace/patch; here we just return from blob.
    # If you want strictness, keep intent/level/time_per_day duplicated.
    return CoachProfileOut(user_id=user_id, profile=profile, intent=profile.get("intent"), level=profile.get("level"), time_per_day=profile.get("time_per_day"))


@router.put("", response_model=CoachProfileOut)
def replace_my_profile(payload: CoachProfileReplaceIn, db: Session = Depends(get_db), user=Depends(get_current_user)):  # type: ignore
    if get_current_user is None:
        raise HTTPException(status_code=500, detail="Auth dependency get_current_user introuvable")

    user_id = _user_id_from_user(user)

    # mirror convenience fields into the profile blob
    profile = dict(payload.profile or {})
    if payload.intent is not None:
        profile["intent"] = payload.intent
    if payload.level is not None:
        profile["level"] = payload.level
    if payload.time_per_day is not None:
        profile["time_per_day"] = payload.time_per_day

    cp = write_profile_replace(
        db,
        user_id,
        profile=profile,
        intent=payload.intent,
        level=payload.level,
        time_per_day=payload.time_per_day,
    )

    out_profile = read_profile(db, user_id)
    return CoachProfileOut(user_id=user_id, profile=out_profile, intent=cp.intent, level=cp.level, time_per_day=cp.time_per_day)


@router.patch("", response_model=CoachProfileOut)
def patch_my_profile(payload: CoachProfileUpdateIn, db: Session = Depends(get_db), user=Depends(get_current_user)):  # type: ignore
    if get_current_user is None:
        raise HTTPException(status_code=500, detail="Auth dependency get_current_user introuvable")

    user_id = _user_id_from_user(user)

    patch = payload.profile or {}
    if payload.intent is not None:
        patch["intent"] = payload.intent
    if payload.level is not None:
        patch["level"] = payload.level
    if payload.time_per_day is not None:
        patch["time_per_day"] = payload.time_per_day

    cp = write_profile_patch(
        db,
        user_id,
        patch=patch,
        intent=payload.intent,
        level=payload.level,
        time_per_day=payload.time_per_day,
    )

    out_profile = read_profile(db, user_id)
    return CoachProfileOut(user_id=user_id, profile=out_profile, intent=cp.intent, level=cp.level, time_per_day=cp.time_per_day)


@router.get("/business-memory-diagnostic")
def get_my_business_memory_diagnostic(db: Session = Depends(get_db), user=Depends(get_current_user)):
    """S6.B.6 TER: authenticated, read-only diagnostic; no AI or profile creation."""
    from models.coach_profile_model import CoachProfile
    from services.alex_conversation_service import _parse_json, _valid_messages, consolidated_acquis
    from fastapi.responses import JSONResponse
    cp = db.query(CoachProfile).filter(CoachProfile.user_id == _user_id_from_user(user)).one_or_none()
    profile = _parse_json(cp.profile_json) if cp is not None else {}
    def obj(value):
        return value if isinstance(value, dict) else {}
    project = obj(profile.get("alex_business_project"))
    form = obj(obj(profile.get("coach_v2")).get("context"))
    conversation = obj(profile.get("alex_conversation_v1"))
    identity = obj(conversation.get("active_project"))
    scope = form.get("startedAtISO")
    official = dict(project)
    for key in ("offerDescription", "targetAudienceDescription", "businessModel", "customObjective", "businessGoal", "timePerDay"):
        if form.get(key) is not None:
            official[key] = form[key]
    official["_conversation_project_scope"] = scope
    messages = _valid_messages(profile)
    boundary = conversation.get("project_start_id")
    memory = obj(project.get("business_memory_v4"))
    counts = {}
    for kind in ("deliverables", "decisions", "open_questions"):
        records = list(obj(memory.get(kind)).values())
        counts[kind] = {"total": len(records), "matching_scope": sum(1 for r in records if isinstance(r, dict) and scope and r.get("project_scope") == scope)}
    view = consolidated_acquis(official, scope, conversation)
    from copy import deepcopy
    from services.alex_conversation_service import recover_scoped_acquis
    simulated_profile = deepcopy(profile)
    recovery_trace = {}
    simulated_count = recover_scoped_acquis(simulated_profile, trace=recovery_trace)
    simulated_project = obj(simulated_profile.get("alex_business_project"))
    simulated_official = dict(official)
    simulated_official["business_memory_v4"] = simulated_project.get("business_memory_v4")
    simulated_view = consolidated_acquis(simulated_official, scope, conversation)
    return JSONResponse(headers={"Cache-Control": "no-store"}, content={
        "recovery_trace": recovery_trace,
        "simulated_recovered": simulated_count,
        "simulated_consolidated_count": len(simulated_view.get("items", [])),
        "profile_exists": cp is not None,
        "scope_present": bool(scope),
        "identity_present": bool(identity),
        "identity_matches": {key: identity.get(key) == official.get(key) for key in ("_conversation_project_scope", "offerDescription", "businessModel", "customObjective")},
        "stored_offer_matches_effective": project.get("offerDescription") == official.get("offerDescription"),
        "history": {"count": len(messages), "boundary_present": bool(boundary), "boundary_retained": bool(boundary and any(m["id"] == boundary for m in messages)),
                    "user_messages": sum(m["role"] == "user" for m in messages),
                    "explicit_outline_acceptance_present": any(m["role"] == "user" and "sommaire me convient" in m["content"].casefold() for m in messages)},
        "memory_revision": memory.get("revision"),
        "record_counts": counts,
        "consolidated_count": len(view.get("items", [])),
        "consolidated_items": [{"kind": item["kind"], "title": item["title"], "statuses": item["observed_statuses"]} for item in view.get("items", [])],
        "note": "Read-only projection; does not prove OpenAI received the context."
    })


@router.post("/business-memory-recover")
def recover_my_business_memory(db: Session = Depends(get_db), user=Depends(get_current_user), confirmed_legacy: dict | None = None):
    """Explicit, idempotent recovery for the authenticated account only."""
    import json
    from datetime import datetime
    from models.coach_profile_model import CoachProfile
    from services.alex_conversation_service import _parse_json, recover_scoped_acquis
    cp = db.query(CoachProfile).filter(CoachProfile.user_id == _user_id_from_user(user)).populate_existing().with_for_update().one_or_none()
    if cp is None:
        return {"recovered": 0, "reason": "profile_missing"}
    profile = _parse_json(cp.profile_json)
    count = recover_scoped_acquis(profile, confirmed_legacy=confirmed_legacy)
    if count:
        cp.profile_json = json.dumps(profile, ensure_ascii=False)
        cp.updated_at = datetime.utcnow()
        db.commit()
    else:
        db.rollback()
    return {"recovered": count}
