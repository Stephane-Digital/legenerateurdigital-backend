from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from database import get_db
from services.ai_generation_access import require_generation_access
from models.lead_engine_memory_model import LeadEngineMemory
from routes.auth import get_current_user
from schemas.lead_engine_memory import LeadGenerateRequest, LeadMemoryCreate
from services.ai.lead_engine_ai import generate_lead_content
from services.ai_quota_service import get_or_create_quota, update_quota

router = APIRouter(prefix="/lead-engine/ai", tags=["Lead Engine AI"])


DEFAULT_LANDING_OUTPUT_CHARS = 8200
MAX_LANDING_OUTPUT_CHARS = 12000


def _user_id(user: Any) -> int:
    if isinstance(user, dict):
        return int(user.get("id"))
    return int(getattr(user, "id"))


def _serialize_memory(row: LeadEngineMemory) -> dict:
    return {
        "id": int(row.id),
        "user_id": int(row.user_id),
        "memory_type": str(row.memory_type),
        "goal": row.goal,
        "content": row.content,
        "emotional_profile": row.emotional_profile,
        "business_context": row.business_context,
        "metadata_json": row.metadata_json,
        "created_at": str(row.created_at) if row.created_at else None,
    }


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


def _quota_snapshot(q: Any) -> Dict[str, int | str]:
    used = _to_int(getattr(q, "tokens_used", None), 0)
    if used == 0 and getattr(q, "used_tokens", None) is not None:
        used = _to_int(getattr(q, "used_tokens", None), 0)

    limit = _to_int(getattr(q, "credits", None), 0)
    if limit == 0 and getattr(q, "tokens_limit", None) is not None:
        limit = _to_int(getattr(q, "tokens_limit", None), 0)
    if limit == 0 and getattr(q, "limit_tokens", None) is not None:
        limit = _to_int(getattr(q, "limit_tokens", None), 0)

    remaining = _to_int(getattr(q, "remaining", None), max(limit - used, 0))
    if remaining <= 0 and limit > 0:
        remaining = max(limit - used, 0)

    return {
        "feature": "global",
        "plan": getattr(q, "plan", None) or "essentiel",
        "tokens_used": used,
        "tokens_limit": limit,
        "remaining": remaining,
    }


def _estimate_tokens(*parts: str) -> int:
    text = " ".join([str(p or "") for p in parts])
    return max(1, int(len(text) / 4))


def _safe_max_length(value: Any, goal: Any = None, page_type: Any = None) -> int:
    """
    Correctif PROD V10.6 : l'ancien clamp 400–3000 était la cause principale
    des sorties OpenAI trop courtes à 1 ou 2 blocs. Pour landing_complete,
    on impose une vraie fenêtre de sortie backend.
    """
    n = _to_int(value, 0)
    raw_goal = str(goal or "").strip().lower()
    raw_page_type = str(page_type or "").strip().lower()

    is_landing = raw_goal == "landing_complete" or raw_page_type in {"lead_magnet", "landing", "landing_complete"}

    if is_landing:
        if n < 6500:
            return DEFAULT_LANDING_OUTPUT_CHARS
        return max(6500, min(n, MAX_LANDING_OUTPUT_CHARS))

    if n <= 0:
        n = 1800
    return max(400, min(n, 5000))


