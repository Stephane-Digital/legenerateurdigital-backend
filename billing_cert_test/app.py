"""Standalone restricted HTTP runtime; the production app is never imported."""
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .config import EVENTS, load_config
from .intake import MAX_BODY, Reject, authenticate, parse
from .journal import Journal

PREFIX = "/webhooks/systemeio/b9-test"
HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


def response(payload, status=200):
    return JSONResponse(payload, status_code=status, headers=HEADERS)


def build_app(cfg, journal):
    app = FastAPI(title="LGD billing certification TEST (capture only)",
                  docs_url=None, redoc_url=None, openapi_url=None,
                  redirect_slashes=False)

    @app.get("/health")
    async def health():
        try:
            await run_in_threadpool(journal.health)
        except Exception:
            return response({"status": "unavailable", "environment": "test"}, 503)
        return response({"status": "ok", "environment": "test",
                         "runtime": "billing-cert-capture-v1",
                         "capture": cfg.mode, "rights": "disabled", "database": "verified"})

    @app.post(PREFIX + "/{kind}")
    async def receive(kind: str, request: Request):
        if kind not in EVENTS:
            return response({"status": "rejected"}, 404)
        if cfg.mode != "capture" or cfg.scope is None:
            return response({"status": "disabled"}, 503)
        try:
            media = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if media != "application/json":
                raise Reject(415)
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > MAX_BODY:
                    raise Reject(413)
                raw.extend(chunk)
            body, message, digest = authenticate(cfg.scope, kind, bytes(raw), request.headers)
            event = parse(cfg.scope, kind, body, message, digest)
            if event is None:
                return response({"status": "ignored", "mode": "capture-only"})
            outcome = await run_in_threadpool(journal.record, event)
            if outcome not in ("captured", "duplicate"):
                raise RuntimeError("Unexpected journal outcome.")
            return response({"status": outcome, "mode": "capture-only"})
        except Reject as exc:
            return response({"status": "review" if exc.status == 409 else "rejected"}, exc.status)
        except Exception:
            # No exception, raw payload, personal data or credentials in logs.
            return response({"status": "unavailable"}, 503)

    assert {(method, route.path) for route in app.routes for method in route.methods} == {
        ("GET", "/health"), ("POST", PREFIX + "/{kind}"),
    }
    return app


def create_app():
    # The deployed factory can NEVER choose the CI branch of load_config.
    cfg = load_config()
    journal = Journal(cfg)
    try:
        journal.health()
    except Exception:
        raise RuntimeError("Billing certification TEST startup refused.") from None
    return build_app(cfg, journal)
