"""S3.B — mémoire conversationnelle bornée de Coach Alex.

Stockage isolé dans coach_profiles.profile_json (aucune migration SQL).
Les autres champs du profil Business ne doivent jamais être remplacés.
Seuls les échanges réussis du mode conversation sont enregistrés.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, List
from uuid import uuid4

from sqlalchemy import Column, Integer, String, Text, ForeignKey, UniqueConstraint
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session
from database import Base

from models.coach_profile_model import CoachProfile
from services.coach_profile_service import get_or_create

class AlexConversationArchive(Base):
    __tablename__ = "alex_conversation_archive"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    message_id = Column(String(80), nullable=False)
    role = Column(String(16), nullable=False)
    content = Column(Text, nullable=False)
    created_at = Column(String(40), nullable=False)
    __table_args__ = (UniqueConstraint("user_id", "message_id", name="uq_alex_archive_user_message"),)


def _archive_messages(db: Session, user_id: int, messages: List[Dict[str, str]]) -> None:
    if not messages:
        return
    rows = [{"user_id": int(user_id), "message_id": m["id"], "role": m["role"],
             "content": m["content"], "created_at": m["created_at"]} for m in messages]
    db.execute(insert(AlexConversationArchive).values(rows).on_conflict_do_nothing(
        index_elements=["user_id", "message_id"]))


MEMORY_KEY = "alex_conversation_v1"
MAX_MESSAGES = 20  # Dix échanges au maximum ; les plus anciens sont évincés.
MAX_USER_CHARS = 1500
MAX_ASSISTANT_CHARS = 40000
MAX_CONTEXT_MESSAGES = 8
MAX_CONTEXT_CHARS = 750


def _parse_json(raw: str) -> Dict[str, Any]:
    try:
        parsed = json.loads(raw or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {}


def _text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return "".join(ch if ch >= " " or ch in "\n\t" else " " for ch in value).strip()[:limit]


def _valid_messages(profile: Dict[str, Any]) -> List[Dict[str, str]]:
    raw = profile.get(MEMORY_KEY)
    if not isinstance(raw, dict) or not isinstance(raw.get("messages"), list):
        return []
    result: List[Dict[str, str]] = []
    for item in raw["messages"][-MAX_MESSAGES:]:
        if not isinstance(item, dict) or item.get("role") not in ("user", "assistant"):
            continue
        role = item["role"]
        content = _text(item.get("content"), MAX_USER_CHARS if role == "user" else MAX_ASSISTANT_CHARS)
        if not content:
            continue
        result.append({
            "id": _text(item.get("id"), 80) or uuid4().hex,
            "role": role,
            "content": content,
            "created_at": _text(item.get("created_at"), 40),
        })
    return result


def list_conversation(db: Session, user_id: int) -> List[Dict[str, str]]:
    cp = get_or_create(db, user_id)
    return _valid_messages(_parse_json(cp.profile_json))


def recent_history(db: Session, user_id: int) -> List[Dict[str, str]]:
    """Historique structuré transmis comme rôles OpenAI, jamais comme système."""
    return compact_history(_without_commercial_pairs(active_messages(db, user_id)))


def _without_commercial_pairs(messages: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """Keep official reference replies visible in UI, not in project context."""
    from services.ai.alex_lgd_commercial import commercial_reply
    reference = commercial_reply().strip()
    result = []
    for item in messages:
        if item.get("role") == "assistant" and item.get("content", "").strip() == reference:
            if result and result[-1].get("role") == "user":
                result.pop()
            continue
        result.append(item)
    return result


def compact_history(messages: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """Bounded excerpts: preserve user decisions and assistant endings."""
    result = []
    for item in messages[-MAX_CONTEXT_MESSAGES:]:
        role = item.get("role")
        if role not in ("user", "assistant"):
            continue
        content = _text(item.get("content"), MAX_USER_CHARS if role == "user" else MAX_ASSISTANT_CHARS)
        limit = MAX_USER_CHARS if role == "user" else MAX_CONTEXT_CHARS
        if len(content) > limit:
            marker = "\n[Extrait : passage intermédiaire omis]\n"
            head = (limit - len(marker)) // 2
            tail = limit - len(marker) - head
            content = content[:head] + marker + content[-tail:]
        if content:
            result.append({"role": role, "content": content})
    return result


def append_exchange(db: Session, user_id: int, message: str, answer: str, *, project_changed: bool = False, commercial: bool = False, active_project: Dict[str, Any] | None = None, memory_candidates: Any = None) -> List[Dict[str, str]]:
    user_text = _text(message, MAX_USER_CHARS)
    assistant_text = _text(answer, MAX_ASSISTANT_CHARS)
    if not user_text or not assistant_text:
        raise ValueError("Échange incomplet : sauvegarde refusée")

    # Préparer la ligne, puis verrouiller la ligne existante avant read/modify/write.
    get_or_create(db, user_id)
    cp = db.query(CoachProfile).filter(CoachProfile.user_id == int(user_id)).populate_existing().with_for_update().one()
    profile = _parse_json(cp.profile_json)
    existing = _valid_messages(profile)
    # Refresh the locked row rather than relying on the session identity map.
    now = datetime.now(timezone.utc).isoformat()
    # Recover before the bounded history evicts its oldest exchange.
    recover_scoped_acquis(profile)
    new_messages = [
        {"id": uuid4().hex, "role": "user", "content": user_text, "created_at": now},
        {"id": uuid4().hex, "role": "assistant", "content": assistant_text, "created_at": now},
    ]
    stored = (existing + new_messages)[-MAX_MESSAGES:]
    raw = profile.get(MEMORY_KEY)
    raw = raw if isinstance(raw, dict) else {}
    snapshot_now = profile.get("coach_v2")
    context_now = snapshot_now.get("context") if isinstance(snapshot_now, dict) else None
    scope_now = context_now.get("startedAtISO") if isinstance(context_now, dict) else None
    if not commercial and isinstance(active_project, dict) and active_project.get("_conversation_project_scope") != scope_now:
        # A response generated before a project switch must not enter the new project.
        db.rollback()
        return existing
    # Archive before eviction in the same transaction as the profile.
    archive_new = [dict(new_messages[0], content=message.replace("\x00", " ")),
                   dict(new_messages[1], content=answer.replace("\x00", " "))]
    _archive_messages(db, user_id, existing + archive_new)
    # Commercial reference exchanges must never move a business boundary.
    project_changed = bool(project_changed and not commercial)
    progress = update_progress(raw.get("progress"), user_text, assistant_text, project_changed=project_changed, commercial=commercial)
    boundary = stored[-2]["id"] if project_changed else raw.get("project_start_id")
    profile[MEMORY_KEY] = {"version": 1, "messages": stored, "progress": progress, "project_start_id": boundary}
    if isinstance(active_project, dict) and not commercial:
        profile[MEMORY_KEY]["active_project"] = dict(active_project)
    elif not project_changed and isinstance(raw.get("active_project"), dict):
        profile[MEMORY_KEY]["active_project"] = raw["active_project"]
    # S6.B.3: retain explicit conversation decisions with their source text.
    # Scope by onboarding run; do not infer completion or import another project.
    project = profile.get("alex_business_project")
    snapshot = profile.get("coach_v2")
    context = snapshot.get("context") if isinstance(snapshot, dict) else None
    scope = context.get("startedAtISO") if isinstance(context, dict) else None
    if not commercial and not project_changed and scope and isinstance(project, dict) and isinstance(active_project, dict) and scope == active_project.get("_conversation_project_scope"):
        import re
        previous_identity = raw.get("active_project")
        previous = existing[-1] if existing and isinstance(previous_identity, dict) and previous_identity.get("_conversation_project_scope") == scope else {}
        same_offer = project.get("offerDescription") == active_project.get("offerDescription")
        explicit_acceptance = re.match(
            r"^(?:le |la |ce |cette |ton |ta )?(?:sommaire|plan|promesse|introduction|avatar|texte|chapitre|proposition)\s+(?:me convient|est valid[eé]e?|est bon(?:ne)?)(?=\s|[,.!]|$)(?!\s+pas\b)",
            user_text, re.IGNORECASE,
        )
        if same_offer and explicit_acceptance and previous.get("role") == "assistant":
            memory = project.setdefault("business_memory_v4", {})
            if isinstance(memory, dict):
                records = memory.setdefault("deliverables", {})
                if isinstance(records, dict):
                    records[stored[-2]["id"]] = {
                        "status": "accepted",
                        "source": "explicit_conversation_acceptance",
                        "project_scope": scope,
                        "user_statement": user_text,
                        "proposal_text": previous["content"],
                        "proposal_message_id": previous["id"],
                        "recorded_at": now,
                    }
                    revision = memory.get("revision", 0)
                    memory["revision"] = (revision if type(revision) is int and revision >= 0 else 0) + 1
    # S6.B.4: semantic candidates are untrusted; persist only source-backed observations.
    if not commercial and scope and isinstance(project, dict) and isinstance(active_project, dict) and isinstance(memory_candidates, list):
        if scope == active_project.get("_conversation_project_scope") and project.get("offerDescription") == active_project.get("offerDescription"):
            memory = project.setdefault("business_memory_v4", {})
            allowed = {"deliverables": {"proposed", "accepted", "in_progress", "declared_completed"},
                       "decisions": {"decided"}, "open_questions": {"open"}}
            changed = False
            if isinstance(memory, dict):
                for index, candidate in enumerate(memory_candidates[:4]):
                    if not isinstance(candidate, dict):
                        continue
                    kind = _text(candidate.get("kind"), 40)
                    status = _text(candidate.get("status"), 40)
                    title = _text(candidate.get("title"), 180)
                    content = _text(candidate.get("content"), 2400)
                    evidence = _text(candidate.get("evidence"), 600)
                    source_text = assistant_text if status in ("proposed", "open") else user_text
                    if status not in allowed.get(kind, set()) or not title or not content or not evidence or evidence not in source_text:
                        continue
                    records = memory.setdefault(kind, {})
                    if not isinstance(records, dict):
                        continue
                    records[stored[-2]["id"] + "_" + str(index)] = {
                        "title": title, "content": content, "status": status,
                        "source": "ai_conversation_candidate", "evidence": evidence,
                        "project_scope": scope, "recorded_at": now,
                        "source_message_id": stored[-1 if status in ("proposed", "open") else -2]["id"],
                        "requires_confirmation": True,
                    }
                    changed = True
                if changed:
                    revision = memory.get("revision", 0)
                    memory["revision"] = (revision if type(revision) is int and revision >= 0 else 0) + 1
    cp.profile_json = json.dumps(profile, ensure_ascii=False)
    cp.updated_at = datetime.utcnow()
    db.add(cp)
    db.commit()
    return stored


def clear_conversation(db: Session, user_id: int) -> None:
    get_or_create(db, user_id)
    cp = db.query(CoachProfile).filter(CoachProfile.user_id == int(user_id)).with_for_update().one()
    profile = _parse_json(cp.profile_json)
    db.query(AlexConversationArchive).filter(AlexConversationArchive.user_id == int(user_id)).delete(synchronize_session=False)
    if MEMORY_KEY in profile:
        del profile[MEMORY_KEY]
        cp.profile_json = json.dumps(profile, ensure_ascii=False)
        cp.updated_at = datetime.utcnow()
        db.add(cp)
    db.commit()

# S3.C.4.7.D: bounded evidence, not inferred task completion.
def update_progress(previous: Any, message: str, answer: str, *, project_changed: bool = False, commercial: bool = False) -> List[Dict[str, str]]:
    records = []
    if not project_changed and isinstance(previous, list):
        for item in previous[-6:]:
            if isinstance(item, dict):
                request = _text(item.get("user_statement"), 240)
                response = _text(item.get("alex_excerpt"), 360)
                if request and response:
                    records.append({"user_statement": request, "alex_excerpt": response})
    if commercial:
        return records
    request = _text(message, MAX_USER_CHARS)
    response = _text(answer, MAX_ASSISTANT_CHARS)
    if request and response:
        def excerpt(value: str, limit: int) -> str:
            if len(value) <= limit:
                return value
            marker = " […] "
            head = (limit - len(marker)) // 2
            return value[:head] + marker + value[-(limit-len(marker)-head):]
        records.append({"user_statement": excerpt(request, 240), "alex_excerpt": excerpt(response, 360)})
    return records[-6:]


def active_messages(db: Session, user_id: int) -> List[Dict[str, str]]:
    cp = get_or_create(db, user_id)
    profile = _parse_json(cp.profile_json)
    messages = _valid_messages(profile)
    raw = profile.get(MEMORY_KEY)
    boundary = raw.get("project_start_id") if isinstance(raw, dict) else None
    if boundary:
        for index, item in enumerate(messages):
            if item["id"] == boundary:
                return messages[index:]
    # A boundary evicted from the bounded history precedes all remaining messages.
    return messages


def progress_context(db: Session, user_id: int, *, exclude_recent: bool = False) -> str:
    cp = get_or_create(db, user_id)
    raw = _parse_json(cp.profile_json).get(MEMORY_KEY)
    if not isinstance(raw, dict):
        return ""
    records = update_progress(raw.get("progress"), "", "")
    if exclude_recent:
        recent = _without_commercial_pairs(active_messages(db, user_id))[-MAX_CONTEXT_MESSAGES:]
        for index in range(len(recent)-1):
            if recent[index]["role"] == "user" and recent[index+1]["role"] == "assistant":
                pair = update_progress([], recent[index]["content"], recent[index+1]["content"])
                if pair:
                    records = [item for item in records if item != pair[0]]
    return json.dumps(records, ensure_ascii=False) if records else ""


def consolidated_acquis(project: Dict[str, Any], scope: str | None, conversation: Any = None) -> Dict[str, Any]:
    """Read-only scoped projection; preserve original evidence and conflicting statuses."""
    import re
    import unicodedata
    if not scope:
        return {}
    memory = project.get("business_memory_v4")
    memory = memory if isinstance(memory, dict) else {}
    groups = {}
    def add(kind, record):
        if not isinstance(record, dict) or record.get("project_scope") != scope:
            return
        title = _text(record.get("title"), 180)
        if not title:
            match = re.match(r"^(?:le |la |ce |cette |ton |ta )?(sommaire|plan|promesse|introduction|avatar|texte|chapitre|proposition)\b", _text(record.get("user_statement"), 1500), re.I)
            title = match.group(1) if match else ""
        if not title:
            return
        key = unicodedata.normalize("NFKD", title.casefold())
        key = "".join(c for c in key if not unicodedata.combining(c))
        key = re.sub(r"[^a-z0-9]+", " ", key).strip()
        if not key:
            return
        item = groups.setdefault((kind, key), {"kind": kind, "title": title, "observations": []})
        observation = {"status": record.get("status"), "content": _text(record.get("content") or record.get("proposal_text"), 4000),
                       "evidence": _text(record.get("evidence") or record.get("user_statement"), 600),
                       "recorded_at": _text(record.get("recorded_at"), 40), "source": record.get("source"),
                       "requires_confirmation": True}
        if observation not in item["observations"]:
            item["observations"].append(observation)
    for kind in ("deliverables", "decisions", "open_questions"):
        records = memory.get(kind)
        if isinstance(records, dict):
            for record in records.values():
                add(kind, record)
    # Recover only history whose stored identity and explicit boundary are known.
    if isinstance(conversation, dict):
        identity = conversation.get("active_project")
        boundary = conversation.get("project_start_id")
        if isinstance(identity, dict) and identity.get("_conversation_project_scope") == scope and identity.get("offerDescription") == project.get("offerDescription") and boundary:
            messages = _valid_messages({MEMORY_KEY: conversation})
            start = next((i for i, m in enumerate(messages) if m["id"] == boundary), None)
            if start is not None:
                messages = _without_commercial_pairs(messages[start:])
                for previous, current in zip(messages, messages[1:]):
                    if previous["role"] != "assistant" or current["role"] != "user":
                        continue
                    match = re.match(r"^(?:le |la |ce |cette |ton |ta )?(sommaire|plan|promesse|introduction|avatar|texte|chapitre|proposition)\s+(?:me convient|est valid[eé]e?|est bon(?:ne)?)(?=\s|[,.!]|$)(?!\s+pas\b)", current["content"], re.I)
                    if match:
                        add("deliverables", {"title": match.group(1), "project_scope": scope, "status": "accepted",
                            "proposal_text": previous["content"], "user_statement": current["content"],
                            "recorded_at": current["created_at"], "source": "recovered_conversation"})
    items = list(groups.values())
    for item in items:
        observations = sorted(item["observations"], key=lambda o: o["recorded_at"], reverse=True)
        item["observations"] = observations[:3]
        statuses = sorted({str(o["status"]) for o in observations})
        item["observed_statuses"] = statuses
        item["needs_confirmation"] = True
    items.sort(key=lambda item: item["observations"][0]["recorded_at"], reverse=True)
    return {"project_scope": scope, "items": items[:12], "note": "Observations non vérifiées. Confirmer les contradictions et ne pas déduire la finalisation du produit."}


def recover_scoped_acquis(profile: Dict[str, Any], trace: Dict[str, Any] | None = None, confirmed_legacy: Dict[str, Any] | None = None) -> int:
    """Persist explicit historical acceptances only within a proven project boundary."""
    import re
    trace = trace if trace is not None else {}
    trace.update({"stage": "identity", "pairs": 0, "accepted": 0, "rejections": []})
    project = profile.get("alex_business_project")
    snapshot = profile.get("coach_v2")
    context = snapshot.get("context") if isinstance(snapshot, dict) else None
    raw = profile.get(MEMORY_KEY)
    if not all(isinstance(v, dict) for v in (project, context, raw)):
        trace['stage'] = 'missing_profile_sections'
        return 0
    scope = context.get("startedAtISO")
    identity = raw.get("active_project")
    if not scope or not isinstance(identity, dict) or identity.get("_conversation_project_scope") != scope:
        trace['stage'] = 'scope_mismatch'
        return 0
    if identity.get("offerDescription") != context.get("offerDescription") or project.get("offerDescription") != identity.get("offerDescription"):
        trace['stage'] = 'offer_mismatch'
        trace['offer_matches_context'] = identity.get('offerDescription') == context.get('offerDescription')
        trace['offer_matches_project'] = project.get('offerDescription') == identity.get('offerDescription')
        return 0
    messages = _valid_messages(profile)
    boundary = raw.get("project_start_id")
    start = next((i for i, m in enumerate(messages) if boundary and m["id"] == boundary), None)
    trace['history_count'] = len(messages)
    trace['boundary_index'] = start
    if start is None:
        trace['stage'] = 'boundary_missing'
        return 0
    # Legacy messages before the boundary are not automatically attributable.
    # Expose only acceptance metadata, never their text, for a targeted review.
    trace['legacy_acceptance_candidates'] = []
    trace['project_scope'] = scope
    confirmed_pending = []
    for index in range(1, start):
        previous, current = messages[index - 1], messages[index]
        if previous['role'] != 'assistant' or current['role'] != 'user':
            continue
        match = re.fullmatch(r'(?:le |la |ce |cette |ton |ta )?(sommaire|plan|promesse|introduction|avatar|texte|chapitre|proposition)\s+(?:me convient|est valid[eé]e?|est bon(?:ne)?)(?:[.!]|\s*[,]?\s+(?:tu peux continuer|on peut continuer)[.!]?)?', current['content'].strip(), re.I)
        if match:
            trace['legacy_acceptance_candidates'].append({'index': index, 'title': match.group(1), 'source_message_id': current['id'], 'proposal_message_id': previous['id'], 'requires_project_confirmation': True})
            if isinstance(confirmed_legacy, dict) and confirmed_legacy.get('confirm_project') is True and confirmed_legacy.get('project_scope') == scope and confirmed_legacy.get('source_message_id') == current['id'] and confirmed_legacy.get('proposal_message_id') == previous['id']:
                if len(_without_commercial_pairs([previous, current])) != 2:
                    continue
                confirmed_pending.append((current['id'], {'title': match.group(1), 'status': 'accepted', 'source': 'recovered_conversation', 'project_scope': scope, 'user_statement': current['content'], 'proposal_text': previous['content'], 'proposal_message_id': previous['id'], 'source_message_id': current['id'], 'recorded_at': current['created_at'], 'requires_confirmation': True, 'project_attribution': 'explicit_user_confirmation'}))
    trace['scoped_count'] = len(messages[start:])
    messages = _without_commercial_pairs(messages[start:])
    trace['filtered_count'] = len(messages)
    trace['stage'] = 'selection'
    pending = list(confirmed_pending)
    for previous, current in zip(messages, messages[1:]):
        if previous["role"] != "assistant" or current["role"] != "user":
            continue
        trace["pairs"] += 1
        match = re.fullmatch(r"(?:le |la |ce |cette |ton |ta )?(sommaire|plan|promesse|introduction|avatar|texte|chapitre|proposition)\s+(?:me convient|est valid[eé]e?|est bon(?:ne)?)(?:[.!]|\s*[,]?\s+(?:tu peux continuer|on peut continuer)[.!]?)?", current["content"].strip(), re.I)
        if not match:
            trace['rejections'].append({'pair': trace['pairs'], 'reason': 'acceptance_pattern_mismatch', 'outline_phrase_present': 'sommaire me convient' in current['content'].casefold()})
            continue
        trace['accepted'] += 1
        pending.append((current["id"], {"title": match.group(1), "status": "accepted",
            "source": "recovered_conversation", "project_scope": scope,
            "user_statement": current["content"], "proposal_text": previous["content"],
            "proposal_message_id": previous["id"], "source_message_id": current["id"],
            "recorded_at": current["created_at"], "requires_confirmation": True}))
    if not pending:
        trace['stage'] = 'no_acceptance'
        return 0
    memory = project.setdefault("business_memory_v4", {})
    if not isinstance(memory, dict):
        trace['stage'] = 'invalid_memory'
        return 0
    records = memory.setdefault("deliverables", {})
    if not isinstance(records, dict):
        trace['stage'] = 'invalid_deliverables'
        return 0
    count = 0
    for key, record in pending:
        if key in records or any(isinstance(v, dict) and v.get("source_message_id") == key for v in records.values()):
            continue
        records[key] = record
        count += 1
    if count:
        revision = memory.get("revision")
        memory["revision"] = (revision if type(revision) is int and revision >= 0 else 0) + 1
    trace['stage'] = 'complete'
    trace['new_records'] = count
    trace['duplicates'] = len(pending) - count
    return count
