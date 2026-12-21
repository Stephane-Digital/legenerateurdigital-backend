"""Pure fixture-only commercial evidence and continuity decisions.

The two signatures are a TEST evidence protocol, NOT Systeme.io/Stripe
signatures or proof of a real payment. No provider, app, DB or rights imports.
No caller-supplied "verified" flag, email fallback, or production identifier.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import calendar
import hashlib
import hmac
import json
import re
from types import MappingProxyType

VERSION = "sb3-b95d-fixture-v1"
PLANS = MappingProxyType({"essentiel": 2900, "pro": 6700, "ultime": 9700})
KINDS = frozenset({"trial_opt_in", "sale", "initial_payment", "renewal",
                   "payment_failure", "cancel_request", "effective_cancellation", "baseline_paid"})
SOURCES = ("notice", "authority")
COMMON = frozenset({"version", "kind", "binding", "at"})
TERMS = frozenset({"amount", "currency"})
EXTRA = MappingProxyType({
    "trial_opt_in": frozenset(),
    "sale": TERMS,
    "initial_payment": TERMS | {"payment", "period_start", "period_end"},
    "renewal": TERMS | {"payment", "period_start", "period_end"},
    # Internal fixture migration baseline, never a provider event.
    "baseline_paid": TERMS | {"payment", "period_start", "period_end"},
    "payment_failure": frozenset({"attempt"}),
    "cancel_request": frozenset(),
    "effective_cancellation": frozenset({"effective_at"}),
})
ID = re.compile(r"fx-[a-z][a-z0-9-]{0,62}\Z")
STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")


class Rejected(ValueError):
    """Fixed diagnostic only; no payload, identifiers or secrets in errors."""


def need(ok, reason):
    if not ok:
        raise Rejected(reason)


def fixture_id(value):
    return type(value) is str and ID.fullmatch(value) is not None


def canonical(obj):
    try:
        return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                          allow_nan=False).encode("ascii")
    except (TypeError, ValueError, RecursionError, OverflowError):
        raise Rejected("invalid_evidence") from None


def timepoint(value):
    need(type(value) is str and STAMP.fullmatch(value) is not None, "invalid_instant")
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        raise Rejected("invalid_instant") from None


def now_utc(value):
    need(isinstance(value, datetime) and value.tzinfo is not None
         and value.utcoffset() == timedelta(0) and value.microsecond == 0, "invalid_fixture_clock")
    return value


def next_month(start):
    month = 1 if start.month == 12 else start.month + 1
    year = start.year + (1 if month == 1 else 0)
    need(year <= 9999, "invalid_period")
    return start.replace(year=year, month=month,
                         day=min(start.day, calendar.monthrange(year, month)[1]))


@dataclass(frozen=True)
class Scope:
    """One exact synthetic identity, never an actual provider object."""
    run: str
    contact: str
    customer: str
    funnel: str
    trial_step: str
    sale_step: str
    plan: str
    order: str
    item: str
    subscription: str

    def __post_init__(self):
        ids = (self.run, self.contact, self.customer, self.funnel, self.trial_step,
               self.sale_step, self.order, self.item, self.subscription)
        need(all(fixture_id(x) for x in ids) and len(set(ids)) == len(ids), "fixture_scope")
        need(type(self.plan) is str and self.plan in PLANS, "fixture_catalogue")

    def binding(self, kind):
        base = {"run": self.run, "contact": self.contact, "customer": self.customer,
                "funnel": self.funnel}
        if kind == "trial_opt_in":
            return {**base, "step": self.trial_step}
        return {**base, "step": self.sale_step, "plan": "fx-plan-" + self.plan,
                "order": self.order, "item": self.item, "subscription": self.subscription}


@dataclass(frozen=True)
class Evidence:
    source: str
    document: bytes = field(repr=False)
    signature: str = field(repr=False)


class FixtureVerifier:
    """Two distinct in-memory TEST keys. No environment or production mode."""
    __slots__ = ("_keys",)

    def __init__(self, notice_key, authority_key):
        need(type(notice_key) is bytes and type(authority_key) is bytes
             and 32 <= len(notice_key) <= 64 and 32 <= len(authority_key) <= 64
             and not hmac.compare_digest(notice_key, authority_key), "fixture_keys")
        self._keys = MappingProxyType(dict(zip(SOURCES, (notice_key, authority_key))))

    def _decode(self, evidence, source):
        need(type(evidence) is Evidence and evidence.source == source
             and type(evidence.document) is bytes and 0 < len(evidence.document) <= 8192
             and type(evidence.signature) is str and DIGEST.fullmatch(evidence.signature), "evidence_envelope")
        # Domain separation authenticates source, schema, delivery ID and complete facts.
        expected = hmac.new(self._keys[source],
                            (VERSION + ":" + source + ":").encode("ascii") + evidence.document,
                            hashlib.sha256).hexdigest()
        need(hmac.compare_digest(expected, evidence.signature), "evidence_signature")
        try:
            def pairs(items):
                data = {}
                for k, v in items:
                    if k in data:
                        raise ValueError("duplicate")
                    data[k] = v
                return data
            def reject_constant(_):
                raise ValueError("nonfinite")
            body = json.loads(evidence.document.decode("ascii"), object_pairs_hook=pairs,
                              parse_constant=reject_constant)
        except (ValueError, UnicodeError, RecursionError):
            raise Rejected("invalid_evidence") from None
        need(type(body) is dict and set(body) == {"id", "facts"} and fixture_id(body["id"])
             and type(body["facts"]) is dict and canonical(body) == evidence.document,
             "invalid_evidence")
        return body

    def verify(self, scope, notice, authority, as_of):
        need(type(scope) is Scope, "fixture_scope")
        now_utc(as_of)
        first = self._decode(notice, "notice")
        second = self._decode(authority, "authority")
        raw = canonical(first["facts"])
        need(raw == canonical(second["facts"]), "evidence_disagreement")
        facts = first["facts"]
        validate(scope, facts, as_of)
        return facts, (first["id"], second["id"]), hashlib.sha256(raw).hexdigest()


def validate(scope, facts, as_of):
    need(type(facts) is dict and type(facts.get("kind")) is str
         and facts["kind"] in KINDS, "unknown_contract")
    kind = facts["kind"]
    need(set(facts) == COMMON | EXTRA[kind] and facts["version"] == VERSION
         and type(facts["binding"]) is dict and facts["binding"] == scope.binding(kind), "fixture_binding")
    at = timepoint(facts["at"])
    need(at <= as_of, "future_evidence")
    if kind in ("sale", "initial_payment", "renewal", "baseline_paid"):
        need(type(facts["amount"]) is int and facts["amount"] == PLANS[scope.plan]
             and facts["currency"] == "eur", "fixture_price")
    if kind in ("initial_payment", "renewal", "baseline_paid"):
        need(fixture_id(facts["payment"]), "fixture_payment")
        start, end = timepoint(facts["period_start"]), timepoint(facts["period_end"])
        need(start <= at < end and end == next_month(start), "fixture_period")
    if kind == "payment_failure":
        need(fixture_id(facts["attempt"]), "fixture_attempt")
    if kind == "effective_cancellation":
        effective = timepoint(facts["effective_at"])
        need(effective <= at <= as_of, "cancellation_not_effective")


def semantic_key(facts):
    kind = facts["kind"]
    if kind in ("initial_payment", "renewal", "baseline_paid"):
        return "period:" + facts["period_start"]
    if kind == "payment_failure":
        return "failure:" + facts["attempt"]
    return kind


def result(status, reason, action="none", **details):
    """No result is executable authority; even a successful shadow is inert."""
    return {**details, "status": status, "reason": reason, "would": action,
            "rights": "disabled", "apply_now": False, "production_change_allowed": False,
            "quota_write_allowed": False, "provider_write_allowed": False}


def decide(facts, history, as_of):
    """Evaluate one validated event against prior accepted shadow events.

    History is replayed from the separate fixture journal, never a business
    DB. This function returns a proposed decision, not a grant or quota reset.
    """
    now_utc(as_of)
    kind = facts["kind"]
    by_kind = {f["kind"]: f for f in history}
    paid = [f for f in history if f["kind"] in ("initial_payment", "renewal", "baseline_paid")]
    last = paid[-1] if paid else None
    sale = by_kind.get("sale")
    at = timepoint(facts["at"])
    closed = "effective_cancellation" in by_kind
    if closed:
        return result("review", "subscription_closed")
    if kind == "trial_opt_in":
        if history:
            return result("review", "existing_history")
        try:
            ends = at + timedelta(days=7)
        except OverflowError:
            return result("review", "invalid_trial_dates")
        action = "record_expired_trial_no_invitation" if ends <= as_of else "one_trial_pending"
        return result("shadow", "verified_fixture_optin", action,
                      trial_end=ends.strftime("%Y-%m-%dT%H:%M:%SZ"))
    if kind == "baseline_paid":
        if history:
            return result("review", "baseline_requires_empty_shadow")
        return result("shadow", "verified_fixture_existing_period", "record_baseline_no_reset")
    if kind == "sale":
        if last:
            return result("review", "already_bound_subscription")
        trial = by_kind.get("trial_opt_in")
        if trial and at < timepoint(trial["at"]):
            return result("review", "out_of_order_sale")
        return result("shadow", "verified_fixture_sale", "receipt_only")
    origin = sale or by_kind.get("baseline_paid")
    if not origin or at < timepoint(origin["at"]):
        return result("review", "sale_missing_or_out_of_order")
    if kind == "initial_payment":
        if last:
            return result("review", "initial_payment_already_bound")
        if not sale or timepoint(facts["period_start"]) < timepoint(sale["at"]):
            return result("review", "initial_period_before_sale")
        if timepoint(facts["period_end"]) <= as_of:
            return result("review", "stale_paid_period_use_baseline")
        return result("shadow", "verified_fixture_initial_payment", "one_verified_activation")
    if kind == "renewal":
        if not last:
            return result("review", "initial_payment_missing")
        if facts["period_start"] != last["period_end"]:
            return result("review", "non_contiguous_paid_period")
        if at <= timepoint(last["at"]):
            return result("review", "out_of_order_payment")
        if timepoint(facts["period_end"]) <= as_of:
            return result("review", "stale_paid_period_no_reset")
        return result("shadow", "verified_fixture_new_period", "one_monthly_reset")
    if kind == "payment_failure":
        return result("shadow", "verified_fixture_failure", "notice_only")
    if not last:
        return result("review", "paid_binding_missing")
    if kind == "cancel_request":
        if at < timepoint(last["at"]):
            return result("review", "out_of_order_request")
        return result("shadow", "verified_fixture_request", "await_effective_cancellation")
    if kind == "effective_cancellation":
        effective = timepoint(facts["effective_at"])
        if not (timepoint(last["at"]) <= effective <= timepoint(last["period_end"])):
            return result("review", "cancellation_outside_bound_period")
        # If a renewal and an effective cancellation share the period
        # boundary, do not infer which provider state won the race.
        if last["kind"] == "renewal" and effective == timepoint(last["period_start"]):
            return result("review", "cancellation_renewal_boundary_conflict")
        request = by_kind.get("cancel_request")
        if request and effective < timepoint(request["at"]):
            return result("review", "cancellation_before_request")
        return result("shadow", "verified_fixture_effective_cancellation", "one_revocation_preserve_history")
    return result("review", "unknown_contract")
