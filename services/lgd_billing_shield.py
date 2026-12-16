"""SB.3 B.4: isolated legacy ingress filter; never authorizes a grant."""
import os
from dataclasses import dataclass

CATALOG = {3309682: 'essentiel', 3309684: 'pro', 3309687: 'ultime'}
SALE_STEP = 22927242
TRIAL_STEP = 23758836
SALES = {'NEW_SALE', 'SALE_NEW', 'SALE_COMPLETED', 'CUSTOMER.SALE.COMPLETED', 'PURCHASE'}
CANCELS = {'SALE_CANCELED', 'SALE_CANCELLED', 'SUBSCRIPTION_CANCELED', 'SUBSCRIPTION_CANCELLED', 'CUSTOMER.SALE.CANCELED', 'CUSTOMER.SALE.CANCELLED'}
PAYMENTS = {'SUBSCRIPTION_PAYMENT_SUCCESSFUL', 'SUBSCRIPTION_PAYMENT_FAILED', 'PAYMENT_FAILED'}
TRIALS = {'TRIAL_OPTIN', 'CONTACT_OPT_IN', 'CONTACT.OPTIN.COMPLETED'}


@dataclass(frozen=True)
class Decision:
    status: str
    reason: str


def _ids(objects, names):
    found = set()
    for obj in objects:
        for name in names:
            if name not in obj:
                continue
            value = obj[name]
            if isinstance(value, dict):
                value = value.get('id')
            if type(value) is not int or value <= 0:
                raise ValueError('invalid identifier')
            found.add(value)
    if len(found) > 1:
        raise ValueError('contradictory identifiers')
    return next(iter(found), None)


def classify(event, payload):
    """Classify explicit legacy shapes only; not authentication or payment proof."""
    if not isinstance(payload, dict):
        return Decision('review', 'invalid_payload')
    data = payload.get('data', {})
    if not isinstance(data, dict):
        return Decision('review', 'invalid_payload')
    objects = (payload, data)
    aliases = {e: 'sale' for e in SALES} | {e: 'cancel' for e in CANCELS} | {e: 'payment' for e in PAYMENTS} | {e: 'trial' for e in TRIALS}
    kinds = set()
    for raw in [event, *(obj.get(k) for obj in objects for k in ('event', 'type', 'event_type'))]:
        if raw is None or raw == '':
            continue
        if not isinstance(raw, str) or raw.strip().upper() not in aliases:
            return Decision('review', 'unknown_event')
        kinds.add(aliases[raw.strip().upper()])
    if len(kinds) != 1:
        return Decision('review', 'ambiguous_event')
    kind = kinds.pop()
    try:
        plan = _ids(objects, ('pricePlan', 'price_plan', 'offer_price_plan', 'pricePlanId', 'price_plan_id'))
        step = _ids(objects, ('funnelStep', 'funnel_step', 'funnelStepId', 'funnel_step_id'))
    except ValueError:
        return Decision('review', 'ambiguous_scope')
    if kind == 'trial':
        if plan is not None or any('items' in obj or 'order' in obj or 'orderItem' in obj or 'order_item' in obj for obj in objects):
            return Decision('review', 'mixed_trial_commercial')
        if step is not None and step != TRIAL_STEP:
            return Decision('ignored', 'foreign_trial_step')
        # PostgreSQL historical Opt-In shape: source recognition is not authentication.
        if (step == TRIAL_STEP
                and payload.get('type') == 'contact.optin.completed'
                and isinstance(data.get('funnel_step'), dict)
                and type(data['funnel_step'].get('id')) is int
                and data['funnel_step']['id'] == TRIAL_STEP):
            return Decision('review', 'lgd_trial_source_recognized_auth_required')
        return Decision('review', 'trial_source_unverified')
    if plan is not None and plan not in CATALOG:
        if step == SALE_STEP:
            return Decision('review', 'unexpected_plan_on_lgd_step')
        return Decision('ignored', 'foreign_plan')
    if step is not None and step != SALE_STEP:
        if plan in CATALOG:
            return Decision('review', 'lgd_plan_wrong_step')
        return Decision('ignored', 'foreign_step')
    if plan not in CATALOG or step != SALE_STEP:
        return Decision('review', 'incomplete_scope')
    if kind == 'cancel':
        return Decision('review', 'subscription_binding_required')
    return Decision('review', 'verified_payment_and_idempotency_required')


def ingress_decision(event, payload):
    """Opt-in candidate mode; off retains the exact existing legacy behavior."""
    mode = os.getenv('LGD_BILLING_SHIELD_MODE', 'off')
    if mode == 'off':
        return None
    if mode != 'isolated-v1':
        return Decision('review', 'invalid_mode')
    return classify(event, payload)