@router.post("/save-memory")
def save_memory(
    payload: LeadMemoryCreate,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    memory = LeadEngineMemory(
        user_id=_user_id(current_user),
        memory_type=(payload.memory_type or "brief").strip()[:80],
        goal=(payload.goal or None),
        content=payload.content.strip(),
        emotional_profile=payload.emotional_profile,
        business_context=payload.business_context,
        metadata_json=payload.metadata_json,
    )

    db.add(memory)
    db.commit()
    db.refresh(memory)

    return {"status": "saved", "item": _serialize_memory(memory)}


@router.get("/memory")
def get_memory(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
    limit: int = 50,
):
    safe_limit = max(1, min(int(limit or 50), 200))
    rows = (
        db.query(LeadEngineMemory)
        .filter(LeadEngineMemory.user_id == _user_id(current_user))
        .order_by(LeadEngineMemory.created_at.desc(), LeadEngineMemory.id.desc())
        .limit(safe_limit)
        .all()
    )
    return [_serialize_memory(row) for row in rows]


@router.post("/generate")
def generate(
    payload: LeadGenerateRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    user_id = _user_id(current_user)
    require_generation_access(db, user_id)
    mode = "creation"
    reference = None
    instruction = None
    if payload.strategic_mission_id:
        from models.coach_profile_model import CoachProfile
        from services.alex_conversation_service import _parse_json
        from routes.coach_ia import _load_accepted_lead_reference
        cp = db.query(CoachProfile).filter(CoachProfile.user_id == user_id).populate_existing().one_or_none()
        profile = _parse_json(cp.profile_json) if cp is not None else {}
        mission = profile.get("alex_dynamic_mission_v1") or {}
        form = (profile.get("coach_v2") or {}).get("context") or {}
        project = profile.get("alex_business_project") or {}
        scope = form.get("startedAtISO")
        if (not scope or not project.get("offerDescription") or project.get("offerDescription") != form.get("offerDescription")
                or mission.get("id") != payload.strategic_mission_id or mission.get("project_scope") != scope
                or mission.get("status") != "active" or mission.get("module") != "lead_engine"):
            raise HTTPException(status_code=409, detail="Mission stratégique inactive")
        mode = mission.get("work_mode")
        reference_key = mission.get("reference_key") or ""
        if mode not in {"creation", "continuation", "revision"}:
            # Legacy missions: resolve only explicit continuation with a unique
            # verified accepted artifact. Never mutate the signed mission.
            import unicodedata
            criteria = mission.get("validationCriteria") or []
            wording = " ".join(str(c) for c in criteria)
            wording = unicodedata.normalize("NFKD", wording.lower())
            wording = "".join(c for c in wording if not unicodedata.combining(c))
            if "suite" not in wording or not any(
                    marker in wording for marker in ("texte deja accepte", "livrable deja accepte", "texte accepte")):
                raise HTTPException(status_code=409, detail="Mission historique ambiguë : mode à confirmer. Aucun débit.")
            records = (project.get("business_memory_v4") or {}).get("deliverables") or {}
            candidates = []
            for key in records:
                try:
                    candidate = _load_accepted_lead_reference(db, user_id, payload.strategic_mission_id, key)
                except HTTPException as exc:
                    if exc.status_code != 404:
                        raise
                    continue
                candidates.append(candidate)
            if len(candidates) != 1:
                raise HTTPException(status_code=409, detail="Référence historique absente ou ambiguë. Aucun débit.")
            mode = "continuation"
            reference_key = candidates[0]["reference_key"]
            logging.getLogger("uvicorn.error").info("LGD_LEGACY_MISSION resolved_mode=continuation verified_references=1")
        if mode != "creation":
            reference = _load_accepted_lead_reference(db, user_id, payload.strategic_mission_id, reference_key)
            instruction = "\n".join(str(mission.get(k) or "") for k in ("title", "objective", "brief", "expectedResult"))

    quota = get_or_create_quota(db, user_id, feature="global")
    snap = _quota_snapshot(quota)
    if _to_int(snap["tokens_limit"], 0) > 0 and _to_int(snap["remaining"], 0) <= 0:
        raise HTTPException(
            status_code=402,
            detail={
                "message": "Quota IA atteint pour le moment.",
                "quota": snap,
            },
        )

    max_length = _safe_max_length(payload.max_length, payload.goal, payload.page_type)

    # Estimation réaliste : on tient compte du brief + de la sortie demandée.
    # Ce n'est pas la facture OpenAI réelle, mais cela évite de sous-décrémenter fortement le quota LGD.
    estimated_tokens = max(
        420,
        min(
            _estimate_tokens(
                payload.goal,
                payload.brief,
                payload.emotional_style or "",
                payload.business_context or "",
                payload.objective or "",
                payload.angle or "",
                payload.audience or "",
                payload.tone or "",
                payload.page_type or "",
            )
            + int(max_length / 3.2)
            + 260,
            4200,
        ),
    )

    memories = (
        db.query(LeadEngineMemory)
        .filter(LeadEngineMemory.user_id == user_id)
        .order_by(LeadEngineMemory.created_at.desc(), LeadEngineMemory.id.desc())
        .limit(1)
        .all()
    )
    serialized_memories = [] if payload.goal == "rewrite_landing" else [_serialize_memory(row) for row in memories]

    usage_log: list[int] = []
    try:
        content = generate_lead_content(
            goal=payload.goal,
            brief=payload.brief,
            emotional_style=payload.emotional_style,
            business_context=payload.business_context,
            memories=serialized_memories,
            objective=payload.objective,
            angle=payload.angle,
            audience=payload.audience,
            tone=payload.tone,
            max_length=max_length,
            cta_url=payload.cta_url,
            page_type=payload.page_type,
            usage_log=usage_log,
            strategic_mode=mode,
            accepted_reference=reference["content"] if reference else None,
            strategic_instruction=instruction,
        )
    except Exception as exc:
        logging.getLogger("uvicorn.error").warning("LGD_LEAD_ACCOUNTING outcome=failed provider_tokens=%s user_tokens=0 attempts=%s", sum(usage_log), len(usage_log))
        # 502 = OpenAI / génération distante invalide, pas une erreur frontend.
        raise HTTPException(status_code=502, detail=f"LEAD_ENGINE_AI_ERROR: {exc}") from exc

    if payload.strategic_mission_id:
        current = db.query(CoachProfile).filter(CoachProfile.user_id == user_id).populate_existing().one_or_none()
        latest = _parse_json(current.profile_json) if current is not None else {}
        latest_form = (latest.get("coach_v2") or {}).get("context") or {}
        if latest.get("alex_dynamic_mission_v1") != mission or latest_form.get("startedAtISO") != scope:
            raise HTTPException(status_code=409, detail="Mission modifiée pendant la génération. Aucun débit.")
        if reference:
            fresh = _load_accepted_lead_reference(db, user_id, payload.strategic_mission_id, reference["reference_key"])
            if fresh["content_digest"] != reference["content_digest"]:
                raise HTTPException(status_code=409, detail="Référence modifiée. Aucun débit.")
            if mode == "continuation":
                content = reference["content"] + "\n\n" + content
                if len(content) > 16000:
                    raise HTTPException(status_code=422, detail="Livrable fusionné trop long. Aucun débit.")

    # Only the initial measured response is chargeable; internal retries are LGD costs.
    # Missing usage must not silently become an estimated user debit.
    if not usage_log or usage_log[0] <= 0:
        logging.getLogger("uvicorn.error").warning("LGD_LEAD_ACCOUNTING outcome=missing_usage provider_tokens=%s user_tokens=0", sum(usage_log))
        raise HTTPException(status_code=502, detail="Consommation IA non mesurable. Aucun débit.")
    charged_tokens = usage_log[0]
    updated_quota = update_quota(db, user_id, charged_tokens, feature="global")
    if updated_quota is None:
        raise HTTPException(
            status_code=402,
            detail={
                "message": "Quota IA atteint pour le moment.",
                "quota": _quota_snapshot(get_or_create_quota(db, user_id, feature="global")),
            },
        )

    logging.getLogger("uvicorn.error").info("LGD_LEAD_ACCOUNTING outcome=success provider_tokens=%s user_tokens=%s internal_tokens=%s attempts=%s estimate=%s usage_complete=%s", sum(usage_log), charged_tokens, sum(usage_log[1:]), len(usage_log), estimated_tokens, all(n > 0 for n in usage_log))
    memory = LeadEngineMemory(
        user_id=user_id,
        memory_type="generation",
        goal=payload.goal,
        content=content,
        emotional_profile=payload.emotional_style,
        business_context=" | ".join(
            part
            for part in [
                payload.business_context,
                f"objective={payload.objective}" if payload.objective else "",
                f"angle={payload.angle}" if payload.angle else "",
                f"audience={payload.audience}" if payload.audience else "",
                f"tone={payload.tone}" if payload.tone else "",
                f"page_type={payload.page_type}" if payload.page_type else "",
                f"max_length={max_length}" if max_length else "",
            ]
            if str(part or "").strip()
        ),
    )
    db.add(memory)
    db.commit()

    return {
        "content": content,
        "strategic_mode": mode,
        "reference_key": reference["reference_key"] if reference else None,
        "memory_items_used": len(serialized_memories),
        "tokens_consumed": charged_tokens,
        "quota": _quota_snapshot(updated_quota),
    }

