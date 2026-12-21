"""Authenticated commercial ingress. This module has no persistence or provider calls.

Native Systeme.io signs normalized JSON, not the event header. Native kinds
therefore require independent secrets. A sale notice is not payment evidence.
Completed legacy events are accepted only from a trusted signing integration
whose signed body declares the event, scope, business identity and occurrence.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
import hashlib
import hmac
import json
import os
import re
from urllib.parse import urlsplit

from fastapi import HTTPException

MAX_BODY = 262144
ID_MAX = 2**63 - 1
LEGACY = {
    "NEW_SALE": "sale", "SALE_COMPLETED": "sale", "PURCHASE": "sale",
    "CUSTOMER.SALE.COMPLETED": "sale",
    "SALE_CANCELED": "cancel", "SALE_CANCELLED": "cancel",
    "SUBSCRIPTION_CANCELED": "cancel", "SUBSCRIPTION_CANCELLED": "cancel",
    "CUSTOMER.SALE.CANCELED": "cancel", "CUSTOMER.SALE.CANCELLED": "cancel",
    "TRIAL_OPTIN": "trial", "FORM_SUBSCRIBED": "trial", "CONTACT_OPT_IN": "trial",
    "SUBSCRIPTION_PAYMENT_FAILED": "failure", "PAYMENT_FAILED": "failure",
    "CONTACT_TAGGED": "tracking", "CAMPAIGN_STARTED": "tracking",
}
NATIVE = {
    "CONTACT_OPT_IN": "trial", "SALE_NEW": "sale", "SALE_CANCELED": "cancel",
    "SUBSCRIPTION_PAYMENT_SUCCESSFUL": "payment", "SUBSCRIPTION_PAYMENT_FAILED": "failure",
}
PLAN_NAMES = ("essentiel", "pro", "ultime")


def deny(code=400):
    raise HTTPException(code, detail={
        400: "Notification commerciale invalide.",
        401: "Notification commerciale non authentifiée.",
        409: "Notification commerciale ambiguë.",
        503: "Réception commerciale indisponible.",
    }[code])


def _unique_pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _invalid_constant(_):
    raise ValueError("nonfinite")


def decode(raw):
    if not raw or len(raw) > MAX_BODY:
        deny()
    try:
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs,
                          parse_constant=_invalid_constant)
        if not isinstance(body, dict):
            raise ValueError("not object")
        normalized = json.dumps(body, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
        return body, normalized.replace("/", "\\/").encode("ascii")
    except (ValueError, UnicodeError, RecursionError, OverflowError):
        deny()


def exactly_one_header(headers, key):
    # Starlette's Headers.getlist exposes duplicate headers. Plain dicts are
    # supported by the isolated contract tests, not by an insecure HTTP path.
    vals = headers.getlist(key) if hasattr(headers, "getlist") else [headers.get(key, "")]
    if len(vals) != 1 or not isinstance(vals[0], str):
        deny(401)
    return vals[0]


def _event_name(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", value):
        deny()
    return value.upper()


def _body_event(body):
    vals = [_event_name(body[k]) for k in ("event", "type", "event_type") if k in body]
    if len(set(vals)) > 1:
        deny(409)
    return vals[0] if vals else None


def _secret(value):
    if not isinstance(value, str) or len(value.encode("utf-8")) < 32:
        deny(503)
    return value.encode("utf-8")


@dataclass(frozen=True)
class Verified:
    body: dict
    kind: str
    native: bool
    event: str


def authenticate(raw, headers, legacy_secret, environ=None):
    environ = os.environ if environ is None else environ
    signature = exactly_one_header(headers, "x-webhook-signature")
    if not re.fullmatch(r"[a-fA-F0-9]{64}", signature):
        deny(401)
    body, normalized = decode(raw)
    body_event = _body_event(body)
    header = exactly_one_header(headers, "x-webhook-event")
    if body_event:
        # Legacy integration: the event itself is authenticated in the body.
        # The header can corroborate it, never change its meaning.
        if header and _event_name(header) != body_event:
            deny(401)
        secret = _secret(legacy_secret)
        expected = hmac.new(secret, raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature.lower(), expected):
            deny(401)
        return Verified(body, LEGACY.get(body_event, "unknown"), False, body_event)

    # Native event headers are not covered by the body HMAC. Bind each event
    # kind to a distinct secret; the shared historical secret is not accepted.
    if header not in NATIVE:
        deny(401)
    kind = NATIVE[header]
    configured = {k: environ.get("LGD_SIO_NATIVE_SECRET_" + k.upper(), "") for k in NATIVE.values()}
    secret = _secret(configured[kind])
    present = [v for v in configured.values() if v]
    if (len(present) != len(set(present)) or any(len(v.encode("utf-8")) < 32 for v in present)
            or configured[kind] == legacy_secret):
        deny(503)
    if exactly_one_header(headers, "x-webhook-schema-version") != "1":
        deny()
    mid = exactly_one_header(headers, "x-webhook-message-id")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", mid):
        deny()
    expected = hmac.new(secret, normalized, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature.lower(), expected):
        deny(401)
    return Verified(body, kind, True, header)


def _identity(value):
    if type(value) is int and 0 < value <= ID_MAX:
        return str(value)
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        return value
    deny()


def _positive_id(value):
    if type(value) is int and 0 < value <= ID_MAX:
        return value
    # Legacy JSON may serialize ids as decimal strings; no floats or bools.
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value) and int(value) <= ID_MAX:
        return int(value)
    deny()


def _email(value):
    if (not isinstance(value, str) or len(value) > 254 or value.count("@") != 1
            or any(c.isspace() or ord(c) < 32 for c in value)):
        deny()
    local, domain = value.split("@")
    if not local or not domain or "." not in domain:
        deny()
    return value.lower()


def _pick(values, parser, required=True):
    vals = [parser(v) for v in values if v is not None]
    if len(set(vals)) > 1:
        deny(409)
    if not vals:
        if required:
            deny()
        return None
    return vals[0]


def _objects(scope, keys):
    result = []
    for key in keys:
        if key not in scope:
            continue
        if not isinstance(scope[key], dict):
            deny()
        result.append(scope[key])
    return result


def _scopes(body):
    if "data" in body:
        if not isinstance(body["data"], dict):
            deny()
        inner = _body_event(body["data"])
        outer = _body_event(body)
        if inner and outer and inner != outer:
            deny(409)
        return [body, body["data"]]
    return [body]


def _scope_id(scopes, nested, flat):
    values = []
    for scope in scopes:
        values += [o.get("id") for o in _objects(scope, nested)]
        values += [scope.get(k) for k in flat]
    return _pick(values, _positive_id, required=False)


def _catalog(environ):
    result = {}
    for plan in PLAN_NAMES:
        raw = environ.get("SYSTEMEIO_PRICEPLAN_" + plan.upper() + "_IDS", "")
        for value in raw.split(","):
            value = value.strip()
            if not value:
                continue
            try:
                price = _positive_id(value)
            except HTTPException:
                deny(503)
            if price in result:
                deny(503)
            result[price] = plan
    if not result:
        deny(503)
    return result


def _required_scope(environ, key):
    try:
        return _positive_id(environ.get(key, ""))
    except HTTPException:
        deny(503)


def _time(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 64:
        deny()
    try:
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if date.tzinfo is None or date.utcoffset() is None:
            deny()
        return date.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        deny()


def _source_url(value):
    if not isinstance(value, str):
        return None
    try:
        p = urlsplit(value)
        if p.scheme != "https" or not p.hostname or p.port is not None or p.username or p.password or p.fragment:
            return None
        return p.hostname.lower(), p.path.rstrip("/") or "/"
    except ValueError:
        return None


@dataclass(frozen=True)
class Command:
    kind: str
    email: str
    plan: str
    business_id: str
    occurred_at: datetime
    scope_id: int | None

    @property
    def subject_key(self):
        return hashlib.sha256(("sio:subject:" + self.email).encode()).hexdigest()

    @property
    def business_key(self):
        return hashlib.sha256(("sio:business:" + self.business_id).encode()).hexdigest()

    @property
    def event_key(self):
        # Same id across both historic routes, aliases and JSON formatting.
        return hashlib.sha256(("sio:" + self.kind + ":" + self.business_id).encode()).hexdigest()

    @property
    def fingerprint(self):
        facts = [self.kind, self.subject_key, self.plan, self.business_id,
                 self.occurred_at.isoformat(), self.scope_id]
        return hashlib.sha256(json.dumps(facts, separators=(",", ":")).encode()).hexdigest()


def classify(verified, environ=None, now=None):
    """Return Command or public disposition; neither writes nor calls a provider."""
    env = os.environ if environ is None else environ
    now = datetime.now(timezone.utc) if now is None else now
    body, kind = verified.body, verified.kind
    if kind not in {"trial", "sale", "cancel"}:
        return {"status": "ignored", "reason": "notification_only"}
    if verified.native and kind != "trial":
        # Native SALE_NEW is a notification, not a confirmed payment. A native
        # cancellation also needs a verified commercial/subscription binding.
        return {"status": "review", "reason": "native_commercial_proof_required"}

    scopes = _scopes(body)
    contacts = [obj for scope in scopes for obj in _objects(scope, ("contact", "customer"))]
    email = _pick([scope.get("email") for scope in scopes] +
                  [scope.get("customer_email") for scope in scopes] +
                  [obj.get("email") for obj in contacts], _email)
    price = _scope_id(scopes, ("pricePlan", "price_plan", "offer_price_plan"),
                      ("pricePlanId", "price_plan_id", "offer_id"))
    step = _scope_id(scopes, ("funnelStep", "funnel_step"), ("funnelStepId", "funnel_step_id"))

    if kind == "trial":
        if price is not None or any(k in s for s in scopes for k in ("order", "orderItem", "order_item", "items", "payment")):
            return {"status": "ignored", "reason": "mixed_trial_commercial"}
        if verified.native:
            contact = body.get("contact") or {}
            urls = {_source_url(v.strip()) for v in env.get("LGD_SIO_TRIAL_URLS", "").split(",") if v.strip()}
            if not urls or None in urls:
                deny(503)
            if _source_url(contact.get("sourceURL")) not in urls:
                return {"status": "ignored", "reason": "foreign_trial_source"}
            ident = "contact:" + _identity(contact.get("id"))
            occurred = _time(contact.get("registeredAt"))
        else:
            if step != _required_scope(env, "LGD_SIO_TRIAL_STEP_ID"):
                return {"status": "ignored", "reason": "foreign_trial_step"}
            # Signed and scoped opt-in; identity may be a stable relay id.
            ident = "contact:" + _pick([obj.get("id") for obj in contacts] +
                                      [s.get("external_id") for s in scopes], _identity)
            occurred = _pick([s.get("occurred_at") for s in scopes] +
                             [s.get("created_at") for s in scopes], _time)
        plan = "trial"
    else:
        if step != _required_scope(env, "LGD_SIO_SALE_STEP_ID"):
            return {"status": "ignored", "reason": "foreign_sale_step"}
        plan = _catalog(env).get(price)
        if plan is None:
            return {"status": "ignored", "reason": "unknown_plan"}
        # Stable order item identity is required, not the delivery/message id.
        items = [obj for scope in scopes for obj in _objects(scope, ("orderItem", "order_item"))]
        item_ids = [obj.get("id") for obj in items] + [s.get("order_item_id") for s in scopes]
        item = _pick(item_ids, _identity, required=False)
        if item is None:
            item = _pick([s.get("external_id") for s in scopes], _identity)
            ident = "relay:" + item
        else:
            ident = "item:" + item
        occurred = _pick([s.get("occurred_at") for s in scopes] +
                         [s.get("created_at") for s in scopes], _time)
        # Reject explicit contradictory price terms, including test catalog.
        normal_prices = {"essentiel": 2900, "pro": 6700, "ultime": 9700}
        for scope in scopes:
            for obj in _objects(scope, ("pricePlan", "price_plan", "offer_price_plan")):
                if ("amount" in obj and (type(obj["amount"]) is not int or obj["amount"] != normal_prices[plan])
                        or "direct_charge_amount" in obj and (type(obj["direct_charge_amount"]) is not int or obj["direct_charge_amount"] != normal_prices[plan])
                        or "currency" in obj and str(obj["currency"]).lower() != "eur"
                        or "type" in obj and obj["type"] not in {"subscription", "recurring"}):
                    return {"status": "ignored", "reason": "catalog_terms_mismatch"}

    if kind in {"sale", "cancel"}:
        # Never authorize an event predating the explicitly attested cutover.
        try:
            cutover = _time(env.get("LGD_SIO_COMMERCIAL_NOT_BEFORE", ""))
        except HTTPException:
            deny(503)
        if cutover > now + timedelta(minutes=5):
            deny(503)
        if occurred < cutover:
            return {"status": "review", "reason": "pre_cutover_occurrence"}
    # Signed occurrence, not mutable HTTP delivery timestamp. Allow provider
    # retry window, refuse historical/backdated reactivation at cutover.
    if occurred < now - timedelta(days=7) or occurred > now + timedelta(minutes=5):
        return {"status": "review", "reason": "occurrence_outside_window"}
    return Command(kind, email, plan, ident, occurred, step)
