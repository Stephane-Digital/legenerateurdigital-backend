"""Private Business assets, independent of legacy library."""
from contextvars import ContextVar
import hashlib
import json
import logging
from uuid import UUID, uuid4
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import Response
from sqlalchemy import text
from sqlalchemy.orm import Session

from database import get_db
from routes.auth import get_current_user
from services.business_storage import _client, asset_key
from services.coach_profile_service import read_profile

router = APIRouter(prefix="/business-assets", tags=["Business assets"])
log = logging.getLogger("uvicorn.error")
MAX_FILE = 10 * 1024 * 1024
MAX_ACCOUNT = 100 * 1024 * 1024
MAX_COUNT = 200
EXTRACTOR_VERSION = 1
FIELDS = "id, project_scope, filename, size_bytes, sha256, state, created_at"

# Only the separately guarded TEST wrapper sets this context; never HTTP input.
_preprod_storage = ContextVar("business_assets_preprod_storage", default=None)


def storage_client():
    bound = _preprod_storage.get()
    return bound if bound is not None else _client()


def owner(user):
    try:
        uid = int(user.get("id") if isinstance(user, dict) else user.id)
        if uid > 0:
            return uid
    except (AttributeError, TypeError, ValueError):
        pass
    raise HTTPException(401, "Utilisateur non authentifié")


def schema(db):
    if _preprod_storage.get() is not None:
        # Hosted TEST schema is installed/verified explicitly; no lazy DDL.
        return
    db.execute(text("SELECT pg_advisory_xact_lock(731032, 0)"))
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS business_assets (
            id UUID PRIMARY KEY, user_id BIGINT NOT NULL,
            project_scope TEXT NOT NULL, filename TEXT NOT NULL,
            size_bytes BIGINT NOT NULL CHECK (size_bytes > 0),
            sha256 TEXT NOT NULL, state TEXT NOT NULL
                CHECK (state IN ('pending','ready','deleting')),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """))
    db.execute(text("CREATE INDEX IF NOT EXISTS ix_business_assets_owner ON business_assets (user_id, created_at)"))
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS business_document_memory (
            asset_id UUID PRIMARY KEY REFERENCES business_assets(id) ON DELETE CASCADE,
            source_sha256 TEXT NOT NULL,
            extractor_version INTEGER NOT NULL,
            result JSONB NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """))
    db.commit()


def lock(db, uid):
    db.execute(text("SELECT pg_advisory_xact_lock(731032, :uid)"), {"uid": uid})


def lookup(db, uid, aid, for_update=False):
    row = db.execute(text(
        "SELECT " + FIELDS + " FROM business_assets WHERE user_id=:uid AND id=:id"
        + (" FOR UPDATE" if for_update else "")
    ), {"uid": uid, "id": str(aid)}).mappings().first()
    if not row:
        raise HTTPException(404, "Fichier introuvable")
    return dict(row)


def public(row):
    return {**row, "id": str(row["id"])}


def unavailable(db, exc):
    db.rollback()
    log.warning("LGD_BUSINESS_ASSET_FAILURE type=%s", type(exc).__name__)
    raise HTTPException(503, "Stockage temporairement indisponible") from None


@router.get("")
def list_assets(db: Session = Depends(get_db), user=Depends(get_current_user)):
    uid = owner(user)
    schema(db)
    rows = db.execute(text("SELECT " + FIELDS +
        " FROM business_assets WHERE user_id=:uid ORDER BY created_at DESC, id"),
        {"uid": uid}).mappings().all()
    return {"items": [public(dict(row)) for row in rows],
            "used_bytes": sum(row["size_bytes"] for row in rows),
            "limit_bytes": MAX_ACCOUNT, "max_file_bytes": MAX_FILE,
            "max_files": MAX_COUNT}


@router.post("", status_code=201)
def upload_asset(file: UploadFile = File(...), db: Session = Depends(get_db),
                 user=Depends(get_current_user)):
    uid = owner(user)
    filename = (file.filename or "").replace(chr(92), "/").split("/")[-1].strip()
    if not filename or len(filename) > 200 or any(ord(c) < 32 or ord(c) == 127 for c in filename):
        raise HTTPException(422, "Nom de fichier invalide")
    try:
        payload = file.file.read(MAX_FILE + 1)
    finally:
        file.file.close()
    if not payload:
        raise HTTPException(422, "Fichier vide")
    if len(payload) > MAX_FILE:
        raise HTTPException(413, "Fichier trop volumineux")
    profile = read_profile(db, uid)
    scope = ((profile.get("coach_v2") or {}).get("context") or {}).get("startedAtISO")
    if not isinstance(scope, str) or not scope or len(scope) > 100:
        raise HTTPException(409, "Projet Business non renseigné")
    schema(db)
    aid = uuid4()
    digest = hashlib.sha256(payload).hexdigest()
    try:
        client, bucket = storage_client()
        lock(db, uid)
        count, used = db.execute(text("SELECT count(*), coalesce(sum(size_bytes),0) FROM business_assets WHERE user_id=:uid"), {"uid": uid}).one()
        if count >= MAX_COUNT or used + len(payload) > MAX_ACCOUNT:
            raise HTTPException(409, "Limite de stockage atteinte")
        db.execute(text("""
            INSERT INTO business_assets (id,user_id,project_scope,filename,size_bytes,sha256,state)
            VALUES (:id,:uid,:scope,:filename,:size,:digest,'pending')
        """), {"id": str(aid), "uid": uid, "scope": scope, "filename": filename,
               "size": len(payload), "digest": digest})
        db.commit()
        # Durable reservation before R2; row lock prevents concurrent deletion.
        row = lookup(db, uid, aid, True)
        if row["state"] != "pending":
            raise HTTPException(409, "Import interrompu")
        client.put_object(Bucket=bucket, Key=asset_key(uid, aid), Body=payload,
                          ContentType="application/octet-stream")
        db.execute(text("UPDATE business_assets SET state='ready' WHERE id=:id AND user_id=:uid"),
                   {"id": str(aid), "uid": uid})
        row = lookup(db, uid, aid)
        db.commit()
        return public(row)
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        unavailable(db, exc)


