from __future__ import annotations

from typing import Any, Dict, Optional
import logging
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from database import get_db
from services.ai_generation_access import require_generation_access
from routes.auth import get_current_user
from services.ai.coach_ai import generate_coach_reply, generate_live_strategist, coach_output_limit
from services.ai.alex_project_intelligence import detect_explicit_project, explicit_project_switch
from services.ai.alex_lgd_commercial import commercial_question, commercial_reply
from services.ai_quota_service import get_or_create_quota, update_quota, reserve_coach_quota, settle_coach_quota
from services.alex_conversation_service import (
    MAX_USER_CHARS, append_exchange, clear_conversation, list_conversation, recent_history, progress_context,
)
try:
    from services.coach_profile_service import read_profile, write_profile_patch
except Exception:  # pragma: no cover - fallback sécurité imports prod
    read_profile = None  # type: ignore
    write_profile_patch = None  # type: ignore


router = APIRouter(prefix="/coach", tags=["Coach IA"])
logger = logging.getLogger(__name__)


class ChatIn(BaseModel):
    message: str = Field(..., min_length=1, max_length=8000)
    conversation_mode: bool = False  # S3.B : opt-in, les appels historiques restent inchangés.
    strategic_mission_id: Optional[str] = Field(default=None, max_length=200)


class LiveStrategistIn(BaseModel):
    context: Dict[str, Any] = Field(default_factory=dict)
    today: Optional[Dict[str, Any]] = None
    currentMission: Optional[Dict[str, Any]] = None
    generatedAtISO: Optional[str] = None
    regenerationId: Optional[str] = None
    regenerationInstruction: Optional[str] = None


def _current_user_field(user: Any, field: str) -> Any:
    """Compatible avec l'utilisateur SQLAlchemy, Pydantic ou dictionnaire LGD."""
    if isinstance(user, dict):
        if field in user:
            return user.get(field)
        nested = user.get("user")
        if isinstance(nested, dict):
            return nested.get(field)
        return getattr(nested, field, None)
    return getattr(user, field, None)


def _current_user_id(user: Any) -> int:
    value = _current_user_field(user, "id")
    if value is None:
        value = _current_user_field(user, "user_id")
    if value is None:
        value = _current_user_field(user, "sub")
    try:
        uid = int(value)
    except (ValueError, TypeError):
        raise HTTPException(status_code=401, detail="Utilisateur non authentifié")
    if uid <= 0:
        raise HTTPException(status_code=401, detail="Utilisateur non authentifié")
    return uid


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


def _quota_snapshot(q: Any) -> Dict[str, int]:
    # Align with services.ai_quota_service model compatibility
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

    return {"used": used, "limit": limit, "remaining": remaining}


def _estimate_tokens(text: str) -> int:
    # conservative estimate ~4 chars/token
    return max(1, int(len(text or "") / 4))


def _clean_text(value: Any) -> str:
    return str(value or "").strip()


def _detect_project_type(message: str) -> Dict[str, str]:
    """
    Détection légère côté route pour enrichir le contexte envoyé au cerveau Alex.
    La décision profonde reste dans services/ai/coach_ai.py.
    """
    msg = _clean_text(message).lower()
    # Un choix explicite d'objectif libre interdit le reclassement par mots-clés.
    if "objectif_personnalise" in msg:
        return {}

    affiliate_keywords = (
        "affiliation",
        "affilié",
        "affilie",
        "commission",
        "code liberté",
        "code liberte",
        "vendre une formation existante",
        "promouvoir une formation",
        "recommander une formation",
    )

    product_keywords = (
        "produit digital",
        "ebook",
        "e-book",
        "formation digitale",
        "créer un produit",
        "creer un produit",
        "niche rentable",
        "produit rentable",
        "quoi vendre",
    )

    if any(k in msg for k in affiliate_keywords):
        return {
            "business_mode": "affiliate",
            "project_status": "INTENT_DETECTED",
            "project_label": "Parcours Affiliation",
        }

    if any(k in msg for k in product_keywords):
        return {
            "business_mode": "digital_product",
            "project_status": "INTENT_DETECTED",
            "project_label": "Parcours Création de produit digital",
        }

    return {}


def _read_user_profile_context(db: Session, user_id: int) -> Dict[str, Any]:
    if read_profile is None:
        return {}

    try:
        profile = read_profile(db, user_id) or {}
        return profile if isinstance(profile, dict) else {}
    except Exception:
        return {}


def _write_project_intent_if_needed(db: Session, user_id: int, intent_patch: Dict[str, str]) -> None:
    if not intent_patch or write_profile_patch is None:
        return

    try:
        write_profile_patch(
            db,
            user_id,
            patch={
                "alex_business_project": {
                    **intent_patch,
                    "source": intent_patch.get("source") or "coach_chat",
                }
            },
        )
    except Exception:
        # Ne jamais casser le chat Coach si la mémoire projet échoue.
        pass



@router.get("/conversation")
def get_my_conversation(
    current_user=Depends(get_current_user), db: Session = Depends(get_db),
):
    """Historique privé, lié uniquement à l'utilisateur authentifié."""
    user_id = _current_user_id(current_user)
    return {"messages": list_conversation(db, user_id), "limit": 20}


@router.get("/conversation/archive")
def get_my_conversation_archive(
    before: Optional[int] = Query(None, ge=1),
    limit: int = Query(20, ge=1, le=50),
    q: str = Query("", max_length=200),
    current_user=Depends(get_current_user), db: Session = Depends(get_db),
):
    """Private, paginated archive; literal text search without AI calls."""
    from services.alex_conversation_service import AlexConversationArchive, _archive_messages
    from models.coach_profile_model import CoachProfile
    from services.coach_profile_service import get_or_create
    user_id = _current_user_id(current_user)
    get_or_create(db, user_id)
    db.query(CoachProfile).filter(CoachProfile.user_id == user_id).populate_existing().with_for_update().one()
    _archive_messages(db, user_id, list_conversation(db, user_id))
    db.commit()
    query = db.query(AlexConversationArchive).filter(AlexConversationArchive.user_id == user_id)
    if before is not None:
        query = query.filter(AlexConversationArchive.id < before)
    if q.strip():
        from sqlalchemy import func
        import unicodedata
        # PostgreSQL translate avoids requiring the optional unaccent extension.
        accents = "àâäáãåçéèêëíìîïñóòôöõúùûüýÿ"
        plain =   "aaaaaaceeeeiiiinooooouuuuyy"
        normalized = "".join(ch for ch in unicodedata.normalize("NFD", q.strip().lower())
                             if not unicodedata.combining(ch))
        normalized = normalized.translate(str.maketrans(accents, plain))
        normalized = "".join(normalized.split())
        content = func.translate(func.lower(AlexConversationArchive.content), accents, plain)
        content = func.regexp_replace(content, r"[[:space:]\u00a0\u202f]+", "", "g")
        if normalized:
            query = query.filter(content.contains(normalized, autoescape=True))
    rows = query.order_by(AlexConversationArchive.id.desc()).limit(limit + 1).all()
    page = rows[:limit]
    return {"messages": [{"id": row.message_id, "role": row.role, "content": row.content,
                          "created_at": row.created_at} for row in page],
            "next_cursor": page[-1].id if len(rows) > limit else None}


@router.delete("/conversation")
def delete_my_conversation(
    current_user=Depends(get_current_user), db: Session = Depends(get_db),
):
    """Supprime l'historique de discussion, sans toucher au profil Business."""
    user_id = _current_user_id(current_user)
    clear_conversation(db, user_id)
    return {"messages": [], "deleted": True}



def _active_mission_completed(snapshot: dict) -> bool:
    today = snapshot.get("today")
    if not isinstance(today, dict) or snapshot.get("stage") in ("WELCOME", "ONBOARDING", "PLAN_OVERVIEW", "MISSION_TODAY", "COMMIT_REQUIRED", "EXECUTION", "FEEDBACK"):
        return False
    logs = snapshot.get("logs")
    if not today.get("completedAtISO") or not isinstance(logs, list):
        return False
    matching = [log for log in logs if isinstance(log, dict)
                and log.get("weekIndex") == today.get("weekIndex")
                and log.get("dayIndex") == today.get("dayIndex")]
    return bool(matching and matching[-1].get("done") is True)


