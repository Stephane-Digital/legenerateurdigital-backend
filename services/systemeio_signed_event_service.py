"""A.9.3 A — authenticated native Systeme.io event intake, capture only.

The provider signs the normalized JSON body, not the event header. Each
event kind must use its own independently generated webhook secret and URL.
This module must not allocate entitlements, send email, or reset quotas.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
import re
from urllib.parse import urlsplit

from fastapi import HTTPException
from sqlalchemy import text

EVENTS = {
    "trial": "CONTACT_OPT_IN",
    "sale": "SALE_NEW",
    "payment": "SUBSCRIPTION_PAYMENT_SUCCESSFUL",
    "cancel": "SALE_CANCELED",
    "failure": "SUBSCRIPTION_PAYMENT_FAILED",
}
MAX_BODY = 262144
ID_MAX = 2**63 - 1
PRICES = {"essentiel": 2900, "pro": 6700, "ultime": 9700}


def fail(code=400):
    raise HTTPException(code, detail="Notification Systeme.io invalide." if code == 400
                        else "Notification Systeme.io non autorisée." if code == 401
                        else "Réception Systeme.io indisponible.")


def _unique_pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("Duplicate JSON key")
        out[key] = value
    return out


def _invalid_constant(_):
    raise ValueError("Non-finite JSON number")


def normalized_payload(raw: bytes) -> tuple[dict, bytes]:
    if not raw or len(raw) > MAX_BODY:
        fail(400)
    try:
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs,
                          parse_constant=_invalid_constant)
        if not isinstance(body, dict):
            raise ValueError("JSON object required")
        normalized = json.dumps(body, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
        # Native Systeme.io documents compact JSON with Unicode and slash escaping.
        return body, normalized.replace("/", "\\/").encode("ascii")
    except (ValueError, UnicodeError, RecursionError, OverflowError):
        fail(400)


def _secret(kind: str) -> bytes:
    if os.getenv("LGD_SIO_V2_MODE", "off").strip().lower() != "capture":
        fail(503)
    configured = {k: os.getenv("LGD_SIO_V2_SECRET_" + k.upper(), "").encode("utf-8")
                  for k in EVENTS}
    present = [v for v in configured.values() if v]
    if (len(configured[kind]) < 32 or any(len(v) < 32 for v in present)
            or len(set(present)) != len(present)):
        fail(503)
    return configured[kind]


def authenticate(kind: str, raw: bytes, headers) -> tuple[dict, str, str]:
    if kind not in EVENTS:
        raise HTTPException(404, detail="Notification inconnue.")
    secret = _secret(kind)
    signature = headers.get("x-webhook-signature", "")
    if not isinstance(signature, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", signature):
        fail(401)
    if headers.get("x-webhook-event") != EVENTS[kind]:
        fail(401)
    if headers.get("x-webhook-schema-version") != "1":
        fail(400)
    message_id = headers.get("x-webhook-message-id", "")
    if not isinstance(message_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", message_id):
        fail(400)
    body, normalized = normalized_payload(raw)
    expected = hmac.new(secret, normalized, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature.lower()):
        fail(401)
    return body, message_id, hashlib.sha256(normalized).hexdigest()


def _id(value):
    if type(value) is not int or not 1 <= value <= ID_MAX:
        fail()
    return value


def _object(value):
    if not isinstance(value, dict):
        fail()
    return value


def _email(value):
    if (not isinstance(value, str) or not 3 <= len(value) <= 254
            or value.count("@") != 1 or any(c.isspace() or ord(c) < 32 for c in value)):
        fail()
    local, domain = value.split("@")
    if not local or not domain or "." not in domain:
        fail()
    return value.lower()


def _identity(email):
    key = os.getenv("LGD_SIO_V2_IDENTITY_SECRET", "").encode("utf-8")
    if len(key) < 32 or key in [os.getenv("LGD_SIO_V2_SECRET_" + k.upper(), "").encode("utf-8") for k in EVENTS]:
        fail(503)
    return hmac.new(key, ("lgd:sio:v2:email:" + email).encode("utf-8"), hashlib.sha256).hexdigest()


def _url_scope(value):
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.port is not None or parsed.fragment):
            return None
        return parsed.hostname.lower(), parsed.path.rstrip("/") or "/"
    except ValueError:
        return None


def _trial_source_allowed(value):
    sources = [v.strip() for v in os.getenv("LGD_SIO_V2_TRIAL_URLS", "").split(",") if v.strip()]
    allowed = {_url_scope(v) for v in sources}
    if not allowed or None in allowed:
        fail(503)
    return _url_scope(value) in allowed


def _plan_map():
    try:
        result = json.loads(os.getenv("LGD_SIO_V2_PLAN_IDS", "{}"), object_pairs_hook=_unique_pairs)
        if not isinstance(result, dict) or not result:
            raise ValueError("No price plans")
        parsed = {}
        for key, plan in result.items():
            if not isinstance(plan, str) or plan not in PRICES or not re.fullmatch(r"[1-9][0-9]{0,18}", key):
                raise ValueError("Invalid price plan")
            parsed[_id(int(key))] = plan
        return parsed
    except (ValueError, TypeError, HTTPException):
        fail(503)


def _known_plan(value, mapping):
    price = _object(value)
    price_id = _id(price.get("id"))
    plan = mapping.get(price_id)
    if plan is None:
        return None
    recurring = _object(price.get("recurringOptions"))
    # Scope only current LGD monthly products, never historical trial offers
    # or installment plans. Actual payment amount is handled separately.
    if (price.get("type") != "subscription"
            or str(price.get("currency", "")).lower() != "eur"
            or type(price.get("amount")) is not int or price["amount"] != PRICES[plan]
            or recurring.get("interval") != "month"
            or type(recurring.get("intervalCount")) is not int or recurring["intervalCount"] != 1
            or type(recurring.get("trialPeriod")) is not int or recurring["trialPeriod"] != 0
            or "limitOfPayments" not in recurring or recurring["limitOfPayments"] is not None):
        raise HTTPException(409, detail="Plan LGD à vérifier.")
    return price_id, plan


def _timestamp(value):
    if not isinstance(value, str) or len(value) > 64:
        fail()
    try:
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if date.tzinfo is None or date.utcoffset() is None:
            raise ValueError("Time zone required")
        return date.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        fail()


@dataclass(frozen=True)
class Event:
    kind: str
    business_key: str
    disposition: str
    subject_key: str
    customer_id: int | None = None
    contact_id: int | None = None
    order_id: int | None = None
    order_item_id: int | None = None
    price_plan_id: int | None = None
    plan: str | None = None
    subscription_id: int | None = None
    payment_id: int | None = None
    paid_at: datetime | None = None
    amount_total: int | None = None


def parse_event(kind: str, body: dict, digest: str) -> Event | None:
    if kind == "trial":
        contact = _object(body.get("contact"))
        if not _trial_source_allowed(contact.get("sourceURL")):
            return None
        contact_id = _id(contact.get("id"))
        return Event(kind, f"contact:{contact_id}", "trial_candidate",
                     _identity(_email(contact.get("email"))), contact_id=contact_id)

    mapping = _plan_map()
    if kind in {"sale", "cancel"}:
        price = _known_plan(body.get("pricePlan"), mapping)
        if price is None:
            return None
        step = body.get("funnelStep")
        expected = os.getenv("LGD_SIO_V2_SALE_STEP_ID", "").strip()
        if not re.fullmatch(r"[1-9][0-9]{0,18}", expected):
            fail(503)
        if not isinstance(step, dict) or step.get("id") != int(expected):
            return None
        customer = _object(body.get("customer"))
        item_id = _id(_object(body.get("orderItem")).get("id"))
        order_id = _id(_object(body.get("order")).get("id"))
        price_id, plan = price
        return Event(kind, f"item:{item_id}", "sale_notice" if kind == "sale" else "cancel_candidate",
                     _identity(_email(customer.get("email"))), customer_id=_id(customer.get("id")),
                     order_id=order_id, order_item_id=item_id, price_plan_id=price_id, plan=plan)

    items = body.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        fail()
    relevant = []
    for item in items:
        item = _object(item)
        known = _known_plan(item.get("pricePlan"), mapping)
        if known:
            relevant.append((item, known))
    if not relevant:
        return None
    # A payment amount is for the whole purchase, not each item.
    # Ambiguous multi-item payments must not automatically renew LGD.
    if len(items) != 1 or len(relevant) != 1:
        raise HTTPException(409, detail="Paiement multi-article à vérifier.")
    item, (price_id, plan) = relevant[0]
    customer = _object(body.get("customer"))
    subscription_id = _id(body.get("subscriptionId"))
    common = dict(subject_key=_identity(_email(customer.get("email"))),
                  customer_id=_id(customer.get("id")), order_id=_id(item.get("orderId")),
                  order_item_id=_id(item.get("orderItemId")), price_plan_id=price_id,
                  plan=plan, subscription_id=subscription_id)
    if kind == "failure":
        # Identical failure bodies cannot identify separate payment attempts.
        return Event(kind, "body:" + digest, "failure_notice", **common)
    payment = _object(body.get("payment"))
    payment_id = _id(payment.get("id"))
    amount = _object(payment.get("amount"))
    total = _id(amount.get("total"))
    if str(amount.get("currency", "")).lower() != "eur":
        raise HTTPException(409, detail="Devise de paiement à vérifier.")
    paid_at = _timestamp(payment.get("paidAt"))
    return Event(kind, f"payment:{payment_id}", "payment_candidate",
                 payment_id=payment_id, paid_at=paid_at, amount_total=total, **common)


def lock_order_item(db, order_item_id: int) -> None:
    # Separate two-integer advisory namespace from Trial Shield bigint locks.
    # Hash collisions only serialize unrelated items; no authorization by hash.
    db.execute(text("SELECT pg_advisory_xact_lock(81093, hashtext(:item))"),
               {"item": str(order_item_id)})


def record_event(db, event: Event, message_id: str, digest: str) -> str:
    """Atomic capture; neither a receipt nor a candidate grants any quota."""
    if event.order_item_id is not None:
        lock_order_item(db, event.order_item_id)
    params = dict(vars(event), message_id=message_id, body_digest=digest)
    inserted = db.execute(text("""
        INSERT INTO public.lgd_sio_signed_events
          (kind,business_key,disposition,subject_key,customer_id,contact_id,
           order_id,order_item_id,price_plan_id,plan,subscription_id,payment_id,
           paid_at,amount_total,message_id,body_digest)
        VALUES (:kind,:business_key,:disposition,:subject_key,:customer_id,:contact_id,
                :order_id,:order_item_id,:price_plan_id,:plan,:subscription_id,:payment_id,
                :paid_at,:amount_total,:message_id,:body_digest)
        ON CONFLICT DO NOTHING RETURNING id
    """), params).scalar_one_or_none()
    if inserted is not None:
        return "captured"
    rows = db.execute(text("""
        SELECT * FROM public.lgd_sio_signed_events
        WHERE kind=:kind AND (message_id=:message_id OR business_key=:business_key OR body_digest=:body_digest)
    """), params).mappings().all()
    if not rows:
        raise HTTPException(503, detail="Registre de notifications indisponible.")
    for row in rows:
        if row["message_id"] == message_id and row["body_digest"] != digest:
            raise HTTPException(409, detail="Notification contradictoire à vérifier.")
        # Core immutable facts must match even if mutable provider contact fields changed.
        if any(row[key] != params[key] for key in vars(event)):
            raise HTTPException(409, detail="Notification contradictoire à vérifier.")
    return "duplicate"
