from __future__ import annotations

import json
import mimetypes
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from database import get_db
from routes.auth import get_current_user
from models.user_model import User

router = APIRouter(prefix="/library", tags=["Library"])

# ---------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------

UPLOADS_DIR = Path("uploads") / "library"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)


def _guess_kind(filename: str, mime: Optional[str]) -> str:
    name = (filename or "").lower()
    if name.startswith("lgd_preview__"):
        return "preview"
    if name.endswith(".json"):
        # drafts editor intelligent
        if "post" in name:
            return "lgd_post_v5"
        if "carrousel" in name:
            return "lgd_carrousel_v5"
        return "json"
    if name.endswith(".html") or (mime or "").startswith("text/html"):
        return "html"
    if (mime or "").startswith("image/") or any(name.endswith(ext) for ext in [".png", ".jpg", ".jpeg", ".webp", ".gif"]):
        return "image"
    if (mime or "").startswith("text/"):
        return "text"
    return "other"


def _abs_path_from_file_url(file_url: str) -> Path:
    # file_url is expected like "/uploads/library/xxx.ext" or "uploads/library/xxx.ext"
    p = file_url.lstrip("/")
    return Path(p)


def _safe_read_json(path: Path) -> Optional[Any]:
    try:
        raw = path.read_text(encoding="utf-8")
        return json.loads(raw)
    except Exception:
        return None


def _safe_json_loads(value: Any) -> Optional[Any]:
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            return json.loads(raw)
        except Exception:
            return None
    return None


def _current_user_id(current_user: Any) -> int:
    """
    Compat helper:
    - current_user may be a SQLAlchemy User object
    - or a dict returned by the current auth flow
    """
    if current_user is None:
        raise HTTPException(status_code=401, detail="Utilisateur non authentifié")

    if isinstance(current_user, dict):
        uid = current_user.get("id")
    else:
        uid = getattr(current_user, "id", None)

    try:
        uid = int(uid)
    except Exception:
        uid = None

    if not uid:
        raise HTTPException(status_code=401, detail="Utilisateur non authentifié")

    return uid


# ---------------------------------------------------------------------
# DB helpers (Render PROD safe)
# ---------------------------------------------------------------------

def _ensure_content_json_column(db: Session) -> None:
    """
    LGD PROD FIX — Render filesystem is ephemeral.
    Editor archives must survive restarts, so JSON drafts are also stored
    directly in PostgreSQL in library_items.content_json.

    Safe: IF NOT EXISTS, no destructive migration.
    """
    try:
        db.execute(text("ALTER TABLE library_items ADD COLUMN IF NOT EXISTS content_json TEXT"))
        db.commit()
    except Exception:
        db.rollback()
        # Do not crash the app during list routes if migration cannot run.
        # save/raw will still use legacy file mode when possible.
        pass


def _row_to_item(row: Any) -> Dict[str, Any]:
    # row mapping from SQLAlchemy text result
    item = {
        "id": int(row["id"]),
        "user_id": int(row["user_id"]),
        "title": row["title"],
        "description": row["description"],
        "file_url": row["file_url"],
        "created_at": row["created_at"].isoformat() if hasattr(row["created_at"], "isoformat") else str(row["created_at"]),
    }

    # computed urls (do NOT depend on /uploads being mounted)
    item["preview_url"] = f"/library/file/{item['id']}"
    item["download_url"] = f"/library/download/{item['id']}"
    item["raw_url"] = f"/library/raw/{item['id']}"

    # computed meta
    abs_path = _abs_path_from_file_url(item["file_url"])
    if abs_path.exists():
        item["size"] = abs_path.stat().st_size
        mime, _ = mimetypes.guess_type(str(abs_path))
        item["mime_type"] = mime or "application/octet-stream"
        item["filename"] = abs_path.name
        item["kind"] = _guess_kind(abs_path.name, item["mime_type"])
    else:
        item["size"] = None
        # If the item is a JSON archive stored in DB, keep it as JSON even if
        # the Render local file no longer exists.
        mime, _ = mimetypes.guess_type(str(item["file_url"]))
        item["mime_type"] = mime or "application/json" if str(item["file_url"]).lower().endswith(".json") else None
        item["filename"] = Path(str(item["file_url"]).lstrip("/")).name if item["file_url"] else None
        item["kind"] = _guess_kind(item["file_url"], item["mime_type"])

    return item


