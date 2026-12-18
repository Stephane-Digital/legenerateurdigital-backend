# SB.3 B.9.2 — Isolated commercial certification capture

## Scope and status

Base: certified B.8.2 commit `d5928552cb07df845c58eb1b3e7822896dadaaf8`.
This increment is additive. Do not deploy the existing LGD business image or modify
`main.py`, billing services, production catalogue, Trial Shield, existing
workflows, quotas, auth, business storage, external providers, or current Render
TEST infrastructure.

This is **capture-only**, not commercial certification, not a payment provider
integration, not an entitlement worker, not a live payment test. There is no
code path for account creation, token issuance, quota changes, or subscription
activation. No Stripe/SIO keys, Resend, OpenAI, R2 or LGD business database
credentials belong in this process. No real payment method or live Stripe
transaction should be used for testing.

## New runtime

- Branch: `test/sb3-b9-2-capture`
- New Render service (not created): `lgd-billing-certification-test`
- New dedicated PostgreSQL 18 database (not created): `lgd_billing_certification_test`
- Runtime role (not created): `lgd_billing_cert_test`; different from database owner.
- Dockerfile: `Dockerfile.billing-cert-test` (nonroot, only five Python modules;
  no main.py, route, business or billing service modules). Build only from branch above.
- HTTP inventory: GET `/health`, POST `/webhooks/systemeio/b9-test/{kind}`.
  Kinds: sale, payment, failure, cancel. No legacy routes, API docs, CORS or apply endpoint.
- Default capture **off**. Dedicated database startup checks always apply.
- No environment, database, schema, webhook, or provider provisioning is performed
  by startup. The database must be separately provisioned by its owner.
- Capture-only receipts: no raw JSON, no email, no name, no card information,
  no secrets or provider signatures. Numeric IDs, pseudonymized digest, scoped
  message/business IDs and payment facts only. Logs return fixed status codes.

## Configuration (future B.9.3/B.9.4 only, no actual values)

Required even when capture is off:

| Variable | Required value |
|---|---|
| APP_ENV | preproduction |
| RENDER_SERVICE_NAME | lgd-billing-certification-test (Render-provided) |
| RENDER_GIT_BRANCH | test/sb3-b9-2-capture (Render-provided) |
| RENDER_GIT_REPO_SLUG | stephane-digital/legenerateurdigital-backend (Render-provided, case-insensitive) |
| LGD_B9_RUNTIME | billing-cert-capture-v1 |
| LGD_B9_MODE | off (default) / capture (only after explicit approval and configuration proof) |
| LGD_B9_DB_HOST | exact dedicated Render private PostgreSQL hostname (dpg-…-a) |
| LGD_B9_DB_URL | postgresql://lgd_billing_cert_test:<secret>@<pinned-host>/lgd_billing_certification_test |

The database password must be >=24 characters, percent-encoded as needed, and
URL must contain no query/fragment. Port defaults to 5432. The runtime requires
TLS verify-full and system CA bundle, then verifies database, session role,
server version, TLS, role flags, permissions, relation inventory and schema
manifest on every connection. It also rejects unexpected user triggers or rewriting rules. Verify Render's actual private DNS/certificate
compatibility in B.9.3; if unsupported, stop rather than weakening verification.
No PG*, generic DATABASE_URL, LGD business/provider secrets, or unknown LGD_B9
variables are accepted. CI flag is not an environment bypass: the deployed
factory cannot call the CI configuration path. CI selects loopback and separate
database/role explicitly, only in the integration harness outside the image. A
locally published Docker PostgreSQL service can report its private bridge IP;
client host remains 127.0.0.1 and public server IPs are refused.

Additional variables required only for capture:

| Variable | Purpose |
|---|---|
| LGD_B9_SCOPE | isolated-sio-stripe-test (explicit operator assertion, NOT proof of provider account) |
| LGD_B9_RUN_ID | random lowercase 32 hex characters; one purchase per disposable DB |
| LGD_B9_FUNNEL_ID / LGD_B9_STEP_ID / LGD_B9_PLAN_ID / LGD_B9_CONTACT_ID | exact IDs from isolated test SIO workspace; no real LGD catalogue IDs |
| LGD_B9_TEST_EMAIL | lgd-b9-<first 12 hex of run id>@<controlled test domain> |
| LGD_B9_IDENTITY_SECRET | independently generated secret (48–256 URL-safe chars) |
| LGD_B9_SECRET_SALE / PAYMENT / FAILURE / CANCEL | four independent random URL-safe secrets, distinct from identity secret |
| LGD_B9_HOOK_SALE / PAYMENT / FAILURE / CANCEL | four exact distinct native event subscription IDs |

