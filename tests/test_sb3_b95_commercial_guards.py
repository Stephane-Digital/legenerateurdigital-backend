"""Offline regression: real handlers with tripwires for every external dependency."""
import hashlib
import hmac
import importlib.util
import json
import os
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from services import lgd_commercial_ingress_guard as guard

SECRET = "fixture-only-secret-not-for-production-123456789"
BASE = Path(__file__).resolve().parents[1]
ROUTES = ("/webhooks/systemeio", "/webhooks/systemeio/", "/systeme-webhooks/events")


def sale(plan=3309682, step=22927242, funnel=6294704):
    return {
        "pricePlan": {"id": plan, "amount": 2900, "currency": "eur", "type": "subscription",
                      "recurringOptions": {"interval": "month", "intervalCount": 1,
                                           "trialPeriod": 0, "limitOfPayments": None}},
        "funnelStep": {"id": step, "funnel": {"id": funnel}},
        "customer": {"id": 101, "email": "fixture@example.invalid", "name": "é /"},
        "order": {"id": 201}, "orderItem": {"id": 301},
    }


def signed(payload, event="SALE_NEW", secret=SECRET):
    # Independent provider-style normalization; sign compact bytes, send pretty JSON.
    body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    normalized = json.dumps(payload, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    signature = hmac.new(secret.encode(), normalized.replace("/", "\\/").encode(), hashlib.sha256).hexdigest()
    return body, {"x-webhook-signature": signature, "x-webhook-event": event,
                  "x-webhook-schema-version": "1", "x-webhook-message-id": "fixture-0001",
                  "content-type": "application/json"}


def stub(name, **kwargs):
    module = types.ModuleType(name)
    module.__dict__.update(kwargs)
    return module


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, BASE / file)
    obj = importlib.util.module_from_spec(spec)
    sys.modules[name] = obj
    spec.loader.exec_module(obj)
    return obj


