"""B.9.2 unit/HTTP contract; fake journal here, real PostgreSQL in separate harness."""
import copy
from dataclasses import asdict, replace
import hashlib
import hmac
import json
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from billing_cert_test.app import build_app, create_app, PREFIX
from billing_cert_test.config import (load_config, Rejected, EVENTS, BRANCH,
                                      DB, ROLE, CI_DB, CI_ROLE, ci_server_address)
from billing_cert_test.intake import MAX_BODY, normalize, Reject
from billing_cert_test.journal import decide, assert_identity

RUN = "0123456789abcdef0123456789abcdef"
EMAIL = "lgd-b9-0123456789ab@example.invalid"
IDS = {"FUNNEL": 900001, "STEP": 900002, "PLAN": 900003, "CONTACT": 900004}
PASSWORD = "fixture-ci-password-no-live-secret"


def fixture_env(*, ci=False, mode="capture"):
    host = "127.0.0.1" if ci else "dpg-testb9fixture123-a"
    role, db = (CI_ROLE, CI_DB) if ci else (ROLE, DB)
    env = {
        "APP_ENV": "test" if ci else "preproduction",
        "LGD_B9_RUNTIME": "billing-cert-capture-v1",
        "LGD_B9_MODE": mode, "LGD_B9_SCOPE": "isolated-sio-stripe-test",
        "LGD_B9_DB_HOST": host,
        "LGD_B9_DB_URL": f"postgresql://{role}:{PASSWORD}@{host}/{db}",
        "LGD_B9_RUN_ID": RUN, "LGD_B9_TEST_EMAIL": EMAIL,
        "LGD_B9_IDENTITY_SECRET": "z" * 64,
        **{"LGD_B9_" + k + "_ID": str(v) for k, v in IDS.items()},
        **{"LGD_B9_SECRET_" + k.upper(): chr(97+i) * 64 for i, k in enumerate(EVENTS)},
        **{"LGD_B9_HOOK_" + k.upper(): "TEST_HOOK_" + k for k in EVENTS},
    }
    if not ci:
        env.update(RENDER_SERVICE_NAME="lgd-billing-certification-test",
                   RENDER_GIT_BRANCH=BRANCH,
                   RENDER_GIT_REPO_SLUG="Stephane-Digital/legenerateurdigital-backend")
    return env


def price():
    return {"id": IDS["PLAN"], "type": "subscription", "amount": 100, "currency": "eur",
            "recurringOptions": {"interval": "month", "intervalCount": 1,
                                 "trialPeriod": 0, "limitOfPayments": None}}


def body(kind, pid=900011):
    customer = {"id": 900005, "contactId": IDS["CONTACT"], "email": EMAIL,
                "paymentProcessor": "stripe", "fields": {"first_name": "Élodie"},
                "sourceUrl": "https://example.invalid/b9"}
    if kind in ("sale", "cancel"):
        return {"customer": customer, "funnelStep": {"id": IDS["STEP"], "type": "offer-form",
                    "funnel": {"id": IDS["FUNNEL"]}},
                "coupon": None, "order": {"id": 900006}, "orderItem": {"id": 900007},
                "pricePlan": price()}
    payload = {"customer": customer, "subscriptionId": 900008,
               "items": [{"orderId": 900006, "orderItemId": 900007, "pricePlan": price()}]}
    if kind == "payment":
        payload["payment"] = {"id": pid, "amount": {"net": 100, "tax": 0, "total": 100,
                                                     "currency": "EUR"},
                              "paidAt": "2026-12-18T12:00:00+00:00"}
    return payload


def signed(cfg, kind, value=None, *, message=None, raw=None):
    if raw is None:
        raw = json.dumps(value if value is not None else body(kind), ensure_ascii=False).encode()
    _, normalized = normalize(raw)
    sig = hmac.new(cfg.scope.secrets[kind], normalized, hashlib.sha256).hexdigest()
    return raw, {"content-type": "application/json", "x-webhook-signature": sig,
                 "x-webhook-event": EVENTS[kind], "x-webhook-schema-version": "1",
                 "x-webhook-subscription-id": cfg.scope.hooks[kind],
                 "x-webhook-message-id": message or "test-" + kind}


class MemoryJournal:
    def __init__(self):
        self.rows = []
        self.fail = False

    def health(self):
        if self.fail:
            raise RuntimeError("sensitive exception")

    def record(self, receipt):
        if self.fail:
            raise RuntimeError("sensitive exception")
        result = decide(self.rows, receipt)
        if result == "captured":
            self.rows.append(asdict(receipt))
        return result


