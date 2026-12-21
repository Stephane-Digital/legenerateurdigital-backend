"""Offline B95D executable proof of fixture-only continuity and rollback."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import hmac
import secrets
import sqlite3
import unittest

from fastapi.testclient import TestClient

from billing_cert_continuity.contract import (
    Evidence, FixtureVerifier, Scope, Rejected, VERSION, canonical, result,
)
from billing_cert_continuity.http_fixture import build_fixture_app
from billing_cert_continuity.legacy import PATHS, inspect_notice, diagnostic, MAX_BYTES
from billing_cert_continuity.shadow import ShadowJournal

T0 = "2026-01-01T10:00:00Z"
T1 = "2026-02-01T10:00:00Z"
T2 = "2026-03-01T10:00:00Z"
JAN = datetime(2026, 1, 15, tzinfo=timezone.utc)
FEB = datetime(2026, 2, 15, tzinfo=timezone.utc)
MAR = datetime(2026, 3, 15, tzinfo=timezone.utc)


def synthetic_scope(plan="pro"):
    return Scope("fx-run", "fx-contact", "fx-customer", "fx-funnel", "fx-trial-step",
                 "fx-sale-step", plan, "fx-order", "fx-item", "fx-subscription")


def facts(scope, kind, **overrides):
    data = {"version": VERSION, "kind": kind, "binding": scope.binding(kind), "at": T0}
    if kind in {"sale", "initial_payment", "renewal", "baseline_paid"}:
        data.update(amount={"essentiel": 2900, "pro": 6700, "ultime": 9700}[scope.plan], currency="eur")
    if kind in {"initial_payment", "baseline_paid"}:
        data.update(payment="fx-pay-initial", period_start=T0, period_end=T1)
    if kind == "renewal":
        data.update(at=T1, payment="fx-pay-renewal", period_start=T1, period_end=T2)
    if kind == "payment_failure":
        data.update(at=T1, attempt="fx-attempt")
    if kind == "cancel_request":
        data.update(at="2026-01-07T10:00:00Z")
    if kind == "effective_cancellation":
        data.update(at=T1, effective_at=T1)
    return {**data, **overrides}


def signed(key, source, document):
    sig = hmac.new(key, (VERSION + ":" + source + ":").encode("ascii") + document,
                   hashlib.sha256).hexdigest()
    return Evidence(source, document, sig)


class ContinuityTests(unittest.TestCase):
    def setUp(self):
        self.scope = synthetic_scope()
        self.keys = (secrets.token_bytes(32), secrets.token_bytes(32))
        self.journal = ShadowJournal(self.scope, FixtureVerifier(*self.keys))
        self.addCleanup(self.journal.close)
        self.n = 0

    def pair(self, f, ids=None):
        self.n += 1
        ids = ids or (f"fx-notice-{self.n}", f"fx-authority-{self.n}")
        return tuple(signed(k, source, canonical({"id": ident, "facts": f}))
                     for k, source, ident in zip(self.keys, ("notice", "authority"), ids))

    def submit(self, f, as_of=JAN, ids=None):
        return self.journal.submit(*self.pair(f, ids), as_of=as_of)

    def verify_inert(self, report, status=None, reason=None, action=None):
        if status:
            self.assertEqual(report["status"], status, report)
        if reason:
            self.assertEqual(report["reason"], reason, report)
        if action:
            self.assertEqual(report["would"], action, report)
        for key in ("apply_now", "production_change_allowed", "quota_write_allowed", "provider_write_allowed"):
            self.assertIs(report[key], False)
        self.assertEqual(report["rights"], "disabled")
        return report

    def sale(self):
        self.verify_inert(self.submit(facts(self.scope, "sale")), "shadow", action="receipt_only")

    def initial(self):
        self.sale()
        self.verify_inert(self.submit(facts(self.scope, "initial_payment")), "shadow", action="one_verified_activation")

    def test_trial_original_end_no_extension(self):
        f = facts(self.scope, "trial_opt_in", at="2026-01-12T10:00:00Z")
        r = self.verify_inert(self.submit(f), "shadow", action="one_trial_pending")
        self.assertEqual(r["trial_end"], "2026-01-19T10:00:00Z")
        self.verify_inert(self.submit(f, FEB), "duplicate")
        self.verify_inert(self.submit({**f, "at":"2026-01-13T10:00:00Z"}), "conflict")
        self.assertEqual(len(self.journal.snapshot()[0]), 1)

    def test_expired_trial_records_without_invitation(self):
        r = self.verify_inert(self.submit(facts(self.scope, "trial_opt_in")), "shadow",
                              action="record_expired_trial_no_invitation")
        self.assertEqual(r["trial_end"], "2026-01-08T10:00:00Z")

    def test_trial_after_sale_not_new_access(self):
        self.sale()
        before = self.journal.snapshot()
        self.verify_inert(self.submit(facts(self.scope, "trial_opt_in")), "review", "existing_history")
        self.assertEqual(self.journal.snapshot(), before)

    def test_sale_receipt_only(self):
        self.sale()
        self.assertEqual(len(self.journal.snapshot()[0]), 1)

    def test_initial_after_sale_once(self):
        self.initial()
        self.verify_inert(self.submit(facts(self.scope, "initial_payment")), "duplicate")
        self.assertEqual(len(self.journal.snapshot()[0]), 2)

    def test_payment_before_sale_retry_preserves_evidence(self):
        f = facts(self.scope, "initial_payment")
        proofs = self.pair(f)
        self.verify_inert(self.journal.submit(*proofs, as_of=JAN), "review", "sale_missing_or_out_of_order")
        self.assertEqual(self.journal.snapshot(), ((), ()))
        self.sale()
        self.verify_inert(self.journal.submit(*proofs, as_of=JAN), "shadow")

    def test_initial_period_before_sale(self):
        self.verify_inert(self.submit(facts(self.scope, "sale", at="2026-01-02T10:00:00Z")), "shadow")
        f = facts(self.scope, "initial_payment", at="2026-01-03T10:00:00Z")
        self.verify_inert(self.submit(f), "review", "initial_period_before_sale")

    def test_stale_initial_period_no_reset_or_grant(self):
        self.sale()
        self.verify_inert(self.submit(facts(self.scope, "initial_payment"), FEB), "review", "stale_paid_period_use_baseline")

    def test_baseline_existing_paid_period_never_reset(self):
        self.verify_inert(self.submit(facts(self.scope, "baseline_paid"), FEB), "shadow", action="record_baseline_no_reset")
        self.verify_inert(self.submit(facts(self.scope, "renewal"), FEB), "shadow", action="one_monthly_reset")

    def test_baseline_after_sale_rejected(self):
        self.sale()
        self.verify_inert(self.submit(facts(self.scope, "baseline_paid")), "review", "baseline_requires_empty_shadow")

    def test_renewal_contiguous_and_idempotent(self):
        self.initial()
        f = facts(self.scope, "renewal")
        self.verify_inert(self.submit(f, FEB), "shadow", action="one_monthly_reset")
        self.verify_inert(self.submit(f, FEB), "duplicate")
        self.assertEqual(len(self.journal.snapshot()[0]), 3)

    def test_renewal_before_initial(self):
        self.sale()
        self.verify_inert(self.submit(facts(self.scope, "renewal"), FEB), "review", "initial_payment_missing")

    def test_renewal_gap(self):
        self.initial()
        f = facts(self.scope, "renewal", at=T2, period_start=T2, period_end="2026-04-01T10:00:00Z")
        self.verify_inert(self.submit(f, MAR), "review", "non_contiguous_paid_period")

    def test_renewal_stale_period_no_reset(self):
        self.initial()
        self.verify_inert(self.submit(facts(self.scope, "renewal"), MAR), "review", "stale_paid_period_no_reset")

    def test_payment_reuse_for_second_period(self):
        self.initial()
        f = facts(self.scope, "renewal", payment="fx-pay-initial")
        self.verify_inert(self.submit(f, FEB), "conflict", "payment_reuse")

    def test_distinct_payment_same_period_conflict(self):
        self.initial()
        f = facts(self.scope, "renewal")
        self.verify_inert(self.submit(f, FEB), "shadow")
        self.verify_inert(self.submit({**f, "payment": "fx-another-payment"}, FEB), "conflict", "semantic_conflict")

    def test_failure_notice_only(self):
        self.initial()
        self.verify_inert(self.submit(facts(self.scope, "payment_failure"), FEB), "shadow", action="notice_only")

    def test_request_is_not_cancellation(self):
        self.initial()
        self.verify_inert(self.submit(facts(self.scope, "cancel_request")), "shadow", action="await_effective_cancellation")
        self.verify_inert(self.submit(facts(self.scope, "renewal"), FEB), "shadow", action="one_monthly_reset")

    def test_effective_cancel_once_preserves_history(self):
        self.initial()
        self.verify_inert(self.submit(facts(self.scope, "cancel_request")), "shadow")
        f = facts(self.scope, "effective_cancellation")
        self.verify_inert(self.submit(f, FEB), "shadow", action="one_revocation_preserve_history")
        self.verify_inert(self.submit(f, FEB), "duplicate")
        self.verify_inert(self.submit(facts(self.scope, "renewal"), FEB), "review", "subscription_closed")
        self.assertEqual(len(self.journal.snapshot()[0]), 4)

    def test_future_cancellation_rejected(self):
        self.initial()
        f = facts(self.scope, "effective_cancellation", at=T0)
        self.verify_inert(self.submit(f), "rejected", "cancellation_not_effective")

    def test_cancel_before_current_period_requires_review(self):
        self.initial()
        self.verify_inert(self.submit(facts(self.scope, "renewal"), FEB), "shadow")
        f = facts(self.scope, "effective_cancellation", at="2026-02-07T10:00:00Z", effective_at="2026-01-20T10:00:00Z")
        self.verify_inert(self.submit(f, FEB), "review", "cancellation_outside_bound_period")

    def test_missing_paid_binding_cancel(self):
        self.sale()
        self.verify_inert(self.submit(facts(self.scope, "effective_cancellation"), FEB), "review", "paid_binding_missing")

    def test_price_one_euro_never_ordinary_subscription(self):
        for kind in ("sale", "initial_payment", "renewal", "baseline_paid"):
            self.verify_inert(self.submit(facts(self.scope, kind, amount=100), FEB), "rejected", "fixture_price")
        self.assertEqual(self.journal.snapshot(), ((), ()))

    def test_currency_or_bool_amount_rejected(self):
        for changes in ({"currency":"usd"}, {"amount":True}, {"amount":6700.0}):
            self.verify_inert(self.submit(facts(self.scope, "sale", **changes)), "rejected", "fixture_price")

    def test_all_three_catalogue_prices_exact(self):
        for plan in ("essentiel", "pro", "ultime"):
            scope = synthetic_scope(plan)
            with ShadowJournal(scope, FixtureVerifier(*self.keys)) as local:
                self.verify_inert(local.submit(*self.pair(facts(scope, "sale")), as_of=JAN), "shadow")

    def test_external_or_cross_account_binding_rejected(self):
        for field in ("run","contact","customer","funnel","step","plan","order","item","subscription"):
            f = facts(self.scope, "sale")
            f["binding"][field] = "fx-other"
            self.verify_inert(self.submit(f), "rejected", "fixture_binding")
        f = facts(self.scope, "sale")
        f["binding"]["plan"] = 3309684
        self.verify_inert(self.submit(f), "rejected", "fixture_binding")

    def test_real_id_cannot_configure_fixture_scope(self):
        with self.assertRaises(Rejected):
            Scope("fx-run", "person@example.com", "fx-customer", "fx-funnel",
                  "fx-trial", "fx-sale", "pro", "fx-order", "fx-item", "fx-subscription")

    def test_unsigned_or_wrong_source_evidence(self):
        a,b = self.pair(facts(self.scope, "sale"))
        for candidate in (Evidence("notice",a.document,"0"*64), Evidence("authority",a.document,a.signature)):
            self.verify_inert(self.journal.submit(candidate,b,as_of=JAN), "rejected")
        self.verify_inert(self.journal.submit(a,a,as_of=JAN), "rejected")
        self.assertEqual(self.journal.snapshot(), ((), ()))

    def test_two_signatures_disagree(self):
        f = facts(self.scope, "sale")
        a,_ = self.pair(f)
        _,b = self.pair({**f,"at":"2026-01-02T10:00:00Z"})
        self.verify_inert(self.journal.submit(a,b,as_of=JAN), "rejected", "evidence_disagreement")

    def test_reused_key_not_independent(self):
        with self.assertRaises(Rejected):
            FixtureVerifier(self.keys[0], self.keys[0])

    def test_duplicate_json_and_noncanonical_even_if_signed(self):
        f = facts(self.scope, "sale")
        a,b = self.pair(f)
        for doc in (a.document.replace(b'"id":', b'"id":"fx-duplicate","id":'),
                    a.document+b" ", b'{"facts":NaN,"id":"fx-id"}'):
            self.verify_inert(self.journal.submit(signed(self.keys[0],"notice",doc),b,as_of=JAN), "rejected")

    def test_manual_assertion_fields_not_authoritative(self):
        f = facts(self.scope, "sale", verified=True, apply_now=True)
        self.verify_inert(self.submit(f), "rejected", "fixture_binding")
        self.verify_inert(result("shadow","test",rights="enabled",apply_now=True,quota_write_allowed=True))

    def test_evidence_id_reuse_conflict_across_events(self):
        ids = ("fx-shared-notice","fx-shared-authority")
        self.verify_inert(self.submit(facts(self.scope, "sale"),ids=ids), "shadow")
        before = self.journal.snapshot()
        self.verify_inert(self.submit(facts(self.scope, "initial_payment"),ids=ids), "conflict", "evidence_id_reuse")
        self.assertEqual(self.journal.snapshot(), before)

    def test_duplicate_delivery_alias_cannot_be_reused(self):
        self.sale()
        ids = ("fx-alias-notice","fx-alias-authority")
        self.verify_inert(self.submit(facts(self.scope, "sale"),ids=ids), "duplicate")
        self.verify_inert(self.submit(facts(self.scope, "initial_payment"),ids=ids),
                          "conflict","evidence_id_reuse")

    def test_period_end_and_future_proof_rejected(self):
        for f in (facts(self.scope,"initial_payment",period_end="2026-02-02T10:00:00Z"),
                  facts(self.scope,"renewal"), facts(self.scope,"sale",at="2026-01-31T10:00:00Z")):
            self.verify_inert(self.submit(f), "rejected")

    def test_real_sqlite_transaction_rolls_back_both_journal_tables(self):
        # Fault injection strictly inside this disposable in-memory journal.
        self.journal._db.execute("""CREATE TRIGGER reject_authority BEFORE INSERT ON shadow_evidence
             WHEN NEW.source='authority' BEGIN SELECT RAISE(ABORT,'fixture fault'); END""")
        proofs = self.pair(facts(self.scope,"sale"))
        with self.assertRaises(sqlite3.IntegrityError):
            self.journal.submit(*proofs,as_of=JAN)
        self.assertEqual(self.journal.snapshot(),((),()))
        self.journal._db.execute("DROP TRIGGER reject_authority")
        self.verify_inert(self.journal.submit(*proofs,as_of=JAN), "shadow")

    def test_concurrent_same_fixture_period_once(self):
        self.initial()
        proofs = [self.pair(facts(self.scope,"renewal")) for _ in range(8)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(lambda p: self.journal.submit(*p,as_of=FEB),proofs))
        for r in outcomes:
            self.verify_inert(r)
        self.assertEqual(sum(r["status"]=="shadow" for r in outcomes),1)
        self.assertEqual(sum(r["status"]=="duplicate" for r in outcomes),7)
        self.assertEqual(len(self.journal.snapshot()[0]),3)

    def test_conflicting_concurrent_renewals_one_only(self):
        self.initial()
        a=self.pair(facts(self.scope,"renewal"))
        b=self.pair(facts(self.scope,"renewal",payment="fx-other-renewal"))
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda p: self.journal.submit(*p,as_of=FEB),(a,b)))
        self.assertEqual(sorted(r["status"] for r in outcomes),["conflict","shadow"])
        self.assertEqual(len(self.journal.snapshot()[0]),3)

    def test_concurrent_cancellation_renewal_boundary_requires_review(self):
        self.initial()
        a=self.pair(facts(self.scope,"renewal"))
        b=self.pair(facts(self.scope,"effective_cancellation"))
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda p: self.journal.submit(*p,as_of=FEB),(a,b)))
        self.assertEqual(sorted(r["status"] for r in outcomes),["review","shadow"])
        for r in outcomes:
            self.verify_inert(r)
        self.assertEqual(len(self.journal.snapshot()[0]),3)

    def test_calendar_month_clamps_leap_day_in_fixture(self):
        sale = facts(self.scope,"sale",at="2028-01-31T10:00:00Z")
        clock = datetime(2028,2,1,tzinfo=timezone.utc)
        self.verify_inert(self.submit(sale,clock),"shadow")
        f=facts(self.scope,"initial_payment",at="2028-01-31T10:00:00Z",
                period_start="2028-01-31T10:00:00Z",period_end="2028-02-29T10:00:00Z")
        self.verify_inert(self.submit(f,clock),"shadow")
        self.verify_inert(self.submit({**f,"period_end":"2028-03-01T10:00:00Z"},clock),"rejected","fixture_period")

    def test_existing_baseline_cannot_be_reclassified_as_initial_payment(self):
        base=facts(self.scope,"baseline_paid")
        self.verify_inert(self.submit(base,FEB),"shadow",action="record_baseline_no_reset")
        self.verify_inert(self.submit(base,FEB),"duplicate")
        self.verify_inert(self.submit({**base,"kind":"initial_payment"},FEB),"conflict")
        self.assertEqual(len(self.journal.snapshot()[0]),1)

    def test_foreign_profile_guard_default_and_no_provider_credentials(self):
        from scripts.preprod.run_b95_d_shadow_pg_guard import profile_ok, PROFILE
        self.assertFalse(profile_ok({}))
        self.assertTrue(profile_ok(dict(PROFILE)))
        for override in ({"PGHOST":"prod.example.invalid"},{"RENDER_SERVICE_NAME":"prod"},
                         {"STRIPE_API_KEY":"fake"},{"LGD_B95D_LOCAL_DISPOSABLE":"0"}):
            self.assertFalse(profile_ok({**PROFILE,**override}))

    def test_journal_has_only_memory_tables_and_no_entitlement_store(self):
        self.initial()
        self.assertEqual(self.journal._db.execute("PRAGMA database_list").fetchall(),[(0,"main","")])
        tables={r[0] for r in self.journal._db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual(tables,{"shadow_decision","shadow_evidence"})

    def test_legacy_aliases_untrusted_even_with_claimed_rights(self):
        before=self.journal.snapshot()
        for path in PATHS:
            raw=canonical({"event":"SALE_NEW","email":"fake@example.invalid","verified":True,"amount":6700})
            self.verify_inert(inspect_notice(path,raw),"review","independent_evidence_required")
        self.verify_inert(diagnostic(),"review","operator_diagnostic_no_authority")
        self.assertEqual(self.journal.snapshot(),before)

    def test_legacy_ambiguity_and_unknown_payload(self):
        for body in ({"event":"SALE_NEW","data":{"type":"SALE_CANCELED"}},{"email":"fake@example.invalid"}):
            self.verify_inert(inspect_notice("/webhooks/systemeio/",canonical(body)),"review")
        self.verify_inert(inspect_notice("/not-authorized",b"{}"),"ignored")
        self.verify_inert(inspect_notice("/webhooks/systemeio/",b'{"event":"SALE_NEW","event":"SALE_CANCELED"}'),"ignored")

    def test_http_three_paths_no_proof_or_diagnostic_endpoint(self):
        key=secrets.token_bytes(32)
        app=build_fixture_app(key)
        self.assertEqual({r.path for r in app.routes},set(PATHS))
        with TestClient(app) as client:
            for path in PATHS:
                r=client.post(path,json={"event":"TRIAL_OPTIN"},headers={"x-lgd-fixture-key":key.hex()})
                self.assertEqual(r.status_code,202)
                self.verify_inert(r.json(),"review")
            for path in ("/webhooks/systemeio/test","/webhooks/systemeio/v2/sale","/proof","/docs"):
                self.assertEqual(client.post(path,json={}).status_code,404)

    def test_http_refuses_bad_key_media_oversize_and_duplicate_header(self):
        key=secrets.token_bytes(32)
        path="/webhooks/systemeio/"
        with TestClient(build_fixture_app(key)) as client:
            self.assertEqual(client.post(path,json={}).status_code,401)
            self.assertEqual(client.post(path,json={},headers=[("x-lgd-fixture-key",key.hex()),
                ("x-lgd-fixture-key",key.hex())]).status_code,401)
            self.assertEqual(client.post(path,content=b"{}",headers={"x-lgd-fixture-key":key.hex()}).status_code,415)
            self.assertEqual(client.post(path,content=b"x"*(MAX_BYTES+1),
                headers={"x-lgd-fixture-key":key.hex(),"content-type":"application/json"}).status_code,413)


if __name__ == "__main__":
    unittest.main()
