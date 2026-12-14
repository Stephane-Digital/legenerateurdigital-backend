"""D.4 read-only HTTP surface and internal transactional preservation primitives."""
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import text
from preprod_alex_core import Refused, owner, parse, revision, project_scope, project_memory, messages, acquisition

PROFILE = "lgd_preprod_business.coach_profiles"
ARCHIVE = "lgd_preprod_alex.conversation_archive"
PAGE = 15

def _profile(conn,uid,lock=False):
    return conn.execute(text("SELECT profile_json FROM "+PROFILE+" WHERE user_id=:uid"+(" FOR UPDATE" if lock else "")),{"uid":uid}).scalar_one_or_none()

def _read(conn,uid):
    raw = _profile(conn,uid)
    profile = parse(raw) if raw is not None else {}
    return {"user_id":uid,"profile_exists":raw is not None,
            "revision":revision(raw) if raw is not None else None,
            "memory":project_memory(profile),
            "recent_messages":messages(profile)}

def archive_persisted(conn,user,expected):
    """Trusted internal caller in one transaction. Never invoked by GET or browser."""
    uid = owner(user)
    raw = _profile(conn,uid,True)
    if raw is None or revision(raw)!=expected:
        raise Refused("stale archive snapshot")
    rows = messages(parse(raw))
    for row in rows:
        params = dict(row,uid=uid)
        conn.execute(text("INSERT INTO "+ARCHIVE+" (user_id,message_id,role,content,created_at) VALUES (:uid,:id,:role,:content,:created_at) ON CONFLICT (user_id,message_id) DO NOTHING"),params)
        existing = conn.execute(text("SELECT role,content,created_at FROM "+ARCHIVE+" WHERE user_id=:uid AND message_id=:id"),params).one()
        if tuple(existing)!=(row["role"],row["content"],row["created_at"]):
            raise Refused("archive message conflict")
    return len(rows)

def append_acquisition(conn,user,expected,scope,kind,event_id,record):
    """Trusted internal caller owns transaction and must roll back on Refused."""
    uid = owner(user)
    raw = _profile(conn,uid,True)
    if raw is None:
        raise Refused("missing profile")
    next_raw = acquisition(raw,expected,scope,kind,event_id,record)
    if next_raw != raw:
        changed = conn.execute(text("UPDATE "+PROFILE+" SET profile_json=:next,updated_at=now() WHERE user_id=:uid AND profile_json=:old"),dict(next=next_raw,uid=uid,old=raw))
        if changed.rowcount != 1:
            raise Refused("concurrent write")
    return revision(next_raw)

def install(app,engine):
    from services.auth_service import get_current_user
    router = APIRouter(prefix="/coach")
    def identity(user=Depends(get_current_user)):
        try:
            return owner(user)
        except Refused:
            raise HTTPException(403,"TEST synthetic account required") from None
    def read_only(request,uid,fn):
        if request.url.query:
            raise HTTPException(400,"TEST query refused")
        try:
            with engine.begin() as conn:
                conn.execute(text("SET TRANSACTION READ ONLY"))
                return fn(conn,uid)
        except Refused:
            raise HTTPException(409,"Mémoire indisponible, aucune modification effectuée.") from None
    @router.get("/memory-v4")
    def memory(request:Request,uid=Depends(identity)):
        return read_only(request,uid,_read)
    def archive(conn,uid,before):
        rows = conn.execute(text("SELECT seq,message_id AS id,role,content,created_at FROM "+ARCHIVE+
            " WHERE user_id=:uid"+(" AND seq<:before" if before is not None else "")+
            " ORDER BY seq DESC LIMIT :limit"),dict(uid=uid,before=before,limit=PAGE+1)).mappings().all()
        items = [dict(x) for x in rows[:PAGE]]
        # Cursor is scoped by owner query. Decimal strings avoid JS bigint rounding.
        cursor = str(items[-1]["seq"]) if len(rows)>PAGE else None
        for item in items:
            item["seq"]=str(item["seq"])
        return {"user_id":uid,"items":items,"next_before":cursor}
    @router.get("/conversation/archive")
    def latest(request:Request,uid=Depends(identity)):
        return read_only(request,uid,lambda c,u:archive(c,u,None))
    @router.get("/conversation/archive/before/{cursor}")
    def earlier(cursor:str,request:Request,uid=Depends(identity)):
        if not cursor.isascii() or not cursor.isdecimal() or len(cursor)>19 or not 1<=int(cursor)<=9223372036854775807:
            raise HTTPException(400,"TEST cursor refused")
        return read_only(request,uid,lambda c,u:archive(c,u,int(cursor)))
    app.include_router(router)
