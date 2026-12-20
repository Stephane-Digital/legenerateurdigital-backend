"""SB.3 B.9.5 A: mandatory legacy quarantine; classification is never authority.

No database, identity lookup, network, logging, activation or entitlements.
A shared native webhook secret authenticates the body, NOT the event header.
Even an authentic LGD notice cannot grant, cancel or renew rights here.
"""
import hashlib
import hmac
import json
import re

from fastapi import HTTPException, Request

from services.lgd_billing_shield import CATALOG, SALE_STEP, TRIAL_STEP

MAX_BODY = 262144
ID_MAX = 2**63 - 1
FUNNEL = 6294704
PRICES = {"essentiel": 2900, "pro": 6700, "ultime": 9700}
NATIVE_EVENTS = {
    "SALE_NEW": "sale",
    "SALE_CANCELED": "cancel",
    "SUBSCRIPTION_PAYMENT_SUCCESSFUL": "payment",
    "SUBSCRIPTION_PAYMENT_FAILED": "failure",
    "CONTACT_OPT_IN": "trial",
}
# Exact aliases only, for the non-authoritative internal/manual diagnostic.
EVENTS = {
    **NATIVE_EVENTS,
    "NEW_SALE": "sale",
    "SALE_COMPLETED": "sale",
    "CUSTOMER.SALE.COMPLETED": "sale",
    "SALE_CANCELLED": "cancel",
    "SUBSCRIPTION_CANCELED": "cancel",
    "SUBSCRIPTION_CANCELLED": "cancel",
    "CUSTOMER.SALE.CANCELED": "cancel",
    "CUSTOMER.SALE.CANCELLED": "cancel",
    "PAYMENT_FAILED": "failure",
    "TRIAL_OPTIN": "trial",
    "CONTACT.OPTIN.COMPLETED": "trial",
}
PRICE_KEYS = ("pricePlan", "price_plan", "offer_price_plan", "pricePlanId", "price_plan_id", "offer_id")
STEP_KEYS = ("funnelStep", "funnel_step", "funnelStepId", "funnel_step_id")
FUNNEL_KEYS = ("funnel", "funnelId", "funnel_id")


def _result(status, reason):
    return {"status": status, "reason": reason, "rights": "disabled"}


def _id(value):
    if isinstance(value, dict):
        value = value.get("id")
    if type(value) is not int or not 1 <= value <= ID_MAX:
        raise ValueError("invalid scope identifier")
    return value


def _scope(objects, keys):
    values = [_id(obj[key]) for obj in objects for key in keys if key in obj]
    if len(set(values)) > 1:
        raise ValueError("conflicting scope identifiers")
    return values[0] if values else None


def _price_terms_valid(obj, expected):
    # Native pricePlan is fully structured; missing terms are not proof.
    if not isinstance(obj, dict):
        return True
    if "amount" in obj and (type(obj["amount"]) is not int or obj["amount"] != expected):
        return False
    if "currency" in obj and (not isinstance(obj["currency"], str) or obj["currency"].lower() != "eur"):
        return False
    if "type" in obj and obj["type"] != "subscription":
        return False
    if "recurringOptions" in obj:
        recurring = obj["recurringOptions"]
        if not isinstance(recurring, dict):
            return False
        for key, value in (("interval", "month"), ("intervalCount", 1), ("trialPeriod", 0), ("limitOfPayments", None)):
            if key not in recurring or type(recurring[key]) is not type(value) or recurring[key] != value:
                return False
    return True


