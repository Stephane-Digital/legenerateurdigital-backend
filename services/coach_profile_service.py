from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Dict, Optional

from sqlalchemy.orm import Session
from sqlalchemy.dialects.postgresql import insert

from models.coach_profile_model import CoachProfile


def _safe_json_loads(raw: str) -> Dict[str, Any]:
    try:
        obj = json.loads(raw or "{}")
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    return {}


def _safe_json_dumps(obj: Dict[str, Any]) -> str:
    try:
        return json.dumps(obj or {}, ensure_ascii=False)
    except Exception:
        return "{}"


def _deep_merge(base: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
    """
    Merge récursif léger pour conserver les sous-objets du profil Coach.
    Important pour alex_business_project, coach_v2, real_actions_history, etc.
    """
    out = dict(base or {})

    for key, value in (patch or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value

    return out


def build_default_business_project(project_type: str = "") -> Dict[str, Any]:
    """
    Structure standard du futur moteur FormAction.
    Ne force rien côté frontend : sert seulement de mémoire projet stable.
    """
    now = datetime.utcnow().isoformat()

    return {
        "version": 1,
        "project_type": project_type or "",
        "business_mode": project_type or "",
        "project_status": "DRAFT",
        "project_label": "",
        "project_name": "",
        "offer_name": "",
        "niche": "",
        "audience": "",
        "pain": "",
        "promise": "",
        "product_type": "",
        "price": "",
        "recommended_platform": "",
        "estimated_days_to_launch": None,
        "current_step": "",
        "next_action": "",
        "updated_at": now,
        "created_at": now,
    }


def normalize_business_project(value: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    Normalise sans casser : complète les clés manquantes mais conserve les valeurs existantes.
    """
    base = build_default_business_project()
    if isinstance(value, dict):
        merged = _deep_merge(base, value)
    else:
        merged = base

    # S6.B: additive memory schema; unknown facts stay unknown.
    memory = merged.get("business_memory_v4")
    if not isinstance(memory, dict):
        memory = {}
    merged["business_memory_v4"] = _deep_merge({
        "schema_version": 1,
        "entrepreneur": {},
        "customer": {},
        "resources": {},
        "deliverables": {},
        "decisions": {},
        "mission_results": {},
        "commercial_results": {},
        "open_questions": {},
    }, memory)

    # Derive a read-compatible view from the existing onboarding fields.
    # These are declarations, not proof of completed work.
    resources = merged.get("businessResourcesV3")
    if isinstance(resources, dict):
        view = merged["business_memory_v4"]
        view["resources"] = _deep_merge(
            view["resources"] if isinstance(view["resources"], dict) else {},
            {key: resources[key] for key in ("emailAudience", "assets", "maturity", "modelDetails", "priceEUR") if key in resources},
        )
        view["entrepreneur"] = _deep_merge(
            view["entrepreneur"] if isinstance(view["entrepreneur"], dict) else {},
            {key: resources[key] for key in ("dailyMinutes", "monthlyTargetEUR", "blockers") if key in resources},
        )
    view = merged["business_memory_v4"]
    view["customer"] = _deep_merge(
        view["customer"] if isinstance(view["customer"], dict) else {},
        {key: merged[key] for key in ("targetAudienceDescription", "problemSolved", "transformationPromise") if merged.get(key)},
    )

    merged["updated_at"] = datetime.utcnow().isoformat()
    if not merged.get("created_at"):
        merged["created_at"] = merged["updated_at"]

    return merged


def _locked_profile(db: Session, user_id: int) -> CoachProfile:
    get_or_create(db, user_id)
    return db.query(CoachProfile).filter(CoachProfile.user_id == int(user_id)).populate_existing().with_for_update().one()


def _write_state(cp: CoachProfile) -> Dict[str, Any]:
    # Refuse to turn corrupt persisted JSON into an empty profile on a write.
    value = json.loads(cp.profile_json or "{}")
    if not isinstance(value, dict):
        raise ValueError("Invalid stored profile")
    return value


def _preserve_project_memory(existing, incoming, *, allow_mission_append=False):
    """Server memory wins over client snapshots; dedicated legacy mission append remains supported."""
    if not isinstance(existing, dict):
        existing = {}
    if not isinstance(incoming, dict):
        return existing
    result = _deep_merge(existing, {k: v for k, v in incoming.items() if k != "business_memory_v4"})
    memory = existing.get("business_memory_v4")
    supplied = incoming.get("business_memory_v4")
    if isinstance(memory, dict):
        memory = dict(memory)
    else:
        memory = {}
    if allow_mission_append and isinstance(supplied, dict):
        additions = supplied.get("mission_results")
        old_results = memory.get("mission_results", {})
        if isinstance(additions, dict) and isinstance(old_results, dict):
            # Immutable existing results. The legacy UI creates a fresh result key for each declaration.
            fresh = {k: v for k, v in additions.items()
                     if k not in old_results and isinstance(v, dict)
                     and v.get("source") == "user_feedback"
                     and v.get("status") in ("declared_completed", "in_progress")}
            if fresh:
                memory["mission_results"] = {**old_results, **fresh}
    if "business_memory_v4" in existing or "business_memory_v4" in incoming or memory:
        result["business_memory_v4"] = memory
    return result


def patch_business_project(
    db: Session,
    user_id: int,
    patch: Optional[Dict[str, Any]] = None,
) -> CoachProfile:
    """
    Helper dédié à Coach Alex FormAction.
    Permet aux routes Coach de mémoriser un projet sans écraser le reste du profil.
    """
    cp = _locked_profile(db, user_id)
    current = _write_state(cp)

    existing = current.get("alex_business_project")
    if not isinstance(existing, dict):
        existing = {}

    next_project = normalize_business_project(_preserve_project_memory(existing, patch or {}, allow_mission_append=True))
    # Preserve a stable revision for future decision requests.
    previous_memory = existing.get("business_memory_v4")
    previous_revision = previous_memory.get("revision", 0) if isinstance(previous_memory, dict) else 0
    if not isinstance(previous_revision, int) or isinstance(previous_revision, bool) or previous_revision < 0:
        previous_revision = 0
    next_project["business_memory_v4"]["revision"] = previous_revision + 1

    current["alex_business_project"] = next_project

    cp.profile_json = json.dumps(current, ensure_ascii=False, allow_nan=False)
    cp.updated_at = datetime.utcnow()

    db.add(cp)
    db.commit()
    db.refresh(cp)
    return cp



def get_or_create(db: Session, user_id: int) -> CoachProfile:
    cp = db.query(CoachProfile).filter(CoachProfile.user_id == int(user_id)).first()
    if cp:
        return cp

    db.execute(insert(CoachProfile).values(user_id=int(user_id), profile_json="{}",
               updated_at=datetime.utcnow(), created_at=datetime.utcnow())
               .on_conflict_do_nothing(index_elements=["user_id"]))
    db.commit()
    return db.query(CoachProfile).filter(CoachProfile.user_id == int(user_id)).populate_existing().one()


def read_profile(db: Session, user_id: int) -> Dict[str, Any]:
    cp = get_or_create(db, user_id)
    return _safe_json_loads(cp.profile_json)


def write_profile_replace(
    db: Session,
    user_id: int,
    profile: Dict[str, Any],
    intent: Optional[str] = None,
    level: Optional[str] = None,
    time_per_day: Optional[int] = None,
) -> CoachProfile:
    cp = _locked_profile(db, user_id)
    current = _write_state(cp)
    next_profile = dict(profile or {})
    for key in ("alex_dynamic_mission_v1", "alex_conversation_v1"):
        next_profile.pop(key, None)
        if key in current:
            next_profile[key] = current[key]
    if "alex_business_project" in current or "alex_business_project" in next_profile:
        next_profile["alex_business_project"] = _preserve_project_memory(
            current.get("alex_business_project"), next_profile.get("alex_business_project"))
    
    cp.profile_json = json.dumps(next_profile, ensure_ascii=False, allow_nan=False)

    if intent is not None:
        cp.intent = intent
    if level is not None:
        cp.level = level
    if time_per_day is not None:
        try:
            cp.time_per_day = int(time_per_day)
        except Exception:
            cp.time_per_day = None

    cp.updated_at = datetime.utcnow()
    db.add(cp)
    db.commit()
    db.refresh(cp)
    return cp


def write_profile_patch(
    db: Session,
    user_id: int,
    patch: Optional[Dict[str, Any]] = None,
    intent: Optional[str] = None,
    level: Optional[str] = None,
    time_per_day: Optional[int] = None,
) -> CoachProfile:
    cp = _locked_profile(db, user_id)
    current = _write_state(cp)
    if isinstance(patch, dict):
        changes = {k: v for k, v in patch.items()
                   if k not in ("alex_dynamic_mission_v1", "alex_conversation_v1")}
        if "alex_business_project" in changes:
            changes["alex_business_project"] = _preserve_project_memory(
                current.get("alex_business_project"), changes["alex_business_project"])
        current = _deep_merge(current, changes)

    cp.profile_json = json.dumps(current)

    if intent is not None:
        cp.intent = intent
    if level is not None:
        cp.level = level
    if time_per_day is not None:
        try:
            cp.time_per_day = int(time_per_day)
        except Exception:
            cp.time_per_day = None

    cp.updated_at = datetime.utcnow()
    db.add(cp)
    db.commit()
    db.refresh(cp)
    return cp