class ClassificationTests(unittest.TestCase):
    def assert_decision(self, event, body, status, reason=None):
        d = guard.review_event(event, body)
        self.assertEqual(d["status"], status, d)
        self.assertEqual(d["rights"], "disabled")
        if reason:
            self.assertEqual(d["reason"], reason)
        self.assertNotIn("fixture@example.invalid", str(d))

    def test_all_current_plans_never_grant(self):
        for plan_id, amount in ((3309682, 2900), (3309684, 6700), (3309687, 9700)):
            p = sale(plan_id)
            p["pricePlan"]["amount"] = amount
            self.assert_decision("SALE_NEW", p, "review", "verified_payment_and_subscription_binding_required")
            self.assert_decision("SALE_CANCELED", p, "review", "verified_subscription_binding_required")

    def test_foreign_catalog_on_real_step(self):
        for event in ("SALE_NEW", "SALE_CANCELED"):
            self.assert_decision(event, sale(900001), "ignored", "foreign_price_plan")

    def test_wrong_funnel_and_step(self):
        self.assert_decision("SALE_NEW", sale(funnel=999), "ignored", "foreign_funnel")
        self.assert_decision("SALE_CANCELED", sale(step=999), "ignored", "foreign_sale_step")

    def test_one_euro_never_accepted(self):
        p = sale()
        p["pricePlan"]["amount"] = 100
        self.assert_decision("SALE_NEW", p, "ignored", "catalog_terms_mismatch")
        p = {"items": [{"pricePlan": sale()["pricePlan"]}], "payment": {"amount": {"total": 100, "currency": "eur"}}}
        self.assert_decision("SUBSCRIPTION_PAYMENT_SUCCESSFUL", p, "ignored", "payment_outside_catalog")

    def test_wrong_currency_type_and_recurring(self):
        for key, value in (("currency", "usd"), ("type", "one_time"), ("amount", True), ("recurringOptions", {})):
            p = sale()
            p["pricePlan"][key] = value
            self.assert_decision("SALE_NEW", p, "ignored", "catalog_terms_mismatch")

    def test_email_only_cancel(self):
        self.assert_decision("SALE_CANCELED", {"email": "fixture@example.invalid"}, "ignored", "missing_catalog_identity")

    def test_spoofed_keywords_and_tags(self):
        for event in ("REFUND", "TAG_ADDED", "LGD_TRIAL_7J", ""):
            self.assert_decision(event, {"email": "fixture@example.invalid", "tag": "annulation trial"}, "ignored")

    def test_conflicting_aliases_and_envelope(self):
        p = sale(); p["type"] = "SALE_CANCELED"
        self.assert_decision("SALE_NEW", p, "ignored", "conflicting_event")
        p = sale(); p["pricePlanId"] = 900001
        self.assert_decision("SALE_NEW", p, "ignored", "invalid_scope")
        p = sale(); p["data"] = {"funnelStepId": 999}
        self.assert_decision("SALE_NEW", p, "ignored", "mixed_envelope")

    def test_malformed_ids(self):
        for invalid in (True, "3309682", -1, 0, None, 2**64):
            self.assert_decision("SALE_NEW", sale(invalid), "ignored", "invalid_scope")

    def test_payment_items_and_binding(self):
        item = {"pricePlan": sale()["pricePlan"]}
        for items in ([], [item, item], {}, [None]):
            self.assert_decision("SUBSCRIPTION_PAYMENT_SUCCESSFUL", {"items": items}, "ignored", "ambiguous_items")
        p = {"items": [item], "payment": {"amount": {"total": 2900, "currency": "EUR"}}}
        self.assert_decision("SUBSCRIPTION_PAYMENT_SUCCESSFUL", p, "review")
        self.assert_decision("SUBSCRIPTION_PAYMENT_FAILED", p, "review")
        self.assert_decision("SUBSCRIPTION_PAYMENT_FAILED", {"items": [{"pricePlan": {"id": 999}}]}, "ignored", "foreign_price_plan")

    def test_trial_mixed_and_foreign(self):
        self.assert_decision("CONTACT_OPT_IN", sale(), "ignored", "mixed_trial_commercial")
        self.assert_decision("CONTACT_OPT_IN", {"funnelStep": {"id": 999}}, "ignored", "foreign_trial_step")
        self.assert_decision("contact.optin.completed", {"type": "contact.optin.completed", "data": {"funnel_step": {"id": 23758836}}}, "review")
        self.assert_decision("CONTACT_OPT_IN", {"contact": {"sourceURL": "https://foreign.invalid/trial"}}, "ignored")

    def test_replay_and_off_mode_do_not_grant(self):
        with patch.dict(os.environ, {"LGD_BILLING_SHIELD_MODE": "off"}):
            first = guard.review_event("SALE_NEW", sale())
            self.assertEqual(first, guard.review_event("SALE_NEW", sale()))
            self.assertEqual(first["rights"], "disabled")


class SignatureTests(unittest.TestCase):
    def test_native_unicode_slash_normalization(self):
        raw, headers = signed(sale())
        self.assertEqual(guard.authenticate_legacy(raw, headers, SECRET)["status"], "review")

    def test_mutated_body_signature(self):
        raw, headers = signed(sale())
        with self.assertRaises(HTTPException) as ctx:
            guard.authenticate_legacy(raw.replace(b"2900", b"100"), headers, SECRET)
        self.assertEqual(ctx.exception.status_code, 401)

    def test_missing_signature_and_secret(self):
        raw, headers = signed(sale())
        for secret, hs, status in (("", headers, 503), ("short", headers, 503), (SECRET, {}, 401)):
            with self.assertRaises(HTTPException) as ctx:
                guard.authenticate_legacy(raw, hs, secret)
            self.assertEqual(ctx.exception.status_code, status)

    def test_raw_hmac_not_accepted(self):
        raw, headers = signed(sale())
        headers["x-webhook-signature"] = hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()
        with self.assertRaises(HTTPException) as ctx:
            guard.authenticate_legacy(raw, headers, SECRET)
        self.assertEqual(ctx.exception.status_code, 401)

    def test_invalid_json_and_duplicate_keys(self):
        for raw in (b'{"id":1,"id":2}', b'{"a":NaN}', b'{"a":1e309}', b'[]', b'\xff', b'{} trailing'):
            with self.assertRaises(HTTPException) as ctx:
                guard.normalized_payload(raw)
            self.assertEqual(ctx.exception.status_code, 400)

    def test_invalid_message_schema_and_unknown_event(self):
        raw, headers = signed(sale())
        for key, value in (("x-webhook-schema-version", "2"), ("x-webhook-message-id", "bad id")):
            hs = {**headers, key: value}
            with self.assertRaises(HTTPException) as ctx:
                guard.authenticate_legacy(raw, hs, SECRET)
            self.assertEqual(ctx.exception.status_code, 400)
        hs = {**headers, "x-webhook-event": "NEW_SALE"}
        self.assertEqual(guard.authenticate_legacy(raw, hs, SECRET)["status"], "ignored")

    def test_header_relabeling_cannot_write(self):
        raw, headers = signed(sale())
        for event in ("SALE_NEW", "SALE_CANCELED", "CONTACT_OPT_IN"):
            d = guard.authenticate_legacy(raw, {**headers, "x-webhook-event": event}, SECRET)
            self.assertEqual(d["rights"], "disabled")


class RouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tripwire = Mock(side_effect=AssertionError("external dependency called"))
        cls.user = Mock(return_value={"is_admin": True})
        cls.settings = types.SimpleNamespace(SYSTEMEIO_WEBHOOK_SECRET=SECRET)
        # Import actual modules under isolated names without importing production
        # configuration, SQLAlchemy engine, authentication or external clients.
        deps = {
            "sqlalchemy": stub("sqlalchemy", text=cls.tripwire, inspect=cls.tripwire),
            "sqlalchemy.orm": stub("sqlalchemy.orm", Session=type("Session", (), {})),
            "database": stub("database", get_db=cls.tripwire),
            "routes.auth": stub("routes.auth", get_current_user=lambda: cls.user()),
            "config.settings": stub("config.settings", settings=cls.settings),
            "services.ai_quota_service": stub("services.ai_quota_service", sync_plan_quotas=cls.tripwire, get_or_create_quota=cls.tripwire),
            "services.user_entitlements": stub("services.user_entitlements", clear_plan_override=cls.tripwire),
            "services.pending_access_service": stub("services.pending_access_service", mark_pending_access_active=cls.tripwire, upsert_pending_access=cls.tripwire),
            "services.email_activation_service": stub("services.email_activation_service", send_activation_email_safely=cls.tripwire),
            "requests": stub("requests", post=cls.tripwire),
        }
        # Mock has *args/**kwargs signature; use a zero-argument dependency.
        deps["database"].get_db = lambda: cls.tripwire()
        with patch.dict(sys.modules, deps):
            cls.first = load("_b95_test_legacy", "routes/systemeio_webhook.py")
            cls.second = load("_b95_test_alternate", "routes/systeme_webhooks.py")
            cls.service = load("_b95_test_service", "services/integrations/systeme_subscription_service.py")
        app = FastAPI()
        app.include_router(cls.first.router)
        app.include_router(cls.second.router)
        cls.client = TestClient(app)

    def tearDown(self):
        self.tripwire.assert_not_called()
        self.user.return_value = {"is_admin": True}
        self.settings.SYSTEMEIO_WEBHOOK_SECRET = SECRET

    def test_all_routes_unsigned_refused(self):
        for path in ROUTES:
            r = self.client.post(path, json={"type": "customer.sale.completed", "data": sale()})
            self.assertEqual(r.status_code, 401)

    def test_all_routes_signed_foreign_and_valid(self):
        for path in ROUTES:
            for body, expected in ((sale(900001), "ignored"), (sale(), "review")):
                raw, headers = signed(body)
                for _ in range(2):
                    r = self.client.post(path, content=raw, headers=headers)
                    self.assertEqual(r.status_code, 200, r.text)
                    self.assertEqual(r.json()["status"], expected)
                    self.assertEqual(r.json()["rights"], "disabled")
                    self.assertNotIn("fixture@example.invalid", r.text)

    def test_all_routes_cancel_email_only(self):
        raw, headers = signed({"email": "fixture@example.invalid"}, "SALE_CANCELED")
        for path in ROUTES:
            r = self.client.post(path, content=raw, headers=headers)
            self.assertEqual(r.json(), {"status": "ignored", "reason": "missing_catalog_identity", "rights": "disabled"})

    def test_all_routes_oversize_and_duplicate_headers(self):
        raw, headers = signed(sale())
        for path in ROUTES:
            r = self.client.post(path, content=b"x" * (guard.MAX_BODY + 1), headers=headers)
            self.assertEqual(r.status_code, 413)
            duplicate = list(headers.items()) + [("x-webhook-event", "SALE_CANCELED")]
            r = self.client.post(path, content=raw, headers=duplicate)
            self.assertEqual(r.status_code, 401)

    def test_admin_diagnostics_no_authority(self):
        r = self.client.post("/webhooks/systemeio/test", json={"event": "NEW_SALE", "payload": sale()})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["rights"], "disabled")
        self.user.return_value = {"is_admin": False}
        r = self.client.post("/webhooks/systemeio/test", json={"event": "NEW_SALE", "payload": sale()})
        self.assertEqual(r.status_code, 403)

    def test_direct_legacy_services_no_mutation(self):
        db = self.tripwire
        for event in ("NEW_SALE", "SALE_CANCELED", "TRIAL_OPTIN"):
            first = self.first._process_event(db=db, event=event, payload=sale())
            second = self.service.apply_webhook_event(db, payload=sale(), event_name=event)
            self.assertEqual(first["rights"], "disabled")
            self.assertEqual(first, second)


