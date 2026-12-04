from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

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


def patch_business_project(
    db: Session,
    user_id: int,
    patch: Optional[Dict[str, Any]] = None,
) -> CoachProfile:
    """
    Helper dédié à Coach Alex FormAction.
    Permet aux routes Coach de mémoriser un projet sans écraser le reste du profil.
    """
    cp = get_or_create(db, user_id)
    current = _safe_json_loads(cp.profile_json)

    existing = current.get("alex_business_project")
    if not isinstance(existing, dict):
        existing = {}

    next_project = normalize_business_project(_deep_merge(existing, patch or {}))
    # Preserve a stable revision for future decision requests.
    previous_memory = existing.get("business_memory_v4")
    previous_revision = previous_memory.get("revision", 0) if isinstance(previous_memory, dict) else 0
    if not isinstance(previous_revision, int) or isinstance(previous_revision, bool) or previous_revision < 0:
        previous_revision = 0
    next_project["business_memory_v4"]["revision"] = previous_revision + 1

    current["alex_business_project"] = next_project

    cp.profile_json = _safe_json_dumps(current)
    cp.updated_at = datetime.utcnow()

    db.add(cp)
    db.commit()
    db.refresh(cp)
    return cp



def get_or_create(db: Session, user_id: int) -> CoachProfile:
    cp = db.query(CoachProfile).filter(CoachProfile.user_id == int(user_id)).first()
    if cp:
        return cp

    cp = CoachProfile(user_id=int(user_id), profile_json="{}", updated_at=datetime.utcnow(), created_at=datetime.utcnow())
    db.add(cp)
    db.commit()
    db.refresh(cp)
    return cp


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
    cp = get_or_create(db, user_id)
    # S3.B : un PUT de profil Business ne doit jamais effacer l'historique
    # conversationnel, géré uniquement par les routes /coach/conversation.
    current = _safe_json_loads(cp.profile_json)
    next_profile = dict(profile or {})
    # Dynamic mission activation is server-owned, never accepted from legacy snapshots.
    next_profile.pop("alex_dynamic_mission_v1", None)
    if "alex_dynamic_mission_v1" in current:
        next_profile["alex_dynamic_mission_v1"] = current["alex_dynamic_mission_v1"]
    if "alex_conversation_v1" in current:
        next_profile["alex_conversation_v1"] = current["alex_conversation_v1"]
    # A legacy full-profile write must not erase the V4 memory.
    old_project = current.get("alex_business_project")
    new_project = next_profile.get("alex_business_project")
    if isinstance(old_project, dict) and isinstance(old_project.get("business_memory_v4"), dict):
        if not isinstance(new_project, dict):
            next_profile["alex_business_project"] = old_project
        elif "business_memory_v4" not in new_project:
            next_profile["alex_business_project"] = _deep_merge(old_project, new_project)

    cp.profile_json = _safe_json_dumps(next_profile)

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
    cp = get_or_create(db, user_id)

    current = _safe_json_loads(cp.profile_json)
    if patch and isinstance(patch, dict):
        # deep merge LGD — protège les sous-objets persistants comme alex_business_project.
        current = _deep_merge(current, {k: v for k, v in patch.items() if k != "alex_dynamic_mission_v1"})

    cp.profile_json = _safe_json_dumps(current)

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
