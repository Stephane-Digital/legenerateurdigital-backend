"""Authenticated TEST wrappers for the existing Business handlers."""
from contextlib import contextmanager
import re
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy import event
from sqlalchemy.orm import Session

from preprod_r2_runtime import BUCKET, MAX_BYTES

SYNTHETIC = re.compile(r"lgd-r2-[a-f0-9]{32}@example\.invalid")
MAX_REQUEST = MAX_BYTES + 65536
ROUTES = {("GET","/business-assets"),("POST","/business-assets"),
          ("GET","/business-assets/{asset_id}/download"),
          ("DELETE","/business-assets/{asset_id}"),
          ("POST","/business-assets/{asset_id}/extract")}


class UploadLimit:
    """Bound the received bytes before FastAPI parses multipart. Inner to key guard."""
    def __init__(self, app):
        self.app=app

    async def __call__(self, scope, receive, send):
        if scope["type"]!="http" or scope["method"]!="POST" or scope["path"]!="/business-assets":
            return await self.app(scope,receive,send)
        lengths=[v for k,v in scope["headers"] if k==b"content-length"]
        if len(lengths)!=1 or not lengths[0].isdigit() or len(lengths[0])>10:
            return await JSONResponse({"detail":"TEST content length required"},status_code=411)(scope,receive,send)
        size=int(lengths[0])
        if size>MAX_REQUEST:
            return await JSONResponse({"detail":"TEST upload too large"},status_code=413)(scope,receive,send)
        data=bytearray()
        while True:
            msg=await receive()
            if msg["type"]!="http.request":
                return
            body=msg.get("body",b"")
            if len(data)+len(body)>size or len(data)+len(body)>MAX_REQUEST:
                return await JSONResponse({"detail":"TEST upload too large"},status_code=413)(scope,receive,send)
            data.extend(body)
            if not msg.get("more_body",False):
                break
        if len(data)!=size:
            return await JSONResponse({"detail":"TEST body length mismatch"},status_code=400)(scope,receive,send)
        delivered=False
        async def replay():
            nonlocal delivered
            if not delivered:
                delivered=True
                return {"type":"http.request","body":bytes(data),"more_body":False}
            return await receive()
        return await self.app(scope,replay,send)


def install(app,storage,engine):
    from routes import business_assets as assets
    from services.auth_service import get_current_user

    class BusinessSession(Session):
        pass

    @event.listens_for(BusinessSession,"after_begin")
    def scope_transaction(session,transaction,connection):
        # Every transaction, including after a handler commits; no pool leakage.
        connection.exec_driver_sql("SET LOCAL search_path TO pg_catalog, lgd_preprod_business, public")

    def scoped_db():
        with BusinessSession(bind=engine,autoflush=False,expire_on_commit=False) as db:
            yield db

    def synthetic(user=Depends(get_current_user)):
        # Identity from verified JWT and DB, never caller supplied email or uid.
        if not SYNTHETIC.fullmatch(str(user.get("email",""))):
            raise HTTPException(403,"TEST synthetic account required")
        return user

    @contextmanager
    def bound_storage():
        token=assets._preprod_storage.set((storage,BUCKET))
        try:
            yield
        finally:
            assets._preprod_storage.reset(token)

    router=APIRouter(prefix="/business-assets")
    @router.get("")
    def list_files(db=Depends(scoped_db),user=Depends(synthetic)):
        with bound_storage():
            return assets.list_assets(db=db,user=user)

    @router.post("",status_code=201)
    def upload(file:UploadFile=File(...),db=Depends(scoped_db),user=Depends(synthetic)):
        with bound_storage():
            return assets.upload_asset(file=file,db=db,user=user)

    @router.get("/{asset_id}/download")
    def download(asset_id:UUID,db=Depends(scoped_db),user=Depends(synthetic)):
        with bound_storage():
            return assets.download_asset(asset_id,db=db,user=user)

    @router.post("/{asset_id}/extract")
    def extract(asset_id:UUID,db=Depends(scoped_db),user=Depends(synthetic)):
        with bound_storage():
            return assets.extract_asset(asset_id,db=db,user=user)

    @router.delete("/{asset_id}")
    def delete(asset_id:UUID,db=Depends(scoped_db),user=Depends(synthetic)):
        with bound_storage():
            # A failed/ambiguous upload may have collided with an existing key.
            # Do not let a pending reservation delete an unverified object.
            row=assets.lookup(db,assets.owner(user),asset_id,True)
            if row["state"]=="pending":
                raise HTTPException(409,"TEST pending upload requires reconciliation")
            return assets.delete_asset(asset_id,db=db,user=user)

    if {(method,r.path) for r in router.routes for method in r.methods}!=ROUTES:
        raise RuntimeError("Unexpected TEST Business route inventory")
    app.include_router(router)
    app.add_middleware(UploadLimit)
