"""Server-enforced Turnstile for new trial activations only.

No IP is sent in the optional Siteverify remoteip field. A local unique
receipt prevents concurrent reuse even before provider replay convergence.
"""
from __future__ import annotations

from contextvars import ContextVar
import hashlib
import logging
import os

import requests
from fastapi import HTTPException
from sqlalchemy import text

# Bound only inside the synthetic preproduction request, never via a client field.
_test_widget = ContextVar("lgd_test_widget", default=None)

log = logging.getLogger(__name__)
ACTION = "lgd_trial_activation"
SITEVERIFY = "https://challenges.cloudflare.com/turnstile/v0/siteverify"


def required_for_trial() -> bool:
    if _test_widget.get() is not None:
        return True
    mode = os.getenv("LGD_TRIAL_TURNSTILE_MODE", "off").strip().lower()
    if mode not in {"off", "required"}:
        raise HTTPException(503, detail="Vérification de sécurité indisponible.")
    return mode == "required"


def _configuration():
    widget = _test_widget.get()
    if widget is not None:
        return widget.site, widget.secret, {widget.hostname}
    sitekey = os.getenv("LGD_TRIAL_TURNSTILE_SITE_KEY", "").strip()
    secret = os.getenv("LGD_TRIAL_TURNSTILE_SECRET_KEY", "").strip()
    hosts = {h.strip().lower() for h in os.getenv("LGD_TRIAL_TURNSTILE_HOSTNAMES", "").split(",") if h.strip()}
    if not sitekey or not secret or not hosts or any("*" in h or "/" in h or ":" in h for h in hosts):
        log.warning("Trial Turnstile configuration incomplete")
        raise HTTPException(503, detail="Vérification de sécurité indisponible. Contactez le support LGD.")
    return sitekey, secret, hosts


def public_config(access_type: str) -> dict:
    if access_type != "trial" or not required_for_trial():
        return {"required": False}
    sitekey, _, _ = _configuration()
    return {"required": True, "site_key": sitekey, "action": ACTION}


def verify_and_reserve(db, token: str | None) -> None:
    _, secret, hosts = _configuration()
    if not isinstance(token, str) or not token.strip() or len(token) > 2048:
        raise HTTPException(400, detail="Valide la vérification de sécurité avant d’activer ton essai.")
    try:
        widget = _test_widget.get()
        if widget is not None:
            result = widget.validate(token)
        else:
            response = requests.post(SITEVERIFY, data={"secret": secret, "response": token},
                                     timeout=(3, 5), allow_redirects=False)
            if response.status_code != 200:
                raise requests.RequestException("Siteverify status")
            result = response.json()
        if not isinstance(result, dict):
            raise ValueError("Invalid Siteverify response")
    except (requests.RequestException, ValueError) as exc:
        log.warning("Trial Turnstile unavailable: %s", type(exc).__name__)
        raise HTTPException(503, detail="Vérification de sécurité temporairement indisponible. Réessaie.") from None
    errors = result.get("error-codes") or []
    if result.get("success") is not True:
        if isinstance(errors, list) and any(x in errors for x in ("internal-error", "invalid-input-secret", "missing-input-secret")):
            raise HTTPException(503, detail="Vérification de sécurité temporairement indisponible.")
        raise HTTPException(400, detail="Vérification de sécurité invalide ou expirée. Réessaie.")
    hostname = result.get("hostname")
    if not isinstance(hostname, str) or hostname.lower() not in hosts or result.get("action") != ACTION:
        raise HTTPException(400, detail="Vérification de sécurité incompatible. Réessaie.")

    # High-entropy provider token digest, never the token itself. This insert
    # belongs to the same transaction as account creation and quota allocation.
    key = hashlib.sha256(token.encode("utf-8")).hexdigest()
    inserted = db.execute(text("""
        INSERT INTO public.trial_shield_turnstile_receipts (token_key)
        VALUES (:key) ON CONFLICT (token_key) DO NOTHING RETURNING token_key
    """), {"key": key}).scalar_one_or_none()
    if inserted is None:
        raise HTTPException(400, detail="Vérification de sécurité déjà utilisée. Réessaie.")