class ConfigTests(unittest.TestCase):
    def test_isolated_config_and_secrets_redacted(self):
        cfg = load_config(fixture_env())
        self.assertEqual(cfg.scope.plan_id, IDS["PLAN"])
        self.assertNotIn(PASSWORD, repr(cfg))
        self.assertNotIn(EMAIL, repr(cfg.scope))
        self.assertNotIn("a" * 64, repr(cfg.scope))

    def test_off_default_requires_no_capture_secrets(self):
        env = fixture_env()
        for key in list(env):
            if key.startswith(("LGD_B9_SECRET_", "LGD_B9_HOOK_")):
                del env[key]
        del env["LGD_B9_MODE"]
        self.assertEqual(load_config(env).mode, "off")

    def test_reject_prod_settings(self):
        changes = [
            {"APP_ENV": "production"}, {"RENDER_GIT_BRANCH": "main"},
            {"RENDER_SERVICE_NAME": "legenerateurdigital-backend"},
            {"RENDER_GIT_REPO_SLUG": "other/repo"},
            {"LGD_B9_DB_HOST": "prod.example.com"},
            {"LGD_B9_DB_URL": "postgresql://postgres:password@production/prod"},
            {"LGD_B9_DB_URL": fixture_env()["LGD_B9_DB_URL"] + "?sslmode=disable"},
            {"DATABASE_URL": "nonempty"}, {"STRIPE_API_KEY": "nonempty"},
            {"LGD_SIO_V2_APPLY_MODE": "internal"}, {"OPENAI_API_KEY": "nonempty"},
            {"LGD_B9_APPLY_MODE": "internal"}, {"PGHOST": "nonempty"},
            {"LGD_B9_MODE": "grant"}, {"LGD_B9_SCOPE": "live"},
            {"LGD_B9_TEST_EMAIL": "customer@example.invalid"},
            {"LGD_B9_PLAN_ID": "3309682"}, {"LGD_B9_STEP_ID": "22927242"},
            {"LGD_B9_FUNNEL_ID": "6294704"},
            {"LGD_B9_CONTACT_ID": "0"}, {"LGD_B9_SECRET_SALE": "short"},
            {"LGD_B9_SECRET_PAYMENT": "a" * 64},
            {"LGD_B9_IDENTITY_SECRET": "a" * 64},
            {"LGD_B9_HOOK_PAYMENT": "TEST_HOOK_sale"},
        ]
        for change in changes:
            with self.subTest(change=list(change)):
                with self.assertRaises(Rejected):
                    load_config(dict(fixture_env(), **change))

    def test_ci_private_bridge_only(self):
        for addr in ("127.0.0.1", "172.17.0.2", "10.1.2.3", "192.168.1.4"):
            self.assertTrue(ci_server_address(addr))
        for addr in ("8.8.8.8", "169.254.1.1", "100.64.0.1", "::1", None, "malformed"):
            self.assertFalse(ci_server_address(addr))
        with self.assertRaises(Rejected):
            load_config(dict(fixture_env(ci=True), LGD_B9_DB_HOST="172.17.0.2"), ci=True)

    def test_ci_not_deployable(self):
        ci = fixture_env(ci=True)
        self.assertTrue(load_config(ci, ci=True).ci)
        with self.assertRaises(Rejected):
            load_config(ci)
        with patch.dict("os.environ", ci, clear=True):
            with self.assertRaises(Rejected):
                create_app()
        with self.assertRaises(Rejected):
            load_config(dict(ci, RENDER_SERVICE_NAME="anything"), ci=True)


