"""SB.3 B: offline signed LIVE-payment evidence, never grants LGD rights.

No HTTP listener, network, database, mail, or entitlement calls.
Caller must provide independently verified certification configuration.
"""
from dataclasses import dataclass
import hashlib
import hmac
import re
from services.systemeio_signed_event_service import normalized_payload, _id, _email, _timestamp

PRODUCTION_PLANS = frozenset({3309682, 3309684, 3309687})
PRODUCTION_STEP = 22927242


class ScopeError(ValueError):
    pass


def require(condition):
    if not condition:
        raise ScopeError("billing certification scope rejected")


@dataclass(frozen=True)
class Scope:
    step_id: int
    plan_id: int
    email: str
    stripe_account: str


@dataclass(frozen=True)
class Evidence:
    payment_id: int
    subscription_id: int
    order_id: int
    order_item_id: int
    customer_id: int
    plan_id: int
    paid_at: str
    amount: int
    stripe_account: str
    body_digest: str


def capture_payment(raw, headers, *, scope, secret):
    """Validate a signed payment only; output is not authorization.

    The payment event does not include a funnel step. Its order item must
    subsequently be matched to an independently verified SALE_NEW from the
    configured step before any reconciliation candidate is accepted.
    """
    require(isinstance(scope, Scope))
    require(type(scope.step_id) is int and scope.step_id > 0
            and scope.step_id != PRODUCTION_STEP)
    require(type(scope.plan_id) is int and scope.plan_id > 0
            and scope.plan_id not in PRODUCTION_PLANS)
    require(isinstance(scope.stripe_account, str)
            and re.fullmatch(r"acct_[A-Za-z0-9]{1,100}", scope.stripe_account))
    require(isinstance(secret, bytes) and len(secret) >= 32)
    require(headers.get("x-webhook-event") == "SUBSCRIPTION_PAYMENT_SUCCESSFUL"
            and headers.get("x-webhook-schema-version") == "1")
    require(isinstance(headers.get("x-webhook-message-id"), str)
            and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", headers["x-webhook-message-id"]))
    body, normalized = normalized_payload(raw)
    sig = headers.get("x-webhook-signature", "")
    require(isinstance(sig, str) and re.fullmatch(r"[a-fA-F0-9]{64}", sig))
    require(hmac.compare_digest(sig.lower(), hmac.new(secret, normalized, hashlib.sha256).hexdigest()))
    customer = body.get("customer")
    require(isinstance(customer, dict) and customer.get("paymentProcessor") == "stripe"
            and _email(customer.get("email")) == _email(scope.email))
    items = body.get("items")
    require(isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict))
    item = items[0]
    plan = item.get("pricePlan")
    require(isinstance(plan, dict) and _id(plan.get("id")) == scope.plan_id
            and type(plan.get("amount")) is int and plan["amount"] == 100
            and str(plan.get("currency", "")).lower() == "eur"
            and plan.get("type") == "subscription")
    rec = plan.get("recurringOptions")
    require(isinstance(rec, dict) and rec.get("interval") == "month"
            and type(rec.get("intervalCount")) is int and rec["intervalCount"] == 1
            and type(rec.get("trialPeriod")) is int and rec["trialPeriod"] == 0
            and "limitOfPayments" in rec and rec["limitOfPayments"] is None)
    pay = body.get("payment")
    require(isinstance(pay, dict))
    amount = pay.get("amount")
    require(isinstance(amount, dict) and str(amount.get("currency", "")).lower() == "eur"
            and all(type(amount.get(k)) is int for k in ("net", "tax", "total"))
            and (amount["net"], amount["tax"], amount["total"]) == (100, 0, 100))
    return Evidence(_id(pay.get("id")), _id(body.get("subscriptionId")),
                    _id(item.get("orderId")), _id(item.get("orderItemId")),
                    _id(customer.get("id")), scope.plan_id,
                    _timestamp(pay.get("paidAt")).isoformat(), 100,
                    scope.stripe_account, hashlib.sha256(normalized).hexdigest())