def _db_list_items(db: Session, user_id: int) -> List[Dict[str, Any]]:
    _ensure_content_json_column(db)
    q = text(
        "SELECT id, user_id, title, description, file_url, created_at "
        "FROM library_items WHERE user_id = :uid "
        "ORDER BY created_at DESC"
    )
    res = db.execute(q, {"uid": user_id}).mappings().all()
    return [_row_to_item(r) for r in res]


def _db_get_item(db: Session, user_id: int, item_id: int) -> Dict[str, Any]:
    _ensure_content_json_column(db)
    q = text(
        "SELECT id, user_id, title, description, file_url, created_at "
        "FROM library_items WHERE id = :id AND user_id = :uid"
    )
    row = db.execute(q, {"id": item_id, "uid": user_id}).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="Item not found")
    return _row_to_item(row)


def _db_get_content_json(db: Session, user_id: int, item_id: int) -> Optional[Any]:
    _ensure_content_json_column(db)
    try:
        row = db.execute(
            text("SELECT content_json FROM library_items WHERE id = :id AND user_id = :uid"),
            {"id": item_id, "uid": user_id},
        ).mappings().first()
        if not row:
            return None
        return _safe_json_loads(row.get("content_json"))
    except Exception:
        db.rollback()
        return None


def _db_insert_item(
    db: Session,
    user_id: int,
    title: str,
    description: Optional[str],
    file_url: str,
    content_json: Optional[Any] = None,
) -> Dict[str, Any]:
    _ensure_content_json_column(db)

    content_json_text = None
    if content_json is not None:
        content_json_text = json.dumps(content_json, ensure_ascii=False)

    q = text(
        "INSERT INTO library_items (user_id, title, description, file_url, content_json, created_at) "
        "VALUES (:user_id, :title, :description, :file_url, :content_json, :created_at) "
        "RETURNING id, user_id, title, description, file_url, created_at"
    )
    created_at = datetime.utcnow()

    try:
        row = db.execute(
            q,
            {
                "user_id": user_id,
                "title": title,
                "description": description,
                "file_url": file_url,
                "content_json": content_json_text,
                "created_at": created_at,
            },
        ).mappings().first()
        db.commit()
    except Exception:
        db.rollback()
        # Fallback if content_json column could not be created in a restricted DB.
        q_legacy = text(
            "INSERT INTO library_items (user_id, title, description, file_url, created_at) "
            "VALUES (:user_id, :title, :description, :file_url, :created_at) "
            "RETURNING id, user_id, title, description, file_url, created_at"
        )
        row = db.execute(
            q_legacy,
            {
                "user_id": user_id,
                "title": title,
                "description": description,
                "file_url": file_url,
                "created_at": created_at,
            },
        ).mappings().first()
        db.commit()

    if not row:
        raise HTTPException(status_code=500, detail="Insert failed")
    return _row_to_item(row)


def _db_delete_item(db: Session, user_id: int, item_id: int) -> Optional[Dict[str, Any]]:
    # fetch first
    try:
        item = _db_get_item(db, user_id, item_id)
    except HTTPException:
        return None

    q = text("DELETE FROM library_items WHERE id = :id AND user_id = :uid")
    db.execute(q, {"id": item_id, "uid": user_id})
    db.commit()
    return item


# ---------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------