def review_event(event, payload):
    """Pure scoped classification; all paths are explicitly rights-disabled."""
    if not isinstance(payload, dict) or not isinstance(event, str):
        return _result("ignored", "invalid_payload")
    event = event.upper()
    if event not in EVENTS:
        return _result("ignored", "unknown_event")
    data = payload.get("data", {})
    if not isinstance(data, dict):
        return _result("ignored", "invalid_payload")
    kind = EVENTS[event]
    objects = (payload, data)
    for obj in objects:
        for key in ("event", "type", "event_type", "name"):
            if key in obj:
                alias = obj[key]
                if not isinstance(alias, str) or EVENTS.get(alias.upper()) != kind:
                    return _result("ignored", "conflicting_event")
    try:
        # Never combine commercial root fields with a distinct nested envelope.
        if any(key in payload for key in (*PRICE_KEYS, *STEP_KEYS, *FUNNEL_KEYS, "items")) and any(
            key in data for key in (*PRICE_KEYS, *STEP_KEYS, *FUNNEL_KEYS, "items")
        ):
            return _result("ignored", "mixed_envelope")
        scope = data if data else payload
        items = scope.get("items")
        if "items" in scope:
            if kind not in {"payment", "failure"} or not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
                return _result("ignored", "ambiguous_items")
            if any(key in scope for key in PRICE_KEYS):
                return _result("ignored", "ambiguous_items")
            price_objects = (items[0],)
        else:
            price_objects = (scope,)
        price = _scope(price_objects, PRICE_KEYS)
        step_objects = (scope, *price_objects) if items is not None else (scope,)
        step = _scope(step_objects, STEP_KEYS)
        nested_steps = tuple(obj[key] for obj in step_objects for key in STEP_KEYS if isinstance(obj.get(key), dict))
        funnel = _scope((*step_objects, *nested_steps), FUNNEL_KEYS)
    except ValueError:
        return _result("ignored", "invalid_scope")
    if funnel is not None and funnel != FUNNEL:
        return _result("ignored", "foreign_funnel")
    if kind == "trial":
        if price is not None or any(key in scope for key in ("items", "order", "orderItem", "order_item")):
            return _result("ignored", "mixed_trial_commercial")
        if step is not None and step != TRIAL_STEP:
            return _result("ignored", "foreign_trial_step")
        return _result("review", "trial_source_and_identity_required") if step == TRIAL_STEP else _result("ignored", "unverified_trial_source")
    if price is not None and price not in CATALOG:
        return _result("ignored", "foreign_price_plan")
    if step is not None and step != SALE_STEP:
        return _result("ignored", "foreign_sale_step")
    if price is None:
        return _result("ignored", "missing_catalog_identity")
    for obj in price_objects:
        for key in PRICE_KEYS:
            if key in obj and not _price_terms_valid(obj[key], PRICES[CATALOG[price]]):
                return _result("ignored", "catalog_terms_mismatch")
    if step is None and kind in {"sale", "cancel"}:
        return _result("ignored", "missing_sale_step")
    if kind == "payment" and "payment" in scope:
        payment = scope["payment"]
        amount = payment.get("amount") if isinstance(payment, dict) else None
        if not isinstance(amount, dict):
            return _result("ignored", "invalid_payment_amount")
        # A EUR 1 certification purchase, refund or zero-value payment cannot
        # be treated as an ordinary LGD subscription. Reconciliation, not this
        # filter, remains responsible for the complete invoice/tax analysis.
        total = amount.get("total")
        if type(total) is not int or total < PRICES[CATALOG[price]] or str(amount.get("currency", "")).lower() != "eur":
            return _result("ignored", "payment_outside_catalog")
    if kind in {"cancel", "failure"}:
        return _result("review", "verified_subscription_binding_required")
    return _result("review", "verified_payment_and_subscription_binding_required")


def _unique_pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _invalid_constant(_):
    raise ValueError("nonfinite JSON value")


def normalized_payload(raw):
    if not raw or len(raw) > MAX_BODY:
        raise HTTPException(400, detail="Invalid webhook body")
    try:
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs, parse_constant=_invalid_constant)
        if not isinstance(body, dict):
            raise ValueError("object required")
        normalized = json.dumps(body, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
        return body, normalized.replace("/", "\\/").encode("ascii")
    except (ValueError, UnicodeError, RecursionError, OverflowError):
        raise HTTPException(400, detail="Invalid webhook body") from None


def authenticate_legacy(raw, headers, secret):
    """Authenticate native JSON only. No raw-HMAC or unsigned fallback."""
    if not isinstance(secret, str) or len(secret.encode("utf-8")) < 32:
        raise HTTPException(503, detail="Webhook unavailable")
    signature = headers.get("x-webhook-signature", "")
    if not isinstance(signature, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", signature):
        raise HTTPException(401, detail="Invalid webhook signature")
    body, normalized = normalized_payload(raw)
    expected = hmac.new(secret.encode("utf-8"), normalized, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature.lower()):
        raise HTTPException(401, detail="Invalid webhook signature")
    if headers.get("x-webhook-schema-version") != "1":
        raise HTTPException(400, detail="Invalid webhook schema")
    message = headers.get("x-webhook-message-id", "")
    if not isinstance(message, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", message):
        raise HTTPException(400, detail="Invalid webhook message identifier")
    event = headers.get("x-webhook-event", "")
    if event not in NATIVE_EVENTS:
        return _result("ignored", "unknown_native_event")
    return review_event(event, body)


async def receive_legacy(request: Request, secret):
    # Duplicate authentication headers are ambiguous.
    for key in ("x-webhook-signature", "x-webhook-schema-version", "x-webhook-message-id", "x-webhook-event"):
        if len(request.headers.getlist(key)) != 1:
            raise HTTPException(401, detail="Missing or ambiguous webhook headers")
    raw = bytearray()
    async for part in request.stream():
        if len(raw) + len(part) > MAX_BODY:
            raise HTTPException(413, detail="Webhook body too large")
        raw.extend(part)
    return authenticate_legacy(bytes(raw), request.headers, secret)