def _declared_mission_kpi(db: Session, uid: int, message: str, snapshot: Any) -> Optional[str]:
    """Explicit, mission-scoped external KPI declaration; no AI or automatic completion."""
    import re
    import unicodedata
    from datetime import datetime, timezone
    msg = "".join(c for c in unicodedata.normalize("NFKD", message.lower().replace("’", "'")) if not unicodedata.combining(c)).strip().rstrip(".! ")
    declaration = re.fullmatch(r"(?:j'ai obtenu\s+)?(\d{1,6}) conversations? qualifiees?", msg)
    confirm = msg == "je confirme"
    if not declaration and not confirm:
        return None
    if not isinstance(snapshot, dict):
        return "Aucune mission active disponible pour enregistrer ce résultat."
    today = snapshot.get("today") or {}
    form = snapshot.get("context") or {}
    roadmap = snapshot.get("roadmap") or {}
    mission = today.get("mission") or {}
    started = form.get("startedAtISO") or roadmap.get("createdAtISO")
    if not started or today.get("weekIndex") is None or today.get("dayIndex") is None:
        return "Impossible d'identifier la mission active."
    mid = f"alex-v2:{started}:{today['weekIndex']}:{today['dayIndex']}"
    if str(mission.get("kpiLabel") or "").strip().lower() != "conversations qualifiées":
        return "Ce résultat ne correspond pas au KPI de ta mission actuelle."
    if _active_mission_completed(snapshot):
        return "Cette mission est déjà terminée. Aucun résultat n'a été modifié."
    if write_profile_patch is None:
        return "Enregistrement indisponible. Aucun résultat modifié."
    profile = _read_user_profile_context(db, uid)
    pending = profile.get("alex_pending_kpi") or {}
    if declaration:
        value = int(declaration.group(1))
        write_profile_patch(db, uid, patch={"alex_pending_kpi": {"mission_id": mid, "value": value, "status": "pending"}})
        return f"Pour **{mission.get('title')}**, tu déclares **{value} conversations qualifiées**. Réponds « Je confirme » pour enregistrer ce résultat déclaré."
    if pending.get("mission_id") != mid or pending.get("status") != "pending":
        return "Aucun résultat en attente de confirmation pour cette mission."
    value = pending.get("value")
    if type(value) is not int or value < 0:
        return "Résultat invalide. Aucun enregistrement effectué."
    write_profile_patch(db, uid, patch={"alex_pending_kpi": {"status": "confirmed"}, "alex_declared_kpis": {mid: {"value": value, "label": mission["kpiLabel"], "source": "user_declared", "confirmed_at": datetime.now(timezone.utc).isoformat()}}})
    return f"**Résultat enregistré : {value} conversations qualifiées** pour « {mission.get('title')} ». Ce résultat est déclaré par toi. La mission reste à valider dans ton parcours."


def _local_consultation(message: str, context: dict, quota: Any) -> Optional[str]:
    """Strict read-only questions; ambiguous or creative requests stay with AI."""
    import re
    import unicodedata
    msg = unicodedata.normalize("NFKD", message.lower().replace("’", "'"))
    msg = "".join(c for c in msg if not unicodedata.combining(c))
    msg = re.sub(r"^\s*alex\s*,\s*", "", msg).strip().rstrip(" ?.!").strip()
    patterns = {
        "mission": r"(?:quelle est ma mission actuelle|quelle est ma mission du jour|est-ce que tu as acces a la derniere mission dans coach alex)",
        "library": r"quelles creations ai-je enregistrees (?:dans la bibliotheque )?pour ma mission actuelle",
        "planner": r"ai-je (?:programme|planifie) une publication pour ma mission actuelle",
        "published": r"est-ce que ma publication a ete effectuee",
        "done": r"(?:est-ce que ma mission est terminee|dis ce qui est valide en mission et ce qu\x27il me reste a faire si ce n\x27est pas valide)",
        "quota": r"combien de tokens me reste-t-il",
    }
    kind = next((k for k, p in patterns.items() if re.fullmatch(p, msg)), None)
    if kind is None:
        return None
    if kind == "quota":
        return f"Il te reste **{_quota_snapshot(quota)['remaining']:,} tokens**.".replace(",", " ")
    snapshot = context.get("coach_v2")
    today = snapshot.get("today") if isinstance(snapshot, dict) else None
    mission = today.get("mission") if isinstance(today, dict) else None
    if not isinstance(mission, dict) or not mission.get("title"):
        return "Je ne retrouve pas de mission courante dans les données enregistrées du parcours."
    title = str(mission["title"])
    intro = f"Ta mission enregistrée : **{title}** (semaine {today.get('weekIndex', '?')}, jour {today.get('dayIndex', '?')})."
    if kind == "mission":
        return intro + "\n\nObjectif : " + str(mission.get("objective") or "Non renseigné") + "\n\nKPI : " + str(mission.get("kpiLabel") or "Non renseigné")
    if kind == "done":
        if _active_mission_completed(snapshot):
            return intro + "\n\nElle est marquée comme terminée dans le parcours. Ce statut ne prouve pas à lui seul que le KPI a été atteint."
        return intro + "\n\nElle n'est pas marquée comme terminée dans le parcours. KPI attendu : " + str(mission.get("kpiLabel") or "Non renseigné") + "."
    key = "alex_library_evidence" if kind == "library" else "alex_planner_evidence"
    evidence = context.get(key)
    if not isinstance(evidence, dict):
        return intro + "\n\nLes données de cette source ne sont pas disponibles pour cette mission."
    rows = evidence.get("archives" if kind == "library" else "posts", [])
    if kind == "published":
        rows = [row for row in rows if row.get("statut") == "published"]
    if not rows:
        return intro + "\n\n" + {"library": "Aucune création associée retrouvée dans la Bibliothèque.", "planner": "Aucune publication associée retrouvée dans le Planner.", "published": "Aucune confirmation de publication associée retrouvée dans le Planner."}[kind]
    if kind == "library":
        return intro + "\n\n" + "\n".join(f"- {row.get('title')} — {row.get('created_at')}" for row in rows) + "\n\nArchivage confirmé, pas publication."
    return intro + "\n\n" + "\n".join(f"- {row.get('title') or 'Publication'} — {row.get('reseau')} — {row.get('date_programmee')} — statut : {row.get('statut')}" for row in rows) + "\n\nLe statut publié correspond à une confirmation enregistrée dans LGD, pas à une vérification directe du réseau."
 