Do not place real secrets in Git, chat, logs, or shell history. Keep identity
secret, run, catalogue and webhook secrets stable per run. Do not reuse the
production SIO webhook/automation configuration. Real workspace identity and
connection to the Stripe TEST account must be confirmed before activation: SIO
payload has no asserted livemode and header values alone are not proof.
Gate activation on a separately isolated SIO account, plan ID, step, contact,
and Stripe SANDBOX. Never switch production gateway. If the provider cannot
support the isolated route, stop the joint certification.

## TEST catalogue and ingress policy

Strictly one approved monthly unlimited subscription, EUR 100 cents net and
total, tax zero, no coupon, no shipping, no free trial or installments. A
nonzero tax, different currency/amount or multi-item payment is review (409),
not a grant. Real LGD price/step/funnel IDs banned separately; existing commercial
catalogue not extended or imported. This intentionally tests one simple 1 EUR
scenario; it does not resolve tax-bearing real LGD payments. Future tests
must verify net/tax/total and actual Stripe payment, not weaken the gate.

Native SIO events: distinct secrets + exact event type and subscription headers,
schema v1, validated normalized JSON HMAC (compact JSON, Unicode and slash
escaping), 256 KiB streaming maximum, duplicate JSON keys/invalid constants
rejected. Only the exact dedicated contact ID and run email, Stripe processor,
price, funnel and step are permitted. A payment/failure must join the exact
signed sale (customer/contact/order/item/price), never by email alone. Sale
arrival is required; out-of-order events return 409 and can be retried.
A different subscription, second sale, changed run or payment after cancellation
is review. Dedup message, business ID and fingerprint; conflicting facts
are rejected. Receipt record is append-only, serialized by transaction advisory
lock, retained up to 200 scoped rows. 2xx captured/duplicate only after commit.
Foreign scoped-out signed messages are ignored without journal write. No
unverified Stripe proof, no period computation, no automatic grant.
Cancellation/failure are notices only; expiry, refunds/upgrade/downgrade and
commercial rights are not yet certified.

## Provisioning, safety and rollback (not executed)

1. Create a new TEST PostgreSQL instance/database, separate from all real or
   existing LGD TEST records; no roles/credentials reused. Create designated
   runtime role LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION
   NOBYPASSRLS, no role memberships, no database/schema ownership. Use distinct
   owner and deployment secrets.
2. Dedicated owner runs `billing_cert_test/provision.sql` once ONLY on explicitly
   named empty TEST database. Script checks PG18, name, role and relation
   inventory, revokes public DB privileges in that dedicated DB, creates only
   manifest + receipts and gives CONNECT, USAGE, SELECT/INSERT to runtime.
   No automatic migrations. Separate database owner may be needed on Render;
   if permissions or TLS preconditions cannot be met, NO-GO.
3. Build the image, verify inventory and no credentials, deploy only when
   authorized, turn on capture only after SIO/Stripe test workspace linkage,
   real webhook identifiers and secrets validated. Health must report test,
   verified DB, capture state, rights disabled. Provider logs not yet tested.
4. Emergency stop: turn capture off in this dedicated runtime and disable only
   dedicated TEST webhooks; no changes to production, existing TEST, or quotas.
   Preserve test evidence; archive or dispose of dedicated resources only
   upon approval. No automatic deletion or cleanup of any external data.

## Certification

Local developer checks:
```bash
python -m compileall -q billing_cert_test scripts/preprod/run_b9_capture_integration.py tests/test_billing_cert_test.py
python -m unittest discover -s tests -p test_billing_cert_test.py -v
```
Unit tests include actual signed HTTP requests through FastAPI TestClient with
a memory journal, configuration rejection and dedup/amount/scope policies.
These cannot substitute for real PostgreSQL or provider logs.

Prepared CI recipe: manual-only workflow `.github/workflows/sb3-b9-2-capture.yml`
pinned to the new TEST branch. Uses fresh PG18 container, fixed synthetic
credentials, separate append-only role, real HTTP + concurrency, dedup and
rollback, forbidden writes, built Docker image and no-network import check.
No provider credentials, deployment, scheduled execution or write permissions.
GitHub requires a workflow_dispatch file on the default branch before it can
be dispatched. This new recipe deliberately exists only on the TEST branch;
DO NOT merge it into the default branch just to run certification. Preferred
GO TEST is local Docker with the disposable service. Replicate that service and
run integration script with APP_ENV=test and LGD_B9_CI_DISPOSABLE=1; do not reuse
a PostgreSQL running on port 5432. Cleanup only the disposable container.
Repeat the full previously certified B.8.2 suite on the new exact commit as a
non-regression check. No existing source files changed by B.9.2.
