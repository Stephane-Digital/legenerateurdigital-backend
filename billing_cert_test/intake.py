"""Signed SIO capture policy for one isolated EUR 1.00 monthly test purchase."""
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import re

from .config import EVENTS, PRICE_CENTS, ID_MAX, TOKEN_RE, Scope

MAX_BODY = 262144


class Reject(Exception):
    def __init__(self, status=400):
        self.status = status
        super().__init__("Billing certification notification rejected.")


def require(ok, status=400):
    if not ok:
        raise Reject(status)


def pairs(items):
    result = {}
    for key, value in items:
        require(key not in result)
        result[key] = value
    return result


def invalid_constant(_):
    raise Reject()


def normalize(raw):
    require(0 < len(raw) <= MAX_BODY, 413 if len(raw) > MAX_BODY else 400)
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs,
                           parse_constant=invalid_constant)
        require(isinstance(value, dict))
        normalized = json.dumps(value, ensure_ascii=True, separators=(",", ":"),
                                allow_nan=False).replace("/", "\\/").encode("ascii")
        return value, normalized
    except (UnicodeError, ValueError, RecursionError, OverflowError):
        raise Reject() from None


def authenticate(scope, kind, raw, headers):
    require(kind in EVENTS, 404)
    signature = headers.get("x-webhook-signature", "")
    require(isinstance(signature, str) and re.fullmatch(r"[a-fA-F0-9]{64}", signature), 401)
    require(headers.get("x-webhook-event") == EVENTS[kind]
            and headers.get("x-webhook-subscription-id") == scope.hooks[kind], 401)
    require(headers.get("x-webhook-schema-version") == "1")
    message = headers.get("x-webhook-message-id", "")
    require(isinstance(message, str) and TOKEN_RE.fullmatch(message) is not None)
    body, normalized = normalize(raw)
    expected = hmac.new(scope.secrets[kind], normalized, hashlib.sha256).hexdigest()
    require(hmac.compare_digest(signature.lower(), expected), 401)
    return body, message, hashlib.sha256(normalized).hexdigest()


def obj(value):
    require(isinstance(value, dict))
    return value


def positive(value):
    require(type(value) is int and 1 <= value <= ID_MAX)
    return value


def exact_int(value, expected):
    return type(value) is int and value == expected


def profile_matches(scope, customer):
    # Do not log, return or persist the address. Contact and dedicated email
    # must both match; payment processor must be Stripe. Provider test-mode
    # proof is deliberately deferred to B.9.3 (no SIO livemode in this schema).
    contact = customer.get("contactId")
    email = customer.get("email")
    if not exact_int(contact, scope.contact_id) or not isinstance(email, str) or len(email) > 254:
        return False
    def fingerprint(v):
        return hmac.new(scope.identity_secret, ("lgd:b9:identity:" + v).encode(), hashlib.sha256).digest()
    try:
        return (hmac.compare_digest(fingerprint(email.lower()), fingerprint(scope.email))
                and customer.get("paymentProcessor") == "stripe")
    except UnicodeError:
        return False


def known_price(scope, price):
    price = obj(price)
    if positive(price.get("id")) != scope.plan_id:
        return False
    recurring = obj(price.get("recurringOptions"))
    require(price.get("type") == "subscription"
            and str(price.get("currency", "")).lower() == "eur"
            and exact_int(price.get("amount"), PRICE_CENTS)
            and recurring.get("interval") == "month"
            and exact_int(recurring.get("intervalCount"), 1)
            and exact_int(recurring.get("trialPeriod"), 0)
            and "limitOfPayments" in recurring and recurring["limitOfPayments"] is None, 409)
    return True


def timestamp(value):
    require(isinstance(value, str) and len(value) <= 64)
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        require(dt.tzinfo is not None and dt.utcoffset() is not None)
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise Reject() from None


@dataclass(frozen=True)
class Receipt:
    run_id: str
    kind: str
    business_key: str
    message_id: str
    body_digest: str
    customer_id: int
    contact_id: int
    order_id: int
    order_item_id: int
    price_plan_id: int
    subscription_id: int | None = None
    payment_id: int | None = None
    paid_at: datetime | None = None
    amount_net: int | None = None
    amount_tax: int | None = None
    amount_total: int | None = None


def parse(scope: Scope, kind, body, message, digest):
    """Return None for out-of-scope events; never a grant or verified payment."""
    if kind in {"sale", "cancel"}:
        # Filter exact funnel and price IDs before accepting a customer.
        step = body.get("funnelStep")
        if not isinstance(step, dict) or not exact_int(step.get("id"), scope.step_id):
            return None
        funnel = step.get("funnel")
        if not isinstance(funnel, dict) or not exact_int(funnel.get("id"), scope.funnel_id):
            return None
        if not known_price(scope, body.get("pricePlan")):
            return None
        customer = obj(body.get("customer"))
        if not profile_matches(scope, customer):
            return None
        require(step.get("type") == "offer-form", 409)
        order = obj(body.get("order"))
        require(body.get("coupon") is None and
                order.get("discountAmount") in (None, 0) and
                order.get("shippingFee") in (None, 0), 409)
        item_id = positive(obj(body.get("orderItem")).get("id"))
        return Receipt(scope.run_id, kind, "item:" + str(item_id), message, digest,
                       positive(customer.get("id")), scope.contact_id,
                       positive(order.get("id")), item_id, scope.plan_id)

    require(kind in {"payment", "failure"}, 404)
    items = body.get("items")
    require(isinstance(items, list) and 1 <= len(items) <= 100)
    matches = [item for item in items if known_price(scope, obj(item).get("pricePlan"))]
    if not matches:
        return None
    require(len(items) == 1 and len(matches) == 1, 409)
    customer = obj(body.get("customer"))
    if not profile_matches(scope, customer):
        return None
    item = matches[0]
    common = dict(
        run_id=scope.run_id, kind=kind, message_id=message, body_digest=digest,
        customer_id=positive(customer.get("id")), contact_id=scope.contact_id,
        order_id=positive(item.get("orderId")), order_item_id=positive(item.get("orderItemId")),
        price_plan_id=scope.plan_id, subscription_id=positive(body.get("subscriptionId")),
    )
    if kind == "failure":
        return Receipt(business_key="body:" + digest, **common)
    payment = obj(body.get("payment"))
    pid = positive(payment.get("id"))
    amount = obj(payment.get("amount"))
    # Exact net + tax = total for this specific 1 EUR no-tax test scenario.
    # No coupon, reduced charge, tax-bearing payment or foreign currency
    # implicitly passes. No changes to the production tax policy.
    require(str(amount.get("currency", "")).lower() == "eur"
            and exact_int(amount.get("net"), PRICE_CENTS)
            and exact_int(amount.get("tax"), 0)
            and exact_int(amount.get("total"), PRICE_CENTS), 409)
    return Receipt(business_key="payment:" + str(pid), payment_id=pid,
                   paid_at=timestamp(payment.get("paidAt")),
                   amount_net=PRICE_CENTS, amount_tax=0, amount_total=PRICE_CENTS, **common)
