"""A.8 internal Twilio Verify adapter. No public route or automatic caller.

Only the budgeted orchestration service may invoke the private provider methods.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import os
import re

import requests
from fastapi import HTTPException


BASE = "https://verify.twilio.com/v2/Services"
_SID = re.compile(r"VE[0-9a-fA-F]{32}")


@dataclass(frozen=True)
class VerifyConfig:
    service_sid: str
    api_key: str
    api_secret: str = field(repr=False)
    daily_limit: int


def live_config() -> VerifyConfig:
    # Two independent opt-ins; no credential lookup or network in the default mode.
    if (os.getenv("LGD_TRIAL_SMS_MODE", "off").strip().lower() != "live"
            or os.getenv("LGD_TRIAL_SMS_ALLOW_PAID", "false").strip().lower() != "true"):
        raise HTTPException(503, detail="Vérification SMS désactivée.")
    service = os.getenv("LGD_TRIAL_SMS_SERVICE_SID", "").strip()
    key = os.getenv("LGD_TRIAL_SMS_API_KEY_SID", "").strip()
    secret = os.getenv("LGD_TRIAL_SMS_API_KEY_SECRET", "").strip()
    raw_limit = os.getenv("LGD_TRIAL_SMS_DAILY_SEND_LIMIT", "").strip()
    if (not re.fullmatch(r"VA[0-9a-fA-F]{32}", service)
            or not re.fullmatch(r"SK[0-9a-fA-F]{32}", key) or not secret
            or not re.fullmatch(r"[0-9]{1,2}", raw_limit) or not 1 <= int(raw_limit) <= 50):
        raise HTTPException(503, detail="Vérification SMS non configurée.")
    return VerifyConfig(service, key, secret, int(raw_limit))


def _post(config: VerifyConfig, endpoint: str, data: dict) -> dict:
    try:
        response = requests.post(f"{BASE}/{config.service_sid}/{endpoint}",
                                 auth=(config.api_key, config.api_secret), data=data,
                                 timeout=(3, 5), allow_redirects=False)
        if response.status_code == 429:
            raise HTTPException(429, detail="Limite de vérification SMS atteinte.")
        if response.status_code in (400, 404):
            raise HTTPException(400, detail="Vérification SMS invalide ou expirée.")
        if response.status_code not in (200, 201):
            raise HTTPException(503, detail="Vérification SMS indisponible.")
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError("Invalid response")
        return result
    except (requests.RequestException, ValueError):
        # Never log payload, credentials, recipient or provider error body.
        raise HTTPException(503, detail="Vérification SMS temporairement indisponible.") from None


def _start(config: VerifyConfig, phone: str) -> str:
    result = _post(config, "Verifications", {"To": phone, "Channel": "sms"})
    sid = result.get("sid")
    if (not isinstance(sid, str) or not _SID.fullmatch(sid)
            or result.get("service_sid") != config.service_sid
            or result.get("to") != phone or result.get("status") != "pending"):
        raise HTTPException(503, detail="Réponse de vérification SMS incompatible.")
    return sid


def _check(config: VerifyConfig, phone: str, sid: str, code: str) -> bool:
    if not isinstance(sid, str) or not _SID.fullmatch(sid):
        raise HTTPException(400, detail="Vérification SMS invalide.")
    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code):
        raise HTTPException(400, detail="Code SMS invalide.")
    result = _post(config, "VerificationCheck", {"VerificationSid": sid, "Code": code})
    if (result.get("sid") != sid or result.get("service_sid") != config.service_sid
            or result.get("to") != phone):
        raise HTTPException(503, detail="Réponse de vérification SMS incompatible.")
    return result.get("status") == "approved" and result.get("valid") is True