class V2RouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import services
        cls.db = Mock()
        cls.record = Mock(return_value="captured")
        deps = {
            "sqlalchemy": stub("sqlalchemy", text=Mock(side_effect=AssertionError("unexpected SQL"))),
            "sqlalchemy.orm": stub("sqlalchemy.orm", Session=type("Session", (), {})),
            "database": stub("database", get_db=lambda: cls.db),
        }
        with patch.dict(sys.modules, deps):
            signed_module = load("_b95_test_signed", "services/systemeio_signed_event_service.py")
            sys.modules["services.systemeio_signed_event_service"] = signed_module
            with patch.object(services, "systemeio_signed_event_service", signed_module, create=True):
                bridge = load("_b95_test_bridge", "services/lgd_billing_bridge.py")
                sys.modules["services.lgd_billing_bridge"] = bridge
                cls.route = load("_b95_test_v2_route", "routes/systemeio_secure_webhooks.py")
        cls.route.record_event = cls.record
        app = FastAPI()
        app.include_router(cls.route.router)
        cls.client = TestClient(app)

    def setUp(self):
        self.db.reset_mock()
        self.record.reset_mock()
        self.env = patch.dict(os.environ, {
            "LGD_SIO_V2_MODE": "capture",
            "LGD_BILLING_BRIDGE_MODE": "capture-v1",
            "LGD_SIO_V2_SECRET_SALE": SECRET,
            "LGD_SIO_V2_SECRET_CANCEL": "",
            "LGD_SIO_V2_SECRET_PAYMENT": "",
            "LGD_SIO_V2_SECRET_FAILURE": "",
            "LGD_SIO_V2_SECRET_TRIAL": "",
            "LGD_SIO_V2_IDENTITY_SECRET": "fixture-separate-identity-secret-123456789",
            "LGD_SIO_V2_PLAN_IDS": '{"3309682":"essentiel","3309684":"pro","3309687":"ultime"}',
            "LGD_SIO_V2_SALE_STEP_ID": "22927242",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def post_sale(self, payload):
        raw, headers = signed(payload)
        return self.client.post("/webhooks/systemeio/v2/sale", content=raw, headers=headers)

    def test_v2_off_never_bypasses_catalog(self):
        with patch.dict(os.environ, {"LGD_BILLING_BRIDGE_MODE": "off"}):
            self.assertEqual(self.post_sale(sale()).status_code, 503)
        self.record.assert_not_called()
        self.db.commit.assert_not_called()

    def test_v2_foreign_config_refused(self):
        with patch.dict(os.environ, {"LGD_SIO_V2_PLAN_IDS": '{"900001":"essentiel"}'}):
            self.assertEqual(self.post_sale(sale(900001)).status_code, 503)
        self.record.assert_not_called()
        self.db.commit.assert_not_called()

    def test_v2_rejects_foreign_or_one_euro_before_capture(self):
        cheap = sale(); cheap["pricePlan"]["amount"] = 100
        for p in (sale(900001), sale(funnel=999), sale(step=999), cheap):
            r = self.post_sale(p)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["status"], "ignored")
        self.record.assert_not_called()
        self.db.commit.assert_not_called()

    def test_v2_signed_known_plan_capture_only(self):
        r = self.post_sale(sale())
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"status": "captured", "mode": "capture"})
        self.record.assert_called_once()
        self.db.commit.assert_called_once()
        self.db.execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
