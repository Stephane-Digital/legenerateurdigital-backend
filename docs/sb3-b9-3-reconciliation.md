# SB.3 B.9.3 — Separate TEST reader, no authority

## Audit 2026-12-18 (read only)

Baseline B.9.2 local certified commit 25e8f9df710b62bc074808c634350bb2cdd49262,
11/11 checkpoints, 294 backend unit tests and 47 legacy PG18 integration
tests, one transaction scenario B9.2. No change to those files.

- Stripe connector: only LGD TEST available, account acct_1TOJ29QzGKzqWybW,
  livemode=false. GET /v1/account returned the exact account. GET /v1/events
  returned 33 recent events, no more pages, all livemode=false. Two observed
  successful charges and PaymentIntents at EUR 67, no observed EUR 1 payment;
  subscription creation has test-clock/synthetic fixture metadata. These are
  not evidence of a Systeme.io payment. GET /v1/webhook_endpoints returned zero
  classic configured endpoints; Workbench/v2 destinations not inventoried.
- Systeme.io connector returned 62 funnels (no next page), 27 price plans
  (no next page); none of the plans is amount 100 or identified as the dedicated
  B9 tunnel. Real LGD remains untouched. Stripe card and other gateways are
  offered but that is not proof of account linkage. Four existing active
  automation rules have send_webhook actions. These are not the same as native
  signed subscriptions; the connector has no native webhook inventory or
  gateway account binding operation.
- Documented signed native events: SALE_NEW, SALE_CANCELED,
  SUBSCRIPTION_PAYMENT_SUCCESSFUL, SUBSCRIPTION_PAYMENT_FAILED.
  Native payment schema v1 includes SIO numeric payment ID, subscription,
  order/item/price and net/tax/total/time. It has no documented Stripe charge,
  PaymentIntent or Stripe account ID. The captured B9.2 journal retains no
  authoritative cross-provider link. No inference from email, amount, dates or
  Stripe metadata is allowed to be upgraded to a verified link.
- No SIO native subscription settings, delivery logs, gateway test-mode binding
  or genuine B9 event verified. NO-GO for activation, linking or live traffic.

## Implementation

Separate package and Dockerfile, no changes to capture runtime, business code,
routes, migrations, frontend, CI or production settings. Single-shot operator
CLI, closed by default, pinned to future dedicated Render TEST service and
branch. Only the exact previously observed TEST Stripe account, restricted
test key and a dedicated private TEST PostgreSQL hostname/database/reader
role are accepted. Foreign/production environment variables refused.

Database reader uses PostgreSQL READ ONLY / REPEATABLE READ; independently
checks identity, role privileges, TLS, version and exact two-table inventory.
Only SELECT (including catalog queries), no SQL writes or raw payloads.
A separate role's manual grant script is included but **NOT executed**.
Do not reuse the B9.2 append-only credential. Provisioning is contingent on
explicit B9.4 approval and real TLS/private-host checks; no migration is run
automatically. No new public listener or authentication endpoint.

The bounded HTTPS transport uses fixed api.stripe.com TLS, GET allowlist
only, no redirect, caller URL or environment proxy, capped requests/response.
The operator explicitly selects one Stripe Charge and expected Price, plus
the exact run, scope, SIO payment from the dedicated signed receipt journal.
The transport refuses wrong account, live objects, wrong amounts, refunds,
disputes, ambiguous payments/splits, inconsistent graph, mismatched price,
tax, proration, customer, period, cancellation and divergent metadata.
No Stripe mutation, no provider subscription or event creation.
The graph is charge -> intent -> invoice payment (reverse lookup and full
invoice lookup) -> invoice -> subscription/item/price. The 300-second
timestamp tolerance is diagnostic only; it is not evidence of a mapping.
No persistence, raw ID or PII output. Candidate consistency always returns
link=unverified, decision=review, rights=disabled and process exit 2. No
possible verified/granted path. No Stripe event webhook implemented here;
the existing B9.2 native SIO HMAC intake remains unchanged.

Secrets: future dedicated Stripe restricted TEST key, with read access only
to account, charges, PaymentIntents, invoice payments, invoices, subscriptions.
No secret or credentials committed; do not paste into chat. Put values only
in a dedicated platform secret store. A sandbox prefix alone is not binding.
API version 2026-11-18.endive chosen for current object graph; exact provider
shape and key permissions for this new client remain to be tested after GO.

## Pending gates

1. Obtain in the intended separate SIO TEST workspace screenshots/verified
   configuration of Settings -> Payment gateways, Settings -> Webhooks
   (no keys or secret fields); verify isolation/account linkage and native
   subscription IDs/events, not automation rules. User approval before changes.
2. Establish documented immutable SIO payment -> Stripe charge or intent
   link from authenticated provider record. If unavailable, keep REVIEW;
   manual selection, matching SID metadata, amount, timestamp never suffice.
3. Certify the actual Docker image and disposable PostgreSQL restricted read
   role in B9.4; test SELECT-only and rollback preserving existing receipts.
4. Only after explicit authorization, provision separate TEST resources and
   capture valid provider events, including failure/cancellation, never live
   Stripe payment or production webhook. Tax at EUR 1 no-tax fixture is a
   test restriction, not a production tax policy. Consider actual tax rules
   separately before live billing.
5. Actual entitlement/quotas remain on existing production code; not included
   in this diagnostic. Never merge or deploy this branch to PROD.

## Source documentation

- https://developer.systeme.io/docs/webhooks
- https://developer.systeme.io/docs/webhooks-events
- https://developer.systeme.io/docs/subscription_payment_successful
- https://docs.stripe.com/api/invoice-payment/object
- https://docs.stripe.com/api/charges/object
- https://docs.stripe.com/api/payment_intents/object
- https://docs.stripe.com/keys