@router.get("/{asset_id}/download")
def download_asset(asset_id: UUID, db: Session = Depends(get_db),
                   user=Depends(get_current_user)):
    uid = owner(user)
    schema(db)
    row = lookup(db, uid, asset_id, True)
    if row["state"] != "ready":
        raise HTTPException(409, "Fichier indisponible")
    try:
        client, bucket = storage_client()
        obj = client.get_object(Bucket=bucket, Key=asset_key(uid, asset_id))
        body = obj["Body"]
        try:
            payload = body.read(MAX_FILE + 1)
        finally:
            body.close()
        if len(payload) != row["size_bytes"] or hashlib.sha256(payload).hexdigest() != row["sha256"]:
            raise RuntimeError("Integrity check failed")
        db.commit()
    except Exception as exc:
        unavailable(db, exc)
    return Response(payload, media_type="application/octet-stream", headers={
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(row["filename"], safe=""),
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@router.delete("/{asset_id}")
def delete_asset(asset_id: UUID, db: Session = Depends(get_db),
                 user=Depends(get_current_user)):
    uid = owner(user)
    schema(db)
    lookup(db, uid, asset_id, True)
    try:
        db.execute(text("UPDATE business_assets SET state='deleting' WHERE id=:id AND user_id=:uid"),
                   {"id": str(asset_id), "uid": uid})
        db.execute(text("DELETE FROM business_document_memory WHERE asset_id=:id"),
                   {"id": str(asset_id)})
        db.commit()
        lookup(db, uid, asset_id, True)
        client, bucket = storage_client()
        client.delete_object(Bucket=bucket, Key=asset_key(uid, asset_id))
        db.execute(text("DELETE FROM business_assets WHERE id=:id AND user_id=:uid"),
                   {"id": str(asset_id), "uid": uid})
        db.commit()
        return {"ok": True}
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        unavailable(db, exc)


@router.post("/{asset_id}/extract")
def extract_asset(asset_id: UUID, db: Session = Depends(get_db),
                  user=Depends(get_current_user)):
    from services.business_document_extraction import extract_document, ExtractionError
    uid = owner(user)
    schema(db)
    profile = read_profile(db, uid)
    scope = ((profile.get("coach_v2") or {}).get("context") or {}).get("startedAtISO")
    row = lookup(db, uid, asset_id, True)
    if not scope or row["project_scope"] != scope:
        raise HTTPException(404, "Fichier introuvable")
    if row["state"] != "ready":
        raise HTTPException(409, "Fichier indisponible")
    cached = db.execute(text("""
        SELECT m.result FROM business_document_memory m
        JOIN business_assets a ON a.id=m.asset_id
        WHERE a.id=:id AND a.user_id=:uid AND a.project_scope=:scope
          AND a.state='ready' AND m.source_sha256=a.sha256
          AND m.extractor_version=:version
    """), {"id": str(asset_id), "uid": uid, "scope": scope,
           "version": EXTRACTOR_VERSION}).scalar_one_or_none()
    if cached is not None:
        db.commit()
        from fastapi.responses import JSONResponse
        return JSONResponse({**cached, "asset_id": str(asset_id), "sha256": row["sha256"],
                             "memory_hit": True},
                            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})
    try:
        client, bucket = storage_client()
        body = client.get_object(Bucket=bucket, Key=asset_key(uid, asset_id))["Body"]
        try:
            payload = body.read(MAX_FILE + 1)
        finally:
            body.close()
        if len(payload) != row["size_bytes"] or hashlib.sha256(payload).hexdigest() != row["sha256"]:
            raise RuntimeError("Integrity check failed")
    except Exception as exc:
        unavailable(db, exc)
    try:
        result = extract_document(row["filename"], payload)
    except ExtractionError as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from None
    db.execute(text("""
        INSERT INTO business_document_memory (asset_id,source_sha256,extractor_version,result)
        VALUES (:id,:digest,:version,CAST(:result AS JSONB))
        ON CONFLICT (asset_id) DO UPDATE SET source_sha256=EXCLUDED.source_sha256,
            extractor_version=EXCLUDED.extractor_version, result=EXCLUDED.result,
            created_at=now()
    """), {"id": str(asset_id), "digest": row["sha256"], "version": EXTRACTOR_VERSION,
           "result": json.dumps(result, ensure_ascii=True)})
    db.commit()
    from fastapi.responses import JSONResponse
    return JSONResponse({**result, "asset_id": str(asset_id), "sha256": row["sha256"],
                         "memory_hit": False},
                        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})