@router.get("/list")
def list_library(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    user_id = _current_user_id(current_user)
    return _db_list_items(db, user_id)


# alias for older frontend calls
@router.get("/items")
def list_library_items(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    user_id = _current_user_id(current_user)
    return _db_list_items(db, user_id)


@router.get("")
def list_library_alias(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    user_id = _current_user_id(current_user)
    return _db_list_items(db, user_id)


@router.post("/upload")
async def upload_file(
    file: UploadFile = File(...),
    title: Optional[str] = Form(None),
    description: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    user_id = _current_user_id(current_user)

    if not file:
        raise HTTPException(status_code=400, detail="No file")

    # filename
    ext = ""
    if file.filename and "." in file.filename:
        ext = "." + file.filename.split(".")[-1].lower()

    # normalize extension from content-type if missing
    if not ext and file.content_type:
        guessed = mimetypes.guess_extension(file.content_type) or ""
        ext = guessed

    safe_title = title or (file.filename or "Fichier")

    import uuid
    token = uuid.uuid4().hex
    stored_name = f"{_guess_kind(file.filename or '', file.content_type)}__{token}{ext}"
    dest = UPLOADS_DIR / stored_name

    content = await file.read()
    dest.write_bytes(content)

    file_url = f"/uploads/library/{stored_name}"
    item = _db_insert_item(db, user_id, safe_title, description, file_url)
    return item


@router.post("/save-draft")
async def save_draft(
    payload: Dict[str, Any],
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Body example:
    {
      "kind": "lgd_post_v5" | "lgd_carrousel_v5",
      "title": "Post — Janvier",
      "data": {...}   // JSON to store
    }

    PROD Render safe:
    - writes JSON to local file as legacy compatibility
    - ALSO stores JSON in library_items.content_json so it survives redeploys/restarts
    """
    user_id = _current_user_id(current_user)

    kind = (payload.get("kind") or "json").strip()
    title = (payload.get("title") or f"Draft — {datetime.utcnow().strftime('%Y-%m-%d %H:%M')}").strip()
    data = payload.get("data")

    if data is None:
        raise HTTPException(status_code=400, detail="Missing data")

    if kind == "lgd_formaction_v1":
        if not isinstance(data, dict) or data.get("kind") != kind or not isinstance(data.get("content"), str):
            raise HTTPException(status_code=400, detail="Invalid deliverable")
        _ensure_content_json_column(db)
        rows = db.execute(text("SELECT id, user_id, title, description, file_url, created_at, content_json FROM library_items WHERE user_id = :uid AND file_url LIKE :pattern ORDER BY id DESC"), {"uid": user_id, "pattern": "/uploads/library/lgd_formaction_v1__%"}).mappings().all()
        for row in rows:
            previous = _safe_json_loads(row.get("content_json"))
            if isinstance(previous, dict) and all(previous.get(k) == data.get(k) for k in ("kind", "universeId", "skill", "content")):
                item = _row_to_item(row)
                db.commit()
                return item

    import uuid
    token = uuid.uuid4().hex
    stored_name = f"{kind}__{token}.json"
    dest = UPLOADS_DIR / stored_name

    # Legacy local write, best effort only.
    try:
        dest.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass

    file_url = f"/uploads/library/{stored_name}"
    item = _db_insert_item(db, user_id, title, None, file_url, content_json=data)
    return item


@router.post("")
async def save_draft_alias(
    payload: Dict[str, Any],
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await save_draft(payload=payload, db=db, current_user=current_user)


@router.post("/save-carrousel")
async def save_carrousel_legacy(
    payload: Dict[str, Any],
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Legacy endpoint used by the editor intelligent.
    It stores the given payload as JSON in DB first, with local file as best-effort compatibility.
    """
    user_id = _current_user_id(current_user)

    import uuid
    token = uuid.uuid4().hex
    stored_name = f"lgd_carrousel_v5__{token}.json"
    dest = UPLOADS_DIR / stored_name

    try:
        dest.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass

    file_url = f"/uploads/library/{stored_name}"
    title = f"Carrousel — {datetime.utcnow().strftime('%Y-%m-%d %H:%M')}"
    item = _db_insert_item(db, user_id, title, None, file_url, content_json=payload)
    return item


@router.get("/raw/{item_id}")
def get_raw(
    item_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    user_id = _current_user_id(current_user)

    # DB-first: Render filesystem is ephemeral.
    content_json = _db_get_content_json(db, user_id, item_id)
    if content_json is not None:
        return JSONResponse(content_json)

    item = _db_get_item(db, user_id, item_id)
    abs_path = _abs_path_from_file_url(item["file_url"])

    if not abs_path.exists():
        # Legacy archive whose local file has disappeared after Render restart.
        # Return a safe empty wrapper instead of crashing the frontend with 404 loops.
        return JSONResponse(
            {
                "kind": item.get("kind") or "legacy_missing_file",
                "payload": {},
                "missing_file": True,
                "id": item_id,
                "title": item.get("title"),
            }
        )

    mime, _ = mimetypes.guess_type(str(abs_path))
    mime = mime or "application/octet-stream"

    if abs_path.suffix.lower() == ".json":
        parsed = _safe_read_json(abs_path)
        if parsed is not None:
            return JSONResponse(parsed)
        # fallback
        return JSONResponse({"raw": abs_path.read_text(encoding="utf-8", errors="ignore")})

    if mime.startswith("text/") or abs_path.suffix.lower() in [".txt", ".md", ".csv", ".html"]:
        return JSONResponse({"raw": abs_path.read_text(encoding="utf-8", errors="ignore")})

    # binary: provide meta only
    return JSONResponse({"detail": "binary", "mime_type": mime, "size": abs_path.stat().st_size})


@router.get("/file/{item_id}")
def preview_file(
    item_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    user_id = _current_user_id(current_user)
    item = _db_get_item(db, user_id, item_id)
    abs_path = _abs_path_from_file_url(item["file_url"])
    if not abs_path.exists():
        raise HTTPException(status_code=404, detail="File not found")

    mime, _ = mimetypes.guess_type(str(abs_path))
    return FileResponse(path=str(abs_path), media_type=mime or "application/octet-stream")


@router.get("/download/{item_id}")
def download_file(
    item_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    user_id = _current_user_id(current_user)
    item = _db_get_item(db, user_id, item_id)
    abs_path = _abs_path_from_file_url(item["file_url"])
    if not abs_path.exists():
        raise HTTPException(status_code=404, detail="File not found")

    mime, _ = mimetypes.guess_type(str(abs_path))
    filename = item.get("filename") or abs_path.name
    return FileResponse(path=str(abs_path), media_type=mime or "application/octet-stream", filename=filename)


@router.delete("/{item_id}")
def delete_item(
    item_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    user_id = _current_user_id(current_user)
    item = _db_delete_item(db, user_id, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")

    # best-effort remove file
    try:
        abs_path = _abs_path_from_file_url(item["file_url"])
        if abs_path.exists():
            abs_path.unlink()
    except Exception:
        pass

    return {"ok": True}


@router.delete("/items/{item_id}")
def delete_item_alias(
    item_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return delete_item(item_id=item_id, db=db, current_user=current_user)


@router.patch("/formaction/{item_id}/title")
def rename_formaction(item_id: int, payload: Dict[str, Any], db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    user_id = _current_user_id(current_user)
    title = payload.get("title")
    if not isinstance(title, str) or not title.strip() or len(title.strip()) > 120:
        raise HTTPException(status_code=400, detail="Invalid title")
    row = db.execute(text("UPDATE library_items SET title = :title WHERE id = :id AND user_id = :uid AND file_url LIKE :pattern RETURNING id, user_id, title, description, file_url, created_at"), {"title": title.strip(), "id": item_id, "uid": user_id, "pattern": "/uploads/library/lgd_formaction_v1__%"}).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="Deliverable not found")
    item = _row_to_item(row)
    db.commit()
    return item
