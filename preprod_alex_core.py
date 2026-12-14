"""D.4 TEST only: strict profile reads and additive, scoped acquisitions."""
import hashlib
import json
import re
from copy import deepcopy

MAX_PROFILE = 2 * 1024 * 1024
MAX_MESSAGE = 40000
SYNTHETIC = re.compile(r"lgd-r2-[a-f0-9]{32}@example\.invalid")
KINDS = {"deliverables", "decisions", "mission_results", "commercial_results"}
KEY = re.compile(r"[A-Za-z0-9_-]{1,80}")

class Refused(ValueError):
    pass

def owner(user):
    if (not isinstance(user, dict) or type(user.get("id")) is not int
            or user["id"] <= 0 or user.get("is_active") is not True
            or user.get("is_admin") is not False
            or not SYNTHETIC.fullmatch(str(user.get("email", "")))):
        raise Refused("identity")
    return user["id"]

def dump(value):
    try:
        raw = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if len(raw.encode("utf-8")) > MAX_PROFILE:
            raise Refused("size")
        return raw
    except (ValueError, TypeError, RecursionError, UnicodeError) as exc:
        raise Refused("invalid JSON") from None

def _pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise Refused("duplicate key")
        out[key] = value
    return out

def _constant(value):
    raise Refused("nonfinite JSON")

def parse(raw):
    try:
        if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_PROFILE:
            raise Refused("size")
        value = json.loads(raw, object_pairs_hook=_pairs, parse_constant=_constant)
        if not isinstance(value, dict):
            raise Refused("not an object")
        dump(value)
        return value
    except (ValueError, TypeError, RecursionError, UnicodeError):
        raise Refused("profile unavailable") from None

def revision(raw):
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()

def obj(value):
    if not isinstance(value, dict):
        raise Refused("invalid object")
    return value

def project_scope(profile):
    context = obj(obj(profile.get("coach_v2", {})).get("context", {}))
    scope = context.get("startedAtISO")
    if not isinstance(scope, str) or not scope.strip() or len(scope) > 100:
        raise Refused("project scope")
    return scope

def project_memory(profile):
    project = obj(profile.get("alex_business_project", {}))
    return obj(project.get("business_memory_v4", {}))

def acquisition(raw, expected, scope, kind, event_id, record):
    """Internal trusted producer only. No replacement, deletion or implicit migration."""
    profile = parse(raw)
    if revision(raw) != expected or project_scope(profile) != scope:
        raise Refused("stale revision or project")
    if kind not in KINDS or not isinstance(event_id, str) or not KEY.fullmatch(event_id):
        raise Refused("invalid acquisition")
    if not isinstance(record, dict) or record.get("scope") != scope:
        raise Refused("invalid acquisition scope")
    dump(record)
    project = obj(profile.get("alex_business_project"))
    memory = obj(project.get("business_memory_v4"))
    rev = memory.get("revision", 0)
    if type(rev) is not int or rev < 0:
        raise Refused("invalid memory revision")
    bucket = obj(memory.get(kind, {}))
    if event_id in bucket:
        if dump(bucket[event_id]) == dump(record):
            return raw
        raise Refused("immutable acquisition")
    next_profile = deepcopy(profile)
    next_memory = next_profile["alex_business_project"]["business_memory_v4"]
    next_memory.setdefault(kind, {})[event_id] = deepcopy(record)
    next_memory["revision"] = rev + 1
    return dump(next_profile)

def messages(profile):
    raw = obj(profile.get("alex_conversation_v1", {})).get("messages", [])
    if not isinstance(raw, list) or len(raw) > 20:
        raise Refused("invalid recent history")
    seen = set()
    result = []
    for item in raw:
        row = obj(item)
        ident, role, content, created = (row.get(k) for k in ("id", "role", "content", "created_at"))
        if (not isinstance(ident, str) or not KEY.fullmatch(ident) or ident in seen
                or role not in ("user", "assistant") or not isinstance(content, str)
                or not content.strip() or "\x00" in content or len(content) > MAX_MESSAGE
                or not isinstance(created, str) or not created or len(created) > 40):
            raise Refused("invalid archived message")
        seen.add(ident)
        result.append(dict(id=ident, role=role, content=content, created_at=created))
    return result