class DatabaseGuardTests(unittest.TestCase):
    def check(self, identity=None, flags=None, relations=None, grants=None, manifest=None, executable=None):
        cfg = load_config(fixture_env())
        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.side_effect = [
            identity if identity is not None else (DB, ROLE, ROLE, 180001, "10.0.0.4", 5432, True),
            flags if flags is not None else (False,) * 8,
            grants if grants is not None else (False, False, True, False, True, True, False),
            executable if executable is not None else (False,)]
        cur.fetchall.side_effect = [
            relations if relations is not None else [("lgd_b9_capture", "manifest", "r"),
                                                       ("lgd_b9_capture", "receipts", "r")],
            manifest if manifest is not None else [("sb3-b9-2-v1",)]]
        assert_identity(conn, cfg)
        return cur

    def test_exact_identity_inventory_and_privileges(self):
        self.assertEqual(self.check().execute.call_count, 6)

    def test_refuse_wrong_database_role_version_tls_and_schema(self):
        for kwargs in (
            {"identity": ("production", ROLE, ROLE, 180000, "10.0.0.4", 5432, True)},
            {"identity": (DB, "postgres", "postgres", 180000, "10.0.0.4", 5432, True)},
            {"identity": (DB, ROLE, ROLE, 170000, "10.0.0.4", 5432, True)},
            {"identity": (DB, ROLE, ROLE, 180000, "10.0.0.4", 5432, False)},
            {"flags": (True,) + (False,) * 7},
            {"flags": (False,) * 5 + (True, False, False)},
            {"relations": [("public", "users", "r")]},
            {"grants": (False, False, True, False, True, True, True)},
            {"manifest": [("old",)]},
            {"executable": (True,)},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(Rejected):
                    self.check(**kwargs)


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config(fixture_env())
        self.journal = MemoryJournal()
        self.client = TestClient(build_app(self.cfg, self.journal))

    def post(self, kind, value=None, message=None, change=None):
        raw, headers = signed(self.cfg, kind, value, message=message)
        if change:
            headers.update(change)
        return self.client.post(PREFIX + "/" + kind, content=raw, headers=headers)

    def test_exact_route_inventory_no_prod_routes(self):
        for path in ("/", "/docs", "/openapi.json", "/auth/login", "/ai-quota/status",
                     "/webhooks/systemeio/v2/sale", PREFIX + "/apply"):
            self.assertEqual(self.client.post(path).status_code, 404)
        health = self.client.get("/health")
        self.assertEqual(health.json()["rights"], "disabled")
        self.assertEqual(health.headers["cache-control"], "private, no-store")

    def test_off_no_writes(self):
        client = TestClient(build_app(load_config(fixture_env(mode="off")), self.journal))
        self.assertEqual(client.post(PREFIX + "/sale").status_code, 503)
        self.assertEqual(self.journal.rows, [])

    def test_signature_headers_and_cross_event(self):
        raw, headers = signed(self.cfg, "sale")
        for change, expected in [
            ({"x-webhook-signature": "0" * 64}, 401),
            ({"x-webhook-signature": ""}, 401),
            ({"x-webhook-event": "SALE_CANCELED"}, 401),
            ({"x-webhook-schema-version": "2"}, 400),
            ({"x-webhook-message-id": ""}, 400),
            ({"x-webhook-subscription-id": "foreign"}, 401),
            ({"content-type": "text/plain"}, 415),
        ]:
            with self.subTest(change=change):
                self.assertEqual(self.client.post(PREFIX + "/sale", content=raw,
                    headers={**headers, **change}).status_code, expected)
        headers.update({"x-webhook-event": EVENTS["cancel"],
                        "x-webhook-subscription-id": self.cfg.scope.hooks["cancel"]})
        self.assertEqual(self.client.post(PREFIX + "/cancel", content=raw, headers=headers).status_code, 401)
        self.assertFalse(self.journal.rows)

    def test_normalization_and_body_bounds(self):
        payload, normalized = normalize(b'{"x":"https://example.invalid","y":"\\u00e9"}')
        self.assertEqual(normalized, b'{"x":"https:\\/\\/example.invalid","y":"\\u00e9"}')
        _, headers = signed(self.cfg, "sale")
        for bad in (b'{"x":1,"x":2}', b'{"x":NaN}', b'[]', b'\xff'):
            self.assertEqual(self.client.post(PREFIX + "/sale", content=bad, headers=headers).status_code, 400)
        self.assertEqual(self.client.post(PREFIX + "/sale", content=b"x"*(MAX_BODY+1),
                                          headers=headers).status_code, 413)
        self.assertFalse(self.journal.rows)

    def test_scope_and_price_guards(self):
        for mutate, expected in [
            (lambda b: b["funnelStep"].update(id=22927242), 200),
            (lambda b: b["funnelStep"]["funnel"].update(id=6294704), 200),
            (lambda b: b["pricePlan"].update(id=3309682), 200),
            (lambda b: b["customer"].update(email="customer@example.invalid"), 200),
            (lambda b: b["customer"].update(contactId=42), 200),
            (lambda b: b["customer"].update(paymentProcessor="paypal"), 200),
            (lambda b: b["pricePlan"].update(amount=2900), 409),
            (lambda b: b["pricePlan"].update(type="one_shot"), 409),
            (lambda b: b["pricePlan"]["recurringOptions"].update(intervalCount=2), 409),
            (lambda b: b.update(coupon={"code":"X"}), 409),
        ]:
            p = body("sale"); mutate(p)
            result = self.post("sale", p)
            self.assertEqual(result.status_code, expected)
            if expected == 200:
                self.assertEqual(result.json()["status"], "ignored")
        self.assertEqual(self.journal.rows, [])

    def test_signed_sale_capture_and_payment_dedup(self):
        self.assertEqual(self.post("sale").json()["status"], "captured")
        self.assertEqual(self.post("sale").json()["status"], "duplicate")
        self.assertEqual(self.post("payment").json()["status"], "captured")
        self.assertEqual(self.post("payment", message="different-message").json()["status"], "duplicate")
        changed = body("payment"); changed["customer"]["fields"] = {"name":"Changed"}
        self.assertEqual(self.post("payment", changed, message="test-payment").status_code, 409)
        self.assertEqual(self.post("payment", changed, message="fresh").json()["status"], "duplicate")
        self.assertEqual(len(self.journal.rows), 2)
        serialized = str(self.journal.rows)
        self.assertNotIn(EMAIL, serialized)
        self.assertNotIn("Élodie", serialized)
        self.assertNotIn("https://", serialized)

    def test_crossed_replay_keys_review(self):
        self.post("sale")
        self.post("payment", body("payment", 900011), message="first-payment")
        self.post("payment", body("payment", 900012), message="second-payment")
        # A foreign existing message ID may not be hidden by a matching
        # business key/digest encountered earlier in the journal scan.
        self.assertEqual(self.post("payment", body("payment", 900011),
                                   message="second-payment").status_code, 409)
        self.assertEqual(len(self.journal.rows), 3)

    def test_out_of_order_and_conflicting_binding(self):
        self.assertEqual(self.post("payment").status_code, 409)
        self.assertEqual(self.post("cancel").status_code, 409)
        self.assertEqual(self.post("sale").status_code, 200)
        p = body("payment"); p["items"][0]["orderItemId"] = 900099
        self.assertEqual(self.post("payment", p).status_code, 409)
        self.assertEqual(self.post("payment").status_code, 200)
        p = body("payment", 900012); p["subscriptionId"] = 900099
        self.assertEqual(self.post("payment", p, message="other").status_code, 409)
        second = body("sale"); second["orderItem"]["id"] = 900100
        self.assertEqual(self.post("sale", second, message="new-sale").status_code, 409)
        self.assertEqual(len(self.journal.rows), 2)

    def test_payment_amount_and_items_guard(self):
        self.post("sale")
        for mutate in [
            lambda b: b["payment"]["amount"].update(net=0, total=0),
            lambda b: b["payment"]["amount"].update(tax=20, total=120),
            lambda b: b["payment"]["amount"].update(currency="usd"),
            lambda b: b["payment"]["amount"].update(net=True),
            lambda b: b["items"].append(copy.deepcopy(b["items"][0])),
        ]:
            p = body("payment"); mutate(p)
            self.assertEqual(self.post("payment", p).status_code, 409)
        self.assertEqual(len(self.journal.rows), 1)

    def test_failure_cancel_and_no_late_payment(self):
        self.post("sale")
        self.assertEqual(self.post("failure").json()["status"], "captured")
        self.assertEqual(self.post("failure", message="retry").json()["status"], "duplicate")
        self.assertEqual(self.post("payment").json()["status"], "captured")
        self.assertEqual(self.post("cancel").json()["status"], "captured")
        self.assertEqual(self.post("cancel", message="retry-cancel").json()["status"], "duplicate")
        self.assertEqual(self.post("payment", body("payment", 900012), message="late").status_code, 409)
        self.assertEqual(len(self.journal.rows), 4)

    def test_journal_failure_public_error_and_no_ack(self):
        self.journal.fail = True
        result = self.post("sale")
        self.assertEqual(result.status_code, 503)
        self.assertNotIn("sensitive", result.text)
        self.assertEqual(self.journal.rows, [])
        self.assertEqual(self.client.get("/health").status_code, 503)

    def test_run_change_rejected(self):
        self.post("sale")
        changed = replace(self.cfg.scope, run_id="a"*32)
        from billing_cert_test.intake import parse
        r = parse(changed, "sale", body("sale"), "new", "a"*64)
        with self.assertRaises(Reject):
            decide(self.journal.rows, r)


if __name__ == "__main__":
    unittest.main()
