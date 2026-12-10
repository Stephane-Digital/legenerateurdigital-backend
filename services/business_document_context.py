"""Read-only local selection. No provider calls, storage reads or profile writes."""
import re
import unicodedata
from sqlalchemy import text

MAX_CONTEXT = 2400
MAX_DOCUMENTS = 3
EXTRACTOR_VERSION = 1
STOP = set("avec dans pour sans cette cela quel quelle quels quelles comment pourquoi mon mes les des une est sont sur par que qui aux du de la le et un en je tu il nous vous leur plus".split())


def terms(value):
    normalized = unicodedata.normalize("NFKD", str(value)[:8000].lower())
    normalized = "".join(c for c in normalized if not unicodedata.combining(c))
    return set(re.findall(r"[a-z0-9]{3,}", normalized)) - STOP


def rank_documents(rows, query):
    wanted = terms(query)
    if not wanted:
        return []
    ranked = []
    for row in rows:
        result = row.get("result")
        if not isinstance(result, dict) or result.get("status") != "ready" or result.get("trust") != "untrusted_document":
            continue
        body = result.get("text")
        if not isinstance(body, str) or not body.strip():
            continue
        title = str(row["filename"])[:160]
        best = None
        for start in range(0, min(len(body), 100000), 600):
            excerpt = body[start:start+800]
            hits = wanted & terms(excerpt)
            title_hits = wanted & terms(title)
            if not hits and not title_hits:
                continue
            score = len(hits) + 2 * len(title_hits)
            if best is None or score > best[0]:
                best = (score, excerpt)
        if best:
            ranked.append((best[0], str(row["id"]), title, best[1]))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    selected = []
    remaining = MAX_CONTEXT
    for _, aid, title, excerpt in ranked[:MAX_DOCUMENTS]:
        excerpt = excerpt[:max(0, remaining - len(title))]
        if not excerpt:
            break
        selected.append({"asset_id": aid, "filename": title, "excerpt": excerpt,
                         "trust": "untrusted_document"})
        remaining -= len(title) + len(excerpt)
    return selected


def select_document_context(db, user_id, project_scope, query):
    """Caller supplies authenticated owner and authoritative server project scope."""
    if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0:
        return []
    if not isinstance(project_scope, str) or not project_scope or len(project_scope) > 100 or not terms(query):
        return []
    with db.begin_nested():
        rows = db.execute(text("""
            SELECT a.id, a.filename, m.result
            FROM business_assets a
            JOIN business_document_memory m ON m.asset_id = a.id
            WHERE a.user_id = :uid AND a.project_scope = :scope
              AND a.state = 'ready' AND m.source_sha256 = a.sha256
              AND m.extractor_version = :version
            ORDER BY a.created_at DESC, a.id
            LIMIT 200
        """), {"uid": user_id, "scope": project_scope,
                 "version": EXTRACTOR_VERSION}).mappings().all()
    return rank_documents(rows, query)