@router.get("/mission-verification")
def mission_verification(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    """Read-only preflight; no AI, quota debit or progression mutation."""
    import re
    import unicodedata
    from sqlalchemy import text
    uid = _current_user_id(current_user)
    snapshot = _read_user_profile_context(db, uid).get("coach_v2")
    today = snapshot.get("today") if isinstance(snapshot, dict) else None
    form = snapshot.get("context") if isinstance(snapshot, dict) else None
    roadmap = snapshot.get("roadmap") if isinstance(snapshot, dict) else None
    if not isinstance(today, dict) or not isinstance(form, dict):
        return {"status": "unavailable", "ready": False, "tokens_consumed": 0}
    mission = today.get("mission")
    started = form.get("startedAtISO") or (roadmap.get("createdAtISO") if isinstance(roadmap, dict) else None)
    week, day = today.get("weekIndex"), today.get("dayIndex")
    if not isinstance(mission, dict) or not started or week is None or day is None:
        return {"status": "unavailable", "ready": False, "tokens_consumed": 0}
    mid = f"alex-v2:{started}:{week}:{day}"
    title = str(mission.get("title") or "")
    normalized = "".join(c for c in unicodedata.normalize("NFD", title.lower()) if not unicodedata.combining(c))
    publication = mission.get("type") == "content" and mission.get("format") in ("post", "story", "carrousel") and not re.match(r"^(bio\b|bilan\b|audit\b|analyse\b)", normalized) and form.get("businessGoal") != "objectif_personnalise"
    result = {"mission_id": mid, "title": title, "week": week, "day": day,
              "kpi": mission.get("kpiLabel"), "tokens_consumed": 0,
              "ready": False, "completed": _active_mission_completed(snapshot)}
    if not publication:
        return {**result, "status": "manual_review", "checks": []}
    try:
        with db.begin_nested():
            archives = db.execute(text("""
                SELECT id FROM library_items WHERE user_id = :uid
                AND CAST(content_json AS jsonb) -> 'payload' ->> 'alex_mission_id' = :mid
                LIMIT 1
            """), {"uid": uid, "mid": mid}).first()
            posts = db.execute(text("""
                SELECT statut, date_programmee FROM social_posts WHERE user_id = :uid
                AND CAST(contenu AS jsonb) ->> 'alex_mission_id' = :mid
            """), {"uid": uid, "mid": mid}).mappings().all()
        checks = [
            {"key": "archive", "ok": archives is not None},
            {"key": "scheduled", "ok": any(p["date_programmee"] is not None for p in posts)},
            {"key": "published", "ok": any(p["statut"] == "published" and p["date_programmee"] is not None for p in posts)},
        ]
        return {**result, "status": "evidence_review", "checks": checks,
                "publication_evidence_ready": all(c["ok"] for c in checks)}
    except Exception:
        logger.warning("Alex mission verification unavailable", exc_info=True)
        return {**result, "status": "unavailable", "checks": []}

@router.post("/chat")
def chat(
    payload: ChatIn,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    LGD — Coach V2 token debit (STABLE)
    - Source of truth bucket: feature="global"
    - Debit is performed via services.ai_quota_service.update_quota()
      so the header (/ai-quota) reflects real consumption.
    """
    user_id = _current_user_id(current_user)
    resume_deliverable = payload.message.startswith("FormAction 360° — ") and "\n\n--- Livrable enregistré ---\n" in payload.message
    conversation_limit = 8000 if resume_deliverable or payload.strategic_mission_id else MAX_USER_CHARS
    if payload.conversation_mode and len(payload.message.strip()) > conversation_limit:
        raise HTTPException(status_code=422, detail="Message de conversation trop long")

    # S3.B : seule la conversation libre réutilise l'historique serveur.
    # L'ancien parcours et les autres clients /coach/chat conservent le même contrat.
    history = recent_history(db, user_id) if payload.conversation_mode else []

    # LGD — Coach Alex FormAction V1
    # On enrichit le contexte avec le profil persistant + intention projet détectée.
    # Le cerveau métier reste dans services/ai/coach_ai.py.
    profile_context = _read_user_profile_context(db, user_id)
    # TER: the guided Coach project is authoritative, never a chat inference.
    existing_project = profile_context.get("alex_business_project")
    existing_project = existing_project if isinstance(existing_project, dict) else {}
    memory = profile_context.pop("alex_conversation_v1", None)
    snapshot = profile_context.get("coach_v2")
    form = snapshot.get("context") if isinstance(snapshot, dict) else None
    if payload.strategic_mission_id:
        mission = profile_context.get("alex_dynamic_mission_v1")
        if (not payload.conversation_mode or not isinstance(mission, dict) or not isinstance(form, dict)
                or mission.get("id") != payload.strategic_mission_id or mission.get("status") != "active"
                or mission.get("module") != "coach" or not form.get("startedAtISO")
                or mission.get("project_scope") != form.get("startedAtISO")):
            raise HTTPException(status_code=409, detail="Mission stratégique active non concordante")
    if payload.conversation_mode and isinstance(snapshot, dict) and isinstance(snapshot.get("today"), dict):
        # Normalize the read-only chat view, never mutate the stored progression.
        active = dict(snapshot["today"])
        if not _active_mission_completed(snapshot):
            active["completedAtISO"] = None
        snapshot = {**snapshot, "today": active}
        profile_context["coach_v2"] = snapshot
    project_intent = {} if payload.conversation_mode else _detect_project_type(payload.message)
    coach_context = {**profile_context, "alex_business_project": {**existing_project, **project_intent}}
    project_changed = False
    if payload.conversation_mode:
        official = dict(existing_project) if isinstance(form, dict) else {}
        if isinstance(form, dict):
            for key in ("offerDescription", "targetAudienceDescription", "businessModel", "customObjective", "businessGoal", "timePerDay"):
                if form.get(key) is not None:
                    official[key] = form[key]
        coach_context = {"alex_business_project": official, "coach_v2": snapshot if isinstance(form, dict) else None}
        previous = memory.get("active_project") if isinstance(memory, dict) else None
        # S6.B.3: memory revisions and resource updates are not new projects.
        # Keep the onboarding run in the conversation identity.
        official["_conversation_project_scope"] = form.get("startedAtISO") if isinstance(form, dict) else None
        identity_keys = ("_conversation_project_scope", "offerDescription", "businessModel", "customObjective")
        project_changed = not isinstance(previous, dict) or any(
            previous.get(key) != official.get(key) for key in identity_keys
        )
        if project_changed:
            history = []
    is_commercial = bool(payload.conversation_mode and commercial_question(payload.message.strip(), coach_context))
    progress = progress_context(db, user_id, exclude_recent=True) if payload.conversation_mode and not project_changed and not is_commercial else ""
    if progress:
        coach_context["alex_progress_evidence"] = progress
    if payload.conversation_mode and not is_commercial and isinstance(form, dict):
        from services.alex_conversation_service import consolidated_acquis
        official = coach_context["alex_business_project"]
        view = consolidated_acquis(official, form.get("startedAtISO"), memory)
        # Do not expose unscoped raw records from previous projects to the model.
        coach_context["alex_business_project"] = {k: v for k, v in official.items() if k != "business_memory_v4"}
        coach_context["alex_business_project"]["business_memory_v4"] = view
        # Keep the canonical project identity available to persistence below.


    # S4.9.C.2: preuves serveur, limitées au compte et à la mission active.
    if payload.conversation_mode and not is_commercial and isinstance(snapshot, dict):
        today = snapshot.get("today")
        roadmap = snapshot.get("roadmap")
        if isinstance(today, dict) and isinstance(form, dict):
            started = form.get("startedAtISO") or (roadmap.get("createdAtISO") if isinstance(roadmap, dict) else None)
            week, day = today.get("weekIndex"), today.get("dayIndex")
            if started and week is not None and day is not None:
                mission_id = f"alex-v2:{started}:{week}:{day}"
                try:
                    from sqlalchemy import text
                    with db.begin_nested():
                        rows = db.execute(text("""
                            SELECT id, title, created_at FROM library_items
                            WHERE user_id = :uid
                            AND CAST(content_json AS jsonb) -> 'payload' ->> 'alex_mission_id' = :mid
                            ORDER BY id DESC LIMIT 10
                        """), {"uid": user_id, "mid": mission_id}).mappings().all()
                    coach_context["alex_library_evidence"] = {
                        "mission_id": mission_id,
                        "archives": [{"id": row["id"], "title": str(row["title"])[:180], "created_at": str(row["created_at"])} for row in rows],
                    }
                except Exception:
                    logger.warning("Alex library evidence unavailable", exc_info=True)
                try:
                    from sqlalchemy import text
                    with db.begin_nested():
                        rows = db.execute(text("""
                            SELECT id, reseau, statut, date_programmee, published_at,
                                   CAST(contenu AS jsonb) ->> 'title' AS title
                            FROM social_posts
                            WHERE user_id = :uid
                            AND CAST(contenu AS jsonb) ->> 'alex_mission_id' = :mid
                            ORDER BY id DESC LIMIT 10
                        """), {"uid": user_id, "mid": mission_id}).mappings().all()
                    coach_context["alex_planner_evidence"] = {
                        "mission_id": mission_id,
                        "posts": [{key: str(row[key])[:180] if row[key] is not None else None
                                   for key in ("id", "reseau", "statut", "date_programmee", "published_at", "title")}
                                  for row in rows],
                    }
                except Exception:
                    logger.warning("Alex planner evidence unavailable", exc_info=True)


    # Ensure the canonical global bucket exists and reserve before OpenAI call.
    try:
        q = get_or_create_quota(db, user_id, feature="global")
    except Exception:
        logger.exception("Echec de lecture des quotas Coach Chat")
        raise
    local_reply = _local_consultation(payload.message, coach_context, q) if payload.conversation_mode and not is_commercial else None
    if payload.conversation_mode and not is_commercial and not project_changed and local_reply is None:
        local_reply = _declared_mission_kpi(db, user_id, payload.message, snapshot)
    # Explicit document use only; no automatic transfer of private files.
    document_context = []
    if (payload.conversation_mode and not is_commercial and local_reply is None
            and isinstance(form, dict)
            and payload.message.strip().lower().startswith("avec mes documents business :")):
        import os
        if os.getenv("LGD_COACH_DOCUMENT_CONTEXT", "").strip() == "1":
            try:
                from services.business_document_context import select_document_context
                document_context = select_document_context(
                    db, user_id, form.get("startedAtISO"),
                    payload.message.strip().split(":", 1)[1]
                )
            except Exception as exc:
                logger.warning("LGD_DOCUMENT_CONTEXT unavailable type=%s", type(exc).__name__)
            if document_context:
                coach_context["alex_document_context"] = document_context
            logging.getLogger("uvicorn.error").info(
                "LGD_DOCUMENT_CONTEXT selected=%s chars=%s",
                len(document_context),
                sum(len(d["filename"]) + len(d["excerpt"]) for d in document_context),
            )
    reservation = None
    if is_commercial or local_reply is not None:
        reserved_tokens = 0
        reserved_quota = q
    else:
        snap = _quota_snapshot(q)
        if snap["limit"] > 0 and snap["remaining"] <= 0:
            raise HTTPException(status_code=402, detail="Quota IA atteint")

        estimated_input = payload.message
        if payload.conversation_mode:
            estimated_input += "".join(turn["content"] for turn in history) + progress
        output_extra = max(0, coach_output_limit(payload.message, "conversation" if payload.conversation_mode else "action") - 900)
        reserved_tokens = max(1_200, min(_estimate_tokens(estimated_input) + 1_800, 5_000)) + output_extra
        try:
            reservation = reserve_coach_quota(db, user_id, reserved_tokens)
            reserved_quota = reservation["global"] if reservation is not None else None
        except Exception:
            db.rollback()
            logger.exception("Echec du debit des quotas Coach Chat")
            raise
        if reserved_quota is None:
            db.rollback()
            raise HTTPException(status_code=402, detail="Quota IA atteint")


    # Generate response (provider usage may be included)
    if local_reply is not None:
        result = {"reply": local_reply, "source": "lgd_local_consultation"}
    elif is_commercial:
        result = {"reply": commercial_reply(), "source": "lgd_commercial_reference"}
    else:
        result = generate_coach_reply(
            message=payload.message,
            mode="conversation" if payload.conversation_mode else "action",
            focus="libre" if payload.conversation_mode else "jour",
            context=coach_context,
            history=history if payload.conversation_mode else None,
            user_id=user_id,
            user_email=_current_user_field(current_user, "email"),
            user_name=_current_user_field(current_user, "name") or _current_user_field(current_user, "full_name"),
            plan=(getattr(q, "plan", None) or "essentiel"),
        )

    reply = ""
    tokens = 0

    if isinstance(result, dict):
        reply = (result.get("reply") or "").strip()
        usage = result.get("usage") or {}
        tokens = _to_int(usage.get("total_tokens"), 0)
    else:
        reply = str(result).strip()

    charged_tokens = 0
    if reservation is not None:
        source = result.get("source") if isinstance(result, dict) else None
        measured = (result.get("usage") or {}).get("total_tokens") if isinstance(result, dict) else None
        if source == "openai" and (type(measured) is not int or measured <= 0 or not reply):
            db.rollback()
            logging.getLogger("uvicorn.error").warning("LGD_COACH_ACCOUNTING outcome=missing_usage user_tokens=0")
            raise HTTPException(status_code=502, detail="Consommation IA non vérifiable. Aucun token débité.")
        charged_tokens = measured if source == "openai" else 0
        try:
            reserved_quota = settle_coach_quota(db, reservation, charged_tokens)
            db.commit()
        except ValueError:
            db.rollback()
            raise HTTPException(status_code=402, detail="Quota insuffisant pour la consommation réelle. Aucun token débité.")
        except Exception:
            db.rollback()
            logger.exception("Coach quota settlement failed")
            raise
        logging.getLogger("uvicorn.error").info(
            "LGD_COACH_ACCOUNTING source=%s reserved_tokens=%s provider_tokens=%s user_tokens=%s adjustment=%s",
            source, reserved_tokens, measured, charged_tokens, charged_tokens - reserved_tokens,
        )

    if project_intent and not is_commercial and not payload.conversation_mode:
        _write_project_intent_if_needed(db, user_id, project_intent)

    memory_saved = False
    saved_messages = None
    if payload.conversation_mode and reply and isinstance(result, dict) and result.get("source") in ("openai", "lgd_commercial_reference", "lgd_local_consultation"):
        try:
            saved_messages = append_exchange(db, user_id, payload.message, reply, project_changed=project_changed, commercial=is_commercial, active_project=coach_context["alex_business_project"] if not is_commercial else None, memory_candidates=result.get("memory_candidates") if result.get("source") == "openai" and not document_context else None)
            memory_saved = True
        except Exception:
            db.rollback()
            logger.exception("Échec de sauvegarde de l'historique Coach S3.B")

    return {
        "reply": reply,
        **({"conversation_saved": memory_saved, "conversation_messages": saved_messages} if payload.conversation_mode else {}),
        "tokens_consumed": charged_tokens,
        "quota": {
            "feature": "global",
            "plan": getattr(reserved_quota, "plan", None) or getattr(q, "plan", None) or "essentiel",
            "tokens_used": _quota_snapshot(reserved_quota)["used"],
            "tokens_limit": _quota_snapshot(reserved_quota)["limit"],
            "remaining": _quota_snapshot(reserved_quota)["remaining"],
        },
    }

@router.post("/live-strategist")
def live_strategist(
    payload: LiveStrategistIn,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    LGD — Alex Stratège IA Live Premium
    - Endpoint appelé par le front: /coach/live-strategist
    - Utilise le même bucket quota que le Coach IA: feature="global"
    - Réponse JSON strictement compatible avec live-strategist.ts
    """
    user_id = _current_user_id(current_user)

    q = get_or_create_quota(db, user_id, feature="global")
    snap = _quota_snapshot(q)
    if snap["limit"] > 0 and snap["remaining"] <= 0:
        raise HTTPException(status_code=402, detail="Quota IA atteint")

    # Réserve volontairement bornée: diagnostic premium + mission + actions.
    payload_text = payload.model_dump_json(exclude_none=True)
    reserved_tokens = max(1_800, min(_estimate_tokens(payload_text) + 2_400, 6_000))

    reserved_quota = update_quota(db, user_id, reserved_tokens, feature="global")
    if reserved_quota is None:
        raise HTTPException(status_code=402, detail="Quota IA atteint")

    result = generate_live_strategist(
        payload=payload.model_dump(),
        user_id=user_id,
        user_email=_current_user_field(current_user, "email"),
        user_name=_current_user_field(current_user, "name") or _current_user_field(current_user, "full_name"),
        plan=(getattr(q, "plan", None) or "essentiel"),
    )

    if not isinstance(result, dict) or result.get("success") is False:
        return {
            "success": False,
            "error": "live_strategist_unavailable",
            "tokens_consumed": reserved_tokens,
            "quota": {
                "feature": "global",
                "plan": getattr(reserved_quota, "plan", None) or getattr(q, "plan", None) or "essentiel",
                "tokens_used": _quota_snapshot(reserved_quota)["used"],
                "tokens_limit": _quota_snapshot(reserved_quota)["limit"],
                "remaining": _quota_snapshot(reserved_quota)["remaining"],
            },
        }

    result["success"] = True
    result["tokens_consumed"] = reserved_tokens
    result["quota"] = {
        "feature": "global",
        "plan": getattr(reserved_quota, "plan", None) or getattr(q, "plan", None) or "essentiel",
        "tokens_used": _quota_snapshot(reserved_quota)["used"],
        "tokens_limit": _quota_snapshot(reserved_quota)["limit"],
        "remaining": _quota_snapshot(reserved_quota)["remaining"],
    }
    return result



class StrategicActivationIn(BaseModel):
    activation_token: str = Field(..., min_length=1, max_length=24000)


class StrategicConfirmationIn(BaseModel):
    confirmation_token: str = Field(..., min_length=1, max_length=12000)
    answer: str = Field(..., min_length=1, max_length=1500)


@router.post("/strategic-decision")
def strategic_decision(current_user=Depends(get_current_user), db: Session = Depends(get_db),
                       confirmation: Optional[StrategicConfirmationIn | StrategicActivationIn] = None):
    """S6.C.1: explicit, quota-controlled preview; never changes the active mission."""
    import json
    import hashlib
    from datetime import datetime, timezone
    from jose import jwt, JWTError
    from routes.auth import JWT_SECRET, JWT_ALGORITHM
    from models.coach_profile_model import CoachProfile
    from services.alex_conversation_service import _parse_json, consolidated_acquis
    from services.ai.coach_ai import generate_strategic_decision

    uid = _current_user_id(current_user)

    def obj(value):
        return value if isinstance(value, dict) else {}

    def load_context(lock=False):
        query = db.query(CoachProfile).filter(CoachProfile.user_id == uid).populate_existing()
        cp = (query.with_for_update() if lock else query).one_or_none()
        profile = _parse_json(cp.profile_json) if cp is not None else {}
        project = obj(profile.get("alex_business_project"))
        form = obj(obj(profile.get("coach_v2")).get("context"))
        scope = form.get("startedAtISO")
        if not scope or not project.get("offerDescription") or project.get("offerDescription") != form.get("offerDescription"):
            raise HTTPException(status_code=409, detail="Projet actif non concordant")
        official = dict(project)
        official["_conversation_project_scope"] = scope
        view = consolidated_acquis(official, scope, obj(profile.get("alex_conversation_v1")))
        fields = ("offerDescription", "targetAudienceDescription", "businessModel", "customObjective",
                  "businessGoal", "timePerDay", "mainBlocker", "primaryChannel", "revenueGoalMonthly")
        context = {"project": {k: form[k] for k in fields if k in form},
                   "resources": obj(project.get("businessResourcesV3")),
                   "acquis": view}
        # OCTIES D: explicit accepted artifacts, joined to completed mission evidence.
        memory = obj(project.get("business_memory_v4"))
        records = obj(memory.get("deliverables"))
        results = obj(memory.get("mission_results"))
        accepted = []
        for key, record in records.items():
            record = obj(record)
            outcome = obj(results.get(key))
            content = record.get("content")
            if (record.get("project_scope") != scope or record.get("status") != "accepted"
                    or record.get("source") != "dynamic_mission_review"
                    or outcome.get("project_scope") != scope or outcome.get("status") != "completed"
                    or outcome.get("deliverable_key") != key or not isinstance(content, str)
                    or hashlib.sha256(content.encode()).hexdigest() != record.get("content_digest")):
                continue
            accepted.append({"key": key, "title": str(record.get("title") or "")[:180],
                             "recorded_at": str(record.get("recorded_at") or ""),
                             "summary": str(outcome.get("summary") or "")[:600],
                             "excerpt": content[:1000], "excerpt_truncated": len(content) > 1000,
                             "content_digest": record["content_digest"]})
        accepted.sort(key=lambda item: (item["recorded_at"], item["key"]), reverse=True)
        context["accepted_mission_artifacts"] = [
            {k: v for k, v in item.items() if k != "excerpt" or index < 3}
            for index, item in enumerate(accepted[:6])]
        context["accepted_mission_count"] = len(accepted)
        # Prefer exact declared daily availability; legacy context uses minute buckets.
        minutes = context["resources"].get("dailyMinutes")
        if type(minutes) is not int or minutes <= 0:
            legacy = form.get("timePerDay")
            minutes = int(legacy) if str(legacy) in {"30", "60", "90"} else 30
        context["mission_budget_minutes"] = min(minutes, 1440)
        # Bound each observation while retaining valid JSON and explicit evidence.
        for item in view.get("items", []):
            for observation in item.get("observations", []):
                observation["content"] = str(observation.get("content") or "")[:900]
        encoded = json.dumps(context, ensure_ascii=False, sort_keys=True)
        if len(encoded) > 24000:
            for artifact in context["accepted_mission_artifacts"]:
                artifact.pop("excerpt", None)
            encoded = json.dumps(context, ensure_ascii=False, sort_keys=True)
        if len(encoded) > 24000:
            raise HTTPException(status_code=422, detail="Contexte stratégique trop volumineux")
        return scope, encoded, context, cp, profile

    scope, fingerprint, context, cp, profile = load_context()
    if isinstance(confirmation, StrategicActivationIn):
        try:
            claims = jwt.decode(confirmation.activation_token, JWT_SECRET, algorithms=[JWT_ALGORITHM],
                                audience="lgd-strategic-activation")
        except JWTError:
            raise HTTPException(status_code=409, detail="Proposition expirée ou invalide")
        scope, fingerprint, context, cp, profile = load_context(lock=True)
        mission = claims.get("mission")
        if (claims.get("uid") != uid or claims.get("scope") != scope or not isinstance(mission, dict)
                or mission.get("context_fingerprint") != hashlib.sha256(fingerprint.encode()).hexdigest()):
            db.rollback()
            raise HTTPException(status_code=409, detail="Proposition obsolète ou projet différent")
        active = profile.get("alex_dynamic_mission_v1")
        mission_id = hashlib.sha256(confirmation.activation_token.encode()).hexdigest()
        if isinstance(active, dict) and active.get("project_scope") == scope:
            if active.get("id") == mission_id:
                db.rollback()
                return {"success": True, "mission": active}
            if active.get("status") == "active":
                db.rollback()
                raise HTTPException(status_code=409, detail="Une mission dynamique est déjà active")
        active = dict(mission, id=mission_id, status="active",
                      activated_at=datetime.now(timezone.utc).isoformat())
        profile["alex_dynamic_mission_v1"] = active
        cp.profile_json = json.dumps(profile, ensure_ascii=False)
        db.add(cp)
        db.commit()
        return {"success": True, "mission": active}
    if confirmation is not None:
        try:
            claims = jwt.decode(confirmation.confirmation_token, JWT_SECRET, algorithms=[JWT_ALGORITHM], audience="lgd-strategic-confirmation")
        except JWTError:
            raise HTTPException(status_code=409, detail="Question expirée ou invalide")
        answer = confirmation.answer.strip()
        if not answer:
            raise HTTPException(status_code=422, detail="Réponse vide")
        scope, fingerprint, context, cp, profile = load_context(lock=True)
        digest = hashlib.sha256(fingerprint.encode()).hexdigest()
        if claims.get("uid") != uid or claims.get("scope") != scope or claims.get("fingerprint") != digest:
            db.rollback()
            raise HTTPException(status_code=409, detail="Question obsolète ou projet différent")
        question = claims.get("question")
        if not isinstance(question, str) or not question.strip():
            db.rollback()
            raise HTTPException(status_code=422, detail="Question invalide")
        project = profile["alex_business_project"]
        memory = project.setdefault("business_memory_v4", {})
        decisions = memory.setdefault("decisions", {})
        key = "strategic_" + hashlib.sha256(confirmation.confirmation_token.encode()).hexdigest()
        if key in decisions:
            db.rollback()
            raise HTTPException(status_code=409, detail="Réponse déjà enregistrée")
        decisions[key] = {"title": question[:180], "content": question + "\\nRéponse utilisateur : " + answer,
                          "evidence": answer, "status": "declared", "source": "strategic_confirmation",
                          "project_scope": scope, "recorded_at": datetime.now(timezone.utc).isoformat(),
                          "requires_confirmation": True}
        revision = memory.get("revision", 0)
        memory["revision"] = (revision if type(revision) is int and revision >= 0 else 0) + 1
        cp.profile_json = json.dumps(profile, ensure_ascii=False)
        db.add(cp)
        db.commit()
        scope, fingerprint, context, cp, profile = load_context()
    q = get_or_create_quota(db, uid, feature="global")
    reserved_tokens = max(1800, _estimate_tokens(fingerprint) + 2400)
    if _quota_snapshot(q)["remaining"] < reserved_tokens:
        raise HTTPException(status_code=402, detail="Quota IA insuffisant")
    reserved = update_quota(db, uid, reserved_tokens, feature="global")
    if reserved is None:
        raise HTTPException(status_code=402, detail="Quota IA atteint")
    # Keep request-local evidence separate from the persisted context fingerprint.
    # The answer has already been committed and remains a declaration, not external proof.
    decision_context = dict(context)
    if confirmation is not None:
        decision_context["just_confirmed"] = {
            "question": question, "answer": answer, "status": "declared",
            "source": "strategic_confirmation"
        }
    result = generate_strategic_decision(decision_context)
    # Reject stale recommendations after a project or evidence change during generation.
    new_scope, new_fingerprint, _, _, _ = load_context()
    if new_scope != scope or new_fingerprint != fingerprint:
        return {"success": False, "error": "strategic_context_changed", "tokens_consumed": reserved_tokens}
    if result.get("success") and result.get("decision", {}).get("confirmationQuestion"):
        result["confirmation_token"] = jwt.encode({"aud": "lgd-strategic-confirmation", "uid": uid,
            "scope": scope, "fingerprint": hashlib.sha256(fingerprint.encode()).hexdigest(),
            "question": result["decision"]["confirmationQuestion"],
            "exp": int(datetime.now(timezone.utc).timestamp()) + 1800}, JWT_SECRET, algorithm=JWT_ALGORITHM)
    if isinstance(result.get("mission"), dict):
        result["mission"]["project_scope"] = scope
        result["mission"]["context_fingerprint"] = hashlib.sha256(fingerprint.encode()).hexdigest()
        result["activation_token"] = jwt.encode({
            "aud": "lgd-strategic-activation", "uid": uid, "scope": scope,
            "mission": result["mission"],
            "exp": int(datetime.now(timezone.utc).timestamp()) + 1800
        }, JWT_SECRET, algorithm=JWT_ALGORITHM)
    result["project_scope"] = scope
    result["tokens_consumed"] = reserved_tokens
    result["quota"] = _quota_snapshot(reserved)
    return result


# OCTIES A: separate server-owned storage, never merged from client profile JSON.
from database import Base
from sqlalchemy import Column, Integer, String, Text, ForeignKey, UniqueConstraint, DateTime, func

class StrategicReviewSnapshot(Base):
    __tablename__ = "alex_strategic_review_snapshots"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    project_scope = Column(String(200), nullable=False)
    mission_id = Column(String(64), nullable=False)
    fingerprint = Column(String(64), nullable=False)
    deliverable = Column(Text, nullable=False)
    result_json = Column(Text, nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    __table_args__ = (UniqueConstraint("user_id", "project_scope", "mission_id", name="uq_alex_review_snapshot_scope"),)


class DynamicMissionReviewIn(BaseModel):
    mission_id: str = Field(..., min_length=64, max_length=64)
    deliverable: str = Field(..., min_length=1, max_length=16000)


@router.post("/strategic-mission/review")
def review_strategic_mission(payload: DynamicMissionReviewIn,
                             current_user=Depends(get_current_user),
                             db: Session = Depends(get_db)):
    """S6.C.7.2: scoped review preview; never completes or modifies a mission."""
    import json
    from models.coach_profile_model import CoachProfile
    from services.alex_conversation_service import _parse_json
    from services.ai.coach_ai import review_dynamic_mission

    uid = _current_user_id(current_user)
    deliverable = payload.deliverable.strip()
    if not deliverable:
        raise HTTPException(status_code=422, detail="Livrable vide")

    def load_active(lock=False):
        query = db.query(CoachProfile).filter(CoachProfile.user_id == uid).populate_existing()
        cp = (query.with_for_update() if lock else query).one_or_none()
        profile = _parse_json(cp.profile_json) if cp is not None else {}
        project = profile.get("alex_business_project") or {}
        form = (profile.get("coach_v2") or {}).get("context") or {}
        active = profile.get("alex_dynamic_mission_v1")
        scope = form.get("startedAtISO")
        if (not scope or not project.get("offerDescription")
                or project.get("offerDescription") != form.get("offerDescription")
                or not isinstance(active, dict)
                or active.get("project_scope") != scope
                or active.get("id") != payload.mission_id
                or active.get("status") != "active"):
            raise HTTPException(status_code=409, detail="Mission active ou projet non concordant")
        criteria = active.get("validationCriteria")
        if (not isinstance(criteria, list) or not 1 <= len(criteria) <= 4
                or any(not isinstance(c, str) or not c.strip() or len(c) > 400 for c in criteria)):
            raise HTTPException(status_code=409, detail="Critères de mission invalides")
        # Only accepted, explicitly scoped Business records are comparative evidence.
        memory = project.get("business_memory_v4") or {}
        records = memory.get("deliverables") or {}
        candidates = []
        if isinstance(records, dict):
            for key, record in records.items():
                if (not isinstance(record, dict) or record.get("project_scope") != scope
                        or record.get("status") != "accepted" or record.get("requires_confirmation")
                        or record.get("mission_id") == payload.mission_id):
                    continue
                content = record.get("content")
                if not isinstance(content, str) or not content.strip():
                    continue
                candidates.append((str(key), record))
        candidates.sort(key=lambda item: str(item[1].get("recorded_at") or ""), reverse=True)
        references = []
        remaining = 16000
        for key, record in candidates[:4]:
            if remaining <= 0:
                break
            content = record["content"]
            excerpt = content[:remaining]
            references.append({"key": key, "title": str(record.get("title") or "")[:400],
                               "status": "accepted", "content": excerpt,
                               "truncated": len(excerpt) < len(content)})
            remaining -= len(excerpt)
        if active.get("module") == "lead_engine":
            mode = active.get("work_mode")
            key = active.get("reference_key")
            exact = None
            if mode in {"continuation", "revision"}:
                exact = _load_accepted_lead_reference(db, uid, payload.mission_id, key or "")
            elif mode not in {"creation", "continuation", "revision"}:
                import unicodedata
                wording = unicodedata.normalize("NFKD", " ".join(criteria).lower())
                wording = "".join(c for c in wording if not unicodedata.combining(c))
                if "suite" in wording and any(marker in wording for marker in ("texte deja accepte", "livrable deja accepte", "texte accepte")):
                    verified = []
                    for candidate_key in records:
                        try:
                            verified.append(_load_accepted_lead_reference(db, uid, payload.mission_id, candidate_key))
                        except HTTPException as exc:
                            if exc.status_code != 404:
                                raise
                    if len(verified) != 1:
                        raise HTTPException(status_code=409, detail="Référence historique absente ou ambiguë.")
                    exact = verified[0]
                    mode = "continuation"
            if exact:
                references = [{"key": exact["reference_key"], "title": exact["title"],
                               "status": "accepted", "content": exact["content"],
                               "truncated": False, "work_mode": mode,
                               "content_digest": exact["content_digest"]}]
        return active, json.dumps(active, ensure_ascii=False, sort_keys=True), references

    mission, fingerprint, references = load_active()
    reference_snapshot = json.dumps(references, ensure_ascii=False, sort_keys=True)
    # Reviews are internal quality checks, not user token consumption.
    # Atomic PostgreSQL counter: shared across workers, committed before provider call.
    from sqlalchemy import text
    from services.user_entitlements import get_base_plan, get_effective_plan
    q = get_or_create_quota(db, uid, feature="global")
    quota = _quota_snapshot(q)
    base = get_base_plan(db, user_id=uid, fallback=getattr(q, "plan", None))
    effective, _ = get_effective_plan(db, user_id=uid, base_plan=base)
    if base == "canceled" or effective not in {"azur", "essentiel", "pro", "ultime"}:
        db.rollback()
        raise HTTPException(status_code=402, detail="Abonnement IA inactif")
    require_generation_access(db, uid)
    review_slot = db.execute(text("""
        INSERT INTO ia_quota (user_id, feature, plan, tokens_used, credits, reset_at, updated_at)
        VALUES (:uid, 'alex_review_internal', :plan, 1, 8,
                date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' + interval '1 day', NOW())
        ON CONFLICT (user_id, feature) DO UPDATE SET
            tokens_used = CASE WHEN ia_quota.reset_at <= NOW() THEN 1 ELSE ia_quota.tokens_used + 1 END,
            credits = 8, plan = EXCLUDED.plan, reset_at = EXCLUDED.reset_at, updated_at = NOW()
        WHERE (ia_quota.reset_at <= NOW() OR ia_quota.tokens_used < 8)
          AND (ia_quota.updated_at IS NULL OR ia_quota.updated_at <= NOW() - interval '20 seconds')
        RETURNING tokens_used
    """), {"uid": uid, "plan": effective}).scalar_one_or_none()
    if review_slot is None:
        db.rollback()
        raise HTTPException(status_code=429, detail="Contrôle qualité : attends 20 secondes entre deux évaluations (8 par jour maximum).")
    db.commit()
    reserved_tokens = 0
    from services.ai.coach_ai import correct_reviewed_sales_draft
    result = review_dynamic_mission(mission, deliverable, references)
    usage_parts = [_to_int((result.get("usage") or {}).get("total_tokens"), 0)]
    correction = correct_reviewed_sales_draft(mission, deliverable, result)
    correction_status = "not_needed" if result.get("eligible") else "not_applicable"
    corrected_deliverable = None
    if correction.get("attempted"):
        correction_status = "not_accepted"
        usage_parts.append(_to_int((correction.get("usage") or {}).get("total_tokens"), 0))
        candidate = correction.get("candidate")
        logging.getLogger("uvicorn.error").info("LGD_CORRECTION_GATE candidate_available=%s", bool(isinstance(candidate, str) and candidate))
        if isinstance(candidate, str) and candidate:
            second = review_dynamic_mission(mission, candidate, references)
            usage_parts.append(_to_int((second.get("usage") or {}).get("total_tokens"), 0))
            if second.get("success") and second.get("source") == "openai":
                before = result.get("checks") or []
                after = second.get("checks") or []
                aligned = bool(before) and len(before) == len(after) and all(
                    a.get("criterion") == b.get("criterion") for a, b in zip(before, after))
                if aligned:
                    targets = [i for i, c in enumerate(before) if c.get("status") == "unmet"
                               and c.get("responsibility") == "lgd_correction"]
                    # Preserve satisfied checks; unresolved checks may change classification
                    # but must not be silently certified by a partial correction.
                    protected = all(
                        (b.get("status") == "met" if a.get("status") == "met"
                         else b.get("status") in ("unmet", "unverifiable"))
                        for i, (a, b) in enumerate(zip(before, after)) if i not in targets)
                    improved = bool(targets) and any(after[i].get("status") == "met" for i in targets)
                    logging.getLogger("uvicorn.error").info(
                        "LGD_CORRECTION_GATE aligned=True protected=%s improved=%s targets=%s resolved=%s",
                        protected, improved, len(targets),
                        sum(after[i].get("status") == "met" for i in targets))
                    if protected and improved:
                        if second.get("eligible") and all(c.get("status") == "met" for c in after):
                            corrected_deliverable = candidate
                            correction_status = "accepted_preview"
                            result = second
                        else:
                            # Partial preview is not a completion authorization.
                            correction_status = "partial_preview"
                            result["partial_corrected_deliverable"] = candidate
                            result["partial_correction_checks"] = after
                            result["partial_correction_summary"] = second.get("summary")
                            result["eligible"] = False
    measured = sum(usage_parts)
    logging.getLogger("uvicorn.error").info(
        "LGD_REVIEW_ACCOUNTING success=%s provider_tokens=%s user_tokens=0 internal_tokens=%s review_slot=%s usage_complete=%s correction=%s",
        bool(result.get("success")), measured, measured, review_slot,
        all(n > 0 for n in usage_parts), correction_status,
    )
    try:
        _, current_fingerprint, current_references = load_active(lock=True)
        if json.dumps(current_references, ensure_ascii=False, sort_keys=True) != reference_snapshot:
            current_fingerprint = None
    except HTTPException:
        current_fingerprint = None
    if current_fingerprint != fingerprint:
        return {"success": False, "error": "mission_context_changed",
                "tokens_consumed": reserved_tokens, "quota": quota}
    result["correction_status"] = correction_status
    if corrected_deliverable is not None:
        # Preview only until the client supports explicit adoption (D4).
        # Never sign the original with checks belonging to a different text.
        result["corrected_deliverable"] = corrected_deliverable
        result["eligible"] = False
        result["correction_requires_adoption"] = True
    if result.get("success") and (result.get("eligible") or corrected_deliverable is not None) and result.get("source") == "openai":
        import hashlib
        from datetime import datetime, timezone
        from jose import jwt
        from routes.auth import JWT_SECRET, JWT_ALGORITHM
        token_key = "correction_completion_token" if corrected_deliverable is not None else "completion_token"
        result[token_key] = jwt.encode({
            "aud": "lgd-mission-completion", "uid": uid,
            "scope": mission["project_scope"], "mid": payload.mission_id,
            "fingerprint": hashlib.sha256(fingerprint.encode()).hexdigest(),
            "digest": hashlib.sha256((corrected_deliverable or deliverable).encode()).hexdigest(),
            "checks": result["checks"], "summary": result["summary"],
            "exp": int(datetime.now(timezone.utc).timestamp()) + 1800,
        }, JWT_SECRET, algorithm=JWT_ALGORITHM)
    response = {**result, "mission_id": payload.mission_id,
                "project_scope": mission["project_scope"], "review_only": True,
                "tokens_consumed": reserved_tokens, "quota": quota}
    if result.get("success") and result.get("source") == "openai":
        import hashlib
        from sqlalchemy.dialects.postgresql import insert
        # Store only server-generated evaluation; no auth token or quota snapshot.
        saved = {k: v for k, v in response.items() if k != "quota"}
        try:
            statement = insert(StrategicReviewSnapshot).values(
                user_id=uid, project_scope=mission["project_scope"],
                mission_id=payload.mission_id,
                fingerprint=hashlib.sha256(fingerprint.encode()).hexdigest(),
                deliverable=deliverable, result_json=json.dumps(saved, ensure_ascii=False))
            db.execute(statement.on_conflict_do_update(
                constraint="uq_alex_review_snapshot_scope",
                set_={"fingerprint": statement.excluded.fingerprint,
                      "deliverable": statement.excluded.deliverable,
                      "result_json": statement.excluded.result_json, "updated_at": func.now()}))
            db.commit()
            response["snapshot_saved"] = True
        except Exception:
            db.rollback()
            logging.getLogger("uvicorn.error").exception("LGD_REVIEW_SNAPSHOT save failed")
            response["snapshot_saved"] = False
    else:
        db.rollback()
    return response


@router.get("/strategic-mission/review-snapshot")
def get_strategic_review_snapshot(current_user=Depends(get_current_user),
                                  db: Session = Depends(get_db)):
    """Read the latest server evaluation for the authenticated active mission."""
    import json
    import hashlib
    from models.coach_profile_model import CoachProfile
    from services.alex_conversation_service import _parse_json
    from jose import jwt, JWTError
    from routes.auth import JWT_SECRET, JWT_ALGORITHM
    uid = _current_user_id(current_user)
    cp = db.query(CoachProfile).filter(CoachProfile.user_id == uid).one_or_none()
    profile = _parse_json(cp.profile_json) if cp is not None else {}
    project = profile.get("alex_business_project") or {}
    form = (profile.get("coach_v2") or {}).get("context") or {}
    active = profile.get("alex_dynamic_mission_v1")
    scope = form.get("startedAtISO")
    empty = {"success": True, "snapshot": None, "tokens_consumed": 0}
    if (not scope or not project.get("offerDescription")
            or project.get("offerDescription") != form.get("offerDescription")
            or not isinstance(active, dict) or active.get("project_scope") != scope
            or active.get("status") != "active"):
        return empty
    row = db.query(StrategicReviewSnapshot).filter_by(
        user_id=uid, project_scope=scope, mission_id=active.get("id")).one_or_none()
    fingerprint = hashlib.sha256(json.dumps(active, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    if row is None or row.fingerprint != fingerprint:
        return empty
    result = json.loads(row.result_json)
    expired = False
    for key in ("completion_token", "correction_completion_token"):
        if result.get(key):
            try:
                jwt.decode(result[key], JWT_SECRET, algorithms=[JWT_ALGORITHM],
                           audience="lgd-mission-completion", options={"require_exp": True})
            except JWTError:
                result.pop(key, None)
                expired = True
    return {"success": True, "snapshot": {"deliverable": result.get("corrected_deliverable") if result.get("correction_adopted") else row.deliverable,
            "original_deliverable": row.deliverable,
            "result": result, "validation_expired": expired,
            "updated_at": row.updated_at.isoformat()}, "tokens_consumed": 0}



class StrategicCorrectionAdoptIn(DynamicMissionReviewIn):
    confirm: bool = False


@router.post("/strategic-mission/adopt-correction")
def adopt_strategic_correction(payload: StrategicCorrectionAdoptIn,
                               current_user=Depends(get_current_user),
                               db: Session = Depends(get_db)):
    """Persist explicit adoption of the exact server-reviewed correction."""
    import json
    import hashlib
    from models.coach_profile_model import CoachProfile
    from services.alex_conversation_service import _parse_json
    uid = _current_user_id(current_user)
    if not payload.confirm:
        raise HTTPException(status_code=422, detail="Confirmation explicite requise")
    cp = db.query(CoachProfile).filter(CoachProfile.user_id == uid).with_for_update().one_or_none()
    profile = _parse_json(cp.profile_json) if cp is not None else {}
    project = profile.get("alex_business_project") or {}
    form = (profile.get("coach_v2") or {}).get("context") or {}
    active = profile.get("alex_dynamic_mission_v1")
    scope = form.get("startedAtISO")
    if (not scope or not project.get("offerDescription")
            or project.get("offerDescription") != form.get("offerDescription")
            or not isinstance(active, dict) or active.get("project_scope") != scope
            or active.get("status") != "active" or active.get("id") != payload.mission_id):
        raise HTTPException(status_code=409, detail="Mission inactive")
    row = db.query(StrategicReviewSnapshot).filter_by(
        user_id=uid, project_scope=scope, mission_id=payload.mission_id).with_for_update().one_or_none()
    fingerprint = hashlib.sha256(json.dumps(active, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    if row is None or row.fingerprint != fingerprint:
        raise HTTPException(status_code=409, detail="Evaluation indisponible")
    result = json.loads(row.result_json)
    # Partial adoption is a server-owned draft transition, never a certification.
    if result.get("correction_status") == "partial_preview":
        candidate = result.get("partial_corrected_deliverable")
        checks = result.get("partial_correction_checks") or []
        if (result.get("source") != "openai" or not result.get("success")
                or not isinstance(candidate, str) or not candidate.strip()
                or candidate != payload.deliverable.strip()
                or not checks or [c.get("criterion") for c in checks] != active.get("validationCriteria")
                or not any(c.get("status") != "met" for c in checks)):
            raise HTTPException(status_code=409, detail="Correction partielle obsolète")
        if not result.get("partial_correction_adopted"):
            result["original_review_checks"] = result.get("checks")
            result["original_review_summary"] = result.get("summary")
            result["checks"] = checks
            result["summary"] = result.get("partial_correction_summary") or ""
            result["partial_correction_adopted"] = True
            result["correction_adopted"] = True
            result["correction_requires_adoption"] = False
            result["corrected_deliverable"] = candidate
            result["eligible"] = False
            result.pop("completion_token", None)
            result.pop("correction_completion_token", None)
            row.result_json = json.dumps(result, ensure_ascii=False)
            row.updated_at = func.now()
            db.commit()
        return {"success": True, "mission_id": payload.mission_id,
                "project_scope": scope, "correction_adopted": True,
                "partial_correction_adopted": True, "eligible": False,
                "tokens_consumed": 0}
    corrected = result.get("corrected_deliverable")
    checks = result.get("checks") or []
    if (result.get("source") != "openai" or not result.get("success")
            or not isinstance(corrected, str) or corrected != payload.deliverable.strip()
            or not checks or any(c.get("status") != "met" for c in checks)
            or not result.get("correction_completion_token")):
        raise HTTPException(status_code=409, detail="Correction non conforme ou obsolète")
    if not result.get("correction_adopted"):
        result["correction_adopted"] = True
        result["correction_requires_adoption"] = False
        result["eligible"] = True
        result["completion_token"] = result["correction_completion_token"]
        row.result_json = json.dumps(result, ensure_ascii=False)
        row.updated_at = func.now()
        db.commit()
    return {"success": True, "mission_id": payload.mission_id,
            "project_scope": scope, "correction_adopted": True, "tokens_consumed": 0}


# OCTIES C3: independent versioned editor storage. Client graphics never certify a mission.
class StrategicLayerWorkspace(Base):
    __tablename__ = "alex_strategic_layer_workspaces"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    project_scope = Column(String(200), nullable=False)
    mission_id = Column(String(64), nullable=False)
    revision = Column(Integer, nullable=False, default=1)
    original_json = Column(Text, nullable=False)
    current_json = Column(Text, nullable=False)
    correction_digest = Column(String(64), nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    __table_args__ = (UniqueConstraint("user_id", "project_scope", "mission_id", name="uq_alex_layer_workspace_scope"),)


class StrategicCanvasIn(BaseModel):
    layers: list[Dict[str, Any]]
    height: int = Field(..., ge=1, le=100000)
    cta: str = Field(default="", max_length=4096)


class StrategicWorkspaceIn(BaseModel):
    mission_id: str = Field(..., min_length=64, max_length=64)
    expected_revision: int = Field(..., ge=0)
    canvas: StrategicCanvasIn
    original: Optional[StrategicCanvasIn] = None
    corrected_deliverable: Optional[str] = Field(default=None, max_length=16000)


def _strategic_layer_scope(db, uid, mission_id, lock=False):
    from models.coach_profile_model import CoachProfile
    from services.alex_conversation_service import _parse_json
    query = db.query(CoachProfile).filter(CoachProfile.user_id == uid).populate_existing()
    cp = (query.with_for_update() if lock else query).one_or_none()
    profile = _parse_json(cp.profile_json) if cp is not None else {}
    project = profile.get("alex_business_project") or {}
    form = (profile.get("coach_v2") or {}).get("context") or {}
    active = profile.get("alex_dynamic_mission_v1")
    scope = form.get("startedAtISO")
    if (not scope or not project.get("offerDescription")
            or project.get("offerDescription") != form.get("offerDescription")
            or not isinstance(active, dict) or active.get("project_scope") != scope
            or active.get("status") != "active" or active.get("id") != mission_id
            or active.get("module") != "lead_engine"):
        raise HTTPException(status_code=409, detail="Mission Lead Engine inactive")
    return scope, active


def _load_accepted_lead_reference(db, uid, mission_id: str, reference_key: str):
    """Read an exact accepted artifact from the current user's active project."""
    import hashlib
    from models.coach_profile_model import CoachProfile
    from services.alex_conversation_service import _parse_json

    cp = db.query(CoachProfile).filter(CoachProfile.user_id == uid).populate_existing().one_or_none()
    profile = _parse_json(cp.profile_json) if cp is not None else {}
    project = profile.get("alex_business_project") or {}
    form = (profile.get("coach_v2") or {}).get("context") or {}
    active = profile.get("alex_dynamic_mission_v1")
    scope = form.get("startedAtISO")
    if (not scope or not project.get("offerDescription")
            or project.get("offerDescription") != form.get("offerDescription")
            or not isinstance(active, dict) or active.get("project_scope") != scope
            or active.get("status") != "active" or active.get("id") != mission_id
            or active.get("module") != "lead_engine"):
        raise HTTPException(status_code=409, detail="Mission Lead Engine inactive")
    memory = project.get("business_memory_v4") or {}
    records = memory.get("deliverables") or {}
    results = memory.get("mission_results") or {}
    record = records.get(reference_key) if isinstance(records, dict) else None
    outcome = results.get(reference_key) if isinstance(results, dict) else None
    if (not isinstance(record, dict) or not isinstance(outcome, dict)
            or record.get("project_scope") != scope or outcome.get("project_scope") != scope
            or record.get("status") != "accepted" or record.get("requires_confirmation")
            or record.get("source") != "dynamic_mission_review"
            or outcome.get("source") != "dynamic_mission_review"
            or outcome.get("status") != "completed" or outcome.get("deliverable_key") != reference_key
            or not record.get("mission_id") or record.get("mission_id") == mission_id
            or reference_key != "dynamic_" + str(record.get("mission_id"))):
        raise HTTPException(status_code=404, detail="Livrable accepté introuvable")
    content = record.get("content")
    if not isinstance(content, str) or not content.strip() or len(content) > 16000:
        raise HTTPException(status_code=409, detail="Livrable de référence invalide")
    digest = hashlib.sha256(content.encode()).hexdigest()
    if digest != record.get("content_digest"):
        raise HTTPException(status_code=409, detail="Intégrité du livrable non confirmée")
    return {"mission_id": mission_id, "project_scope": scope, "reference_key": reference_key,
            "title": record.get("title"), "content": content, "content_digest": digest,
            "source_mission_id": record.get("mission_id"), "tokens_consumed": 0}


@router.get("/strategic-mission/accepted-reference")
def get_strategic_accepted_reference(mission_id: str, reference_key: str,
                                     current_user=Depends(get_current_user),
                                     db: Session = Depends(get_db)):
    if len(mission_id) != 64 or len(reference_key) > 200 or not reference_key:
        raise HTTPException(status_code=422, detail="Référence invalide")
    return _load_accepted_lead_reference(db, _current_user_id(current_user), mission_id, reference_key)


def _encode_strategic_canvas(canvas):
    import json
    if not canvas.layers or len(canvas.layers) > 500:
        raise HTTPException(status_code=422, detail="Calques vides ou trop nombreux")
    ids = [layer.get("id") for layer in canvas.layers]
    if any(not isinstance(i, str) or not i or len(i) > 200 for i in ids) or len(set(ids)) != len(ids):
        raise HTTPException(status_code=422, detail="Identifiants de calques invalides")
    try:
        value = json.dumps({"layers": canvas.layers, "height": canvas.height, "cta": canvas.cta},
                           ensure_ascii=False, allow_nan=False)
    except (ValueError, TypeError):
        raise HTTPException(status_code=422, detail="Canvas invalide")
    if len(value.encode("utf-8")) > 4 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Canvas trop volumineux")
    return value


@router.get("/strategic-mission/layer-workspace")
def get_strategic_layer_workspace(mission_id: str, current_user=Depends(get_current_user),
                                  db: Session = Depends(get_db)):
    import json
    uid = _current_user_id(current_user)
    scope, _ = _strategic_layer_scope(db, uid, mission_id)
    row = db.query(StrategicLayerWorkspace).filter_by(
        user_id=uid, project_scope=scope, mission_id=mission_id).one_or_none()
    return {"success": True, "mission_id": mission_id, "project_scope": scope,
            "workspace": None if row is None else {
                "revision": row.revision, "original": json.loads(row.original_json),
                "canvas": json.loads(row.current_json), "correction_digest": row.correction_digest,
                "updated_at": row.updated_at.isoformat()}, "tokens_consumed": 0}


@router.put("/strategic-mission/layer-workspace")
def save_strategic_layer_workspace(payload: StrategicWorkspaceIn,
                                   current_user=Depends(get_current_user),
                                   db: Session = Depends(get_db)):
    import json
    import hashlib
    uid = _current_user_id(current_user)
    canvas = _encode_strategic_canvas(payload.canvas)
    original = _encode_strategic_canvas(payload.original) if payload.original is not None else None
    scope, active = _strategic_layer_scope(db, uid, payload.mission_id, lock=True)
    row = db.query(StrategicLayerWorkspace).filter_by(
        user_id=uid, project_scope=scope, mission_id=payload.mission_id).with_for_update().one_or_none()
    revision = row.revision if row is not None else 0
    if revision != payload.expected_revision:
        raise HTTPException(status_code=409, detail="Version du canvas modifiée")
    digest = None
    if payload.corrected_deliverable is not None:
        review = db.query(StrategicReviewSnapshot).filter_by(
            user_id=uid, project_scope=scope, mission_id=payload.mission_id).one_or_none()
        fingerprint = hashlib.sha256(json.dumps(active, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        result = json.loads(review.result_json) if review is not None and review.fingerprint == fingerprint else {}
        if not result.get("correction_adopted") or result.get("corrected_deliverable") != payload.corrected_deliverable.strip():
            raise HTTPException(status_code=409, detail="Correction non adoptée ou obsolète")
        visible = [layer for layer in payload.canvas.layers if layer.get("type") == "text" and layer.get("visible") is not False]
        try:
            visible.sort(key=lambda layer: float(layer.get("y") or 0))
            actual = " ".join(" ".join(str(layer.get("text") or "").split()) for layer in visible).strip()
        except (ValueError, TypeError):
            raise HTTPException(status_code=422, detail="Position des calques invalide")
        if not actual or actual != " ".join(payload.corrected_deliverable.split()):
            raise HTTPException(status_code=422, detail="Texte des calques différent de la correction")
        digest = hashlib.sha256(payload.corrected_deliverable.strip().encode()).hexdigest()
        if row is None and original is None:
            raise HTTPException(status_code=422, detail="Sauvegarde originale requise")
    if row is None:
        row = StrategicLayerWorkspace(user_id=uid, project_scope=scope, mission_id=payload.mission_id,
                                      revision=1, original_json=original or canvas, current_json=canvas,
                                      correction_digest=digest)
        db.add(row)
    else:
        # Keep the first original immutable; later writes update only the working canvas.
        row.current_json = canvas
        row.correction_digest = digest
        row.revision = revision + 1
        row.updated_at = func.now()
    db.commit()
    return {"success": True, "revision": revision + 1, "tokens_consumed": 0}


class DynamicMissionCompleteIn(DynamicMissionReviewIn):
    completion_token: str = Field(..., min_length=1, max_length=24000)
    confirm: bool = False


@router.post("/strategic-mission/complete")
def complete_strategic_mission(payload: DynamicMissionCompleteIn,
                               current_user=Depends(get_current_user),
                               db: Session = Depends(get_db)):
    """S6.C.7.4: explicit, signed, scoped completion; no additional AI call."""
    import json
    import hashlib
    from datetime import datetime, timezone
    from jose import jwt, JWTError
    from routes.auth import JWT_SECRET, JWT_ALGORITHM
    from models.coach_profile_model import CoachProfile
    from services.alex_conversation_service import _parse_json

    uid = _current_user_id(current_user)
    if not payload.confirm:
        raise HTTPException(status_code=422, detail="Confirmation explicite requise")
    deliverable = payload.deliverable.strip()
    digest = hashlib.sha256(deliverable.encode()).hexdigest()
    try:
        claims = jwt.decode(payload.completion_token, JWT_SECRET, algorithms=[JWT_ALGORITHM],
                            audience="lgd-mission-completion", options={"require_exp": True})
    except JWTError:
        raise HTTPException(status_code=409, detail="Évaluation expirée ou invalide")
    if (not deliverable or claims.get("uid") != uid or claims.get("mid") != payload.mission_id
            or claims.get("digest") != digest):
        raise HTTPException(status_code=409, detail="Livrable ou évaluation non concordant")
    cp = db.query(CoachProfile).filter(CoachProfile.user_id == uid).populate_existing().with_for_update().one_or_none()
    try:
        profile = _parse_json(cp.profile_json) if cp is not None else {}
        project = profile.get("alex_business_project") or {}
        form = (profile.get("coach_v2") or {}).get("context") or {}
        active = profile.get("alex_dynamic_mission_v1")
        scope = form.get("startedAtISO")
        if (not scope or scope != claims.get("scope") or not project.get("offerDescription")
                or project.get("offerDescription") != form.get("offerDescription")
                or not isinstance(active, dict) or active.get("project_scope") != scope
                or active.get("id") != payload.mission_id):
            raise HTTPException(status_code=409, detail="Mission ou projet non concordant")
        memory = project.setdefault("business_memory_v4", {})
        records = memory.setdefault("deliverables", {})
        results = memory.setdefault("mission_results", {})
        key = "dynamic_" + payload.mission_id
        if active.get("status") == "completed" and records.get(key, {}).get("content_digest") == digest and results.get(key, {}).get("project_scope") == scope:
            db.rollback()
            return {"success": True, "mission": active, "already_completed": True, "tokens_consumed": 0}
        fingerprint = hashlib.sha256(json.dumps(active, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        checks = claims.get("checks")
        if (active.get("status") != "active" or fingerprint != claims.get("fingerprint")
                or not isinstance(checks, list) or not checks
                or any(not isinstance(c, dict) or c.get("status") != "met" for c in checks)
                or [c.get("criterion") for c in checks] != active.get("validationCriteria")
                or key in records or key in results):
            raise HTTPException(status_code=409, detail="Évaluation ou mission devenue invalide")
        now = datetime.now(timezone.utc).isoformat()
        records[key] = {"title": active["title"], "content": deliverable, "content_digest": digest,
                        "status": "accepted", "source": "dynamic_mission_review", "project_scope": scope,
                        "recorded_at": now, "evidence": "Livrable évalué et confirmé par l'utilisateur",
                        "requires_confirmation": False, "mission_id": payload.mission_id}
        results[key] = {"title": active["title"], "status": "completed", "project_scope": scope,
                        "recorded_at": now, "checks": checks, "summary": claims["summary"],
                        "deliverable_key": key, "source": "dynamic_mission_review"}
        revision = memory.get("revision", 0)
        memory["revision"] = (revision if type(revision) is int and revision >= 0 else 0) + 1
        completed = {**active, "status": "completed", "completed_at": now}
        profile["alex_dynamic_mission_v1"] = completed
        cp.profile_json = json.dumps(profile, ensure_ascii=False)
        db.add(cp)
        db.commit()
        return {"success": True, "mission": completed, "already_completed": False, "tokens_consumed": 0}
    except Exception:
        db.rollback()
        raise
